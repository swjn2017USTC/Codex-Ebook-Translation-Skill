"""Proof-preserving exact reuse from a prior native state. No CLI/native mixing."""
import json,sqlite3
from pathlib import Path
import efficiency as ef
from runtime import digest,JobError
from translate import (DRAFT_INSTRUCTIONS,REVIEW_INSTRUCTIONS,DRAFT_SCHEMA,REVIEW_SCHEMA,
                       term_rows,structure_check,review_decisions)

def configure(manifest,config):
    if 'native_root' not in manifest:
        if any(k in manifest for k in ('reuse_from','handoff')): raise JobError('native_root_required')
        return
    config['native_root']=manifest['native_root']
    config['policy']=manifest['policy']
    if not config['policy']: raise JobError('translation_policy_version_required')
    config['protocol']=digest(['desktop/v2','gpt-6-luna','high',DRAFT_INSTRUCTIONS,REVIEW_INSTRUCTIONS,
                               DRAFT_SCHEMA,REVIEW_SCHEMA,config['policy']])
    if manifest.get('reuse_from'):
        config['reuse_from']=str(Path(manifest['reuse_from']).resolve())
    if manifest.get('handoff'):
        from handoff import verify
        ref=manifest['handoff']
        units=verify(ef.load(ef.check(ref)),manifest['edition']['sha256'])
        config['pins'].append(ref)
        config['handoff_ref']=ref
        config['bindings']=units

def fingerprints(cfg,chapter,units,terms,merged):
    version=[cfg['pins'][0]['sha256'],chapter,cfg['protocol'],merged.get('notes_version'),
             merged.get('style_version'),merged.get('context'),merged.get('section_context'),
             merged.get('notes'),merged.get('witnesses'),merged.get('desktop',{}).get('inputs'),
             merged.get('approved_visual_receipts'),[x['sha256'] for x in cfg['pins'][1:] if x!=cfg.get('handoff_ref')]]
    keys={}
    for i,u in enumerate(units):
        uid=u['id']
        binding=cfg.get('bindings',{}).get(uid)
        if 'bindings' in cfg and (not binding or not binding['valid'] or binding['text_hash']!=ef.key(u['text'])):
            raise JobError('handoff_scope_hold')
        neighborhood=[units[i-1] if i else None,u,units[i+1] if i+1<len(units) else None]
        # Only narrow dependencies for an explicitly approved exhaustive term map.
        local=term_rows([u],terms,merged.get('term_dependencies_verified') is True and 'term_ids' in u)
        keys[uid]=digest([version,neighborhood,local,binding,merged.get('unit_dependencies',{}).get(uid)])
    return keys

def reuse(queue,db,cfg,chapter,units,keys):
    if not cfg.get('reuse_from'): return set()
    prior=Path(cfg['reuse_from'])/'desktop.sqlite3'
    if prior.resolve()==queue.database.resolve(): raise JobError('reuse_requires_separate_state')
    src=sqlite3.connect(prior.as_uri()+'?mode=ro',uri=True)
    src.row_factory=sqlite3.Row
    used=set()
    checked={}
    try:
        src.execute('begin')
        for u in units:
            uid=u['id']
            row=src.execute('select proof from acceptances where id=?',(uid,)).fetchone()
            if not row: continue
            proof=json.loads(row[0])
            if proof.get('reuse_key')!=keys[uid] or proof.get('source_sha256')!=digest(u): continue
            try:
                actors=[proof['draft_thread'],proof['review_thread']]
                if len(set(actors))!=2 or proof['chapter']!=chapter: continue
                for thread in actors:
                    actor=(proof['native_root'],thread)
                    if actor not in checked: checked[actor]=ef.identity(*actor)
                c=ef.load(ef.check(proof['candidate']))
                r=ef.load(ef.check(proof['review']))
                zh,=[x['zh'] for x in c['units'] if x['id']==uid]
                if (digest(zh)!=proof['candidate_sha256'] or structure_check(u,zh)
                    or r['passed_ids'].count(uid)!=1 or any(x['id']==uid for x in r['issues'])): continue
                for stage,actor in zip(('draft','review'),actors):
                    receipt=ef.load(ef.check(proof[stage+'_receipt']))
                    ref=proof['candidate' if stage=='draft' else 'review']
                    if (receipt['outcome']!='complete' or receipt['thread']!=actor or
                        receipt['source_sha256'][uid]!=digest(u) or receipt['artifact']['sha256']!=ref['sha256'] or
                        (stage=='review' and (receipt['candidate_sha256'][uid]!=digest(zh) or receipt['job']!=proof['review_job']))):
                        raise ValueError('wrong receipt')
                frozen=dict(proof)
                for name in ('candidate','review','draft_receipt','review_receipt'):
                    frozen[name]=queue.freeze_artifact(proof[name])[0]
            except (OSError,KeyError,ValueError,TypeError,JobError): continue
            db.execute('insert into acceptances values(?,?)',(uid,json.dumps(frozen,ensure_ascii=False)))
            for actor,role in zip(actors,('translator','reviewer')):
                db.execute('insert into assignments values(?,?,?,?)',(chapter,role,actor,actor))
            used.add(uid)
    finally: src.close()
    if used: queue.event(db,'reused',dict(chapter=chapter,units=len(used)))
    return used

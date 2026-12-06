"""Validate, merge, and look up evidence-backed shared translation terms."""
import argparse
from collections import defaultdict
import fcntl
from hashlib import sha256
import json
from pathlib import Path
import re
import sys
import tempfile
import unicodedata


STATUSES = {'pending': 0, 'project-attested': 1, 'web-verified': 2}
RELATIONS = {'direct', 'contextual', 'distinct', 'unresolved'}
DECISIONS = {'conventional', 'proposed', 'project', 'variant'}
ROLE = {'original', 'published-translation', 'scholarship'}
PART = re.compile(r'(?:philosophy/[a-z0-9-]+/[a-z0-9-]+|history/(?:[a-z0-9-]+/)+[a-z]{2,3}|literature/[a-z0-9-]+/[a-z0-9-]+)')


def normalized(value):
    return ' '.join(unicodedata.normalize('NFC',value).casefold().split())


def canonical(row):
    return json.dumps(row,ensure_ascii=False,sort_keys=True,separators=(',',':'))


def rows(path):
    for number,line in enumerate(path.read_text(encoding='utf-8').splitlines(),1):
        if line.strip():
            try:
                yield json.loads(line)
            except ValueError as exc:
                raise ValueError(f'{path}:{number}: malformed JSON line') from exc


def validate_source(source):
    assert isinstance(source,dict) and all(source.get(k) for k in ('title','url','supports'))
    assert re.match(r'^https?://[^/]+',source['url']), source


def validate(row):
    assert PART.fullmatch(row['partition']), row['partition']
    assert all(isinstance(row[k],str) and row[k].strip()
               for k in ('id','term','kind','language')), row
    chinese = row['chinese']
    if chinese is None:
        assert row['status']=='pending' and row['kind'] in {
            'work', 'work-title', 'paper-title', 'article-title',
            'article-or-chapter-title', 'journal-title',
        }, row
    else:
        assert isinstance(chinese,str) and chinese.strip(), row
    assert re.fullmatch(r'[a-z]{2,3}',row['language']),row
    assert row['status'] in STATUSES and row['decision'] in DECISIONS
    assert row['scope']
    assert isinstance(row.get('uses',[]),list)
    for use in row.get('uses',[]):
        assert all(use.get(k) for k in ('project','locator')), use
    for source in row.get('sources',[]):
        validate_source(source)
    if row['status']=='web-verified':
        assert row['sources'], row['id']
    for form in row.get('forms',[]):
        assert all(form.get(k) for k in ('term','language','work'))
        assert form['relation'] in RELATIONS and form['role'] in ROLE
        assert (form.get('source') or form.get('sources') or form.get('evidence') or
                form['relation']=='unresolved'), form


def unique(records):
    by_key = {}
    for record in records:
        by_key.setdefault(canonical(record),record)
    return list(by_key.values())


def compatible_sense(a,b):
    same_identity = (normalized(a['term']),a['language'],a['kind'],a['scope']) == (
        normalized(b['term']),b['language'],b['kind'],b['scope'])
    # A pending title may have only an original-language form until the
    # Chinese title is established. Preserve its ID and attested uses.
    return same_identity and (a['chinese']==b['chinese'] or
                              a['chinese'] is None or b['chinese'] is None)


def reconcile(existing,new):
    select = {(row['partition'],row['id']):row for row in existing}
    assert len(select)==len(existing)
    for candidate in new:
        row = {**candidate, **{field: candidate.get(field,[]) for field in ('uses','sources','forms')}}
        key=(row['partition'],row['id'])
        before=select.get(key)
        if before is not None and not compatible_sense(before,row):
            # Same requested ID with a different sense or translation retains
            # both forms for further Luna review.
            sense_suffix=sha256(canonical([row[k] for k in ('term','language','kind','chinese','scope')]).encode()).hexdigest()[:10]
            row['id']+=f'-{sense_suffix}'
            row['conflict_with']=key[1]
            row['status']='pending'
            key=(row['partition'],row['id'])
            before=select.get(key)
        if before is not None:
            assert compatible_sense(before,row), key
            preferred=max((before,row),key=lambda r:(STATUSES[r['status']],r['chinese'] is not None))
            row={**before,**preferred}
            for field in ('uses','sources','forms'):
                row[field]=unique(before.get(field,[])+candidate.get(field,[]))
        select[key]=row
    return sorted(select.values(),key=lambda x:(x['partition'],normalized(x['term']),x['id']))


def put(path,text):
    if path.is_file() and path.read_text(encoding='utf-8')==text:
        return
    path.parent.mkdir(parents=True,exist_ok=True)
    with tempfile.NamedTemporaryFile('w',encoding='utf-8',dir=path.parent,delete=False) as file:
        stage=Path(file.name)
        file.write(text)
    stage.chmod(0o644)
    stage.replace(path)


def registered_files(root, prefixes=()):
    for file in sorted(root.rglob('*.jsonl')):
        partition = file.relative_to(root).with_suffix('').as_posix()
        if PART.fullmatch(partition) and (
            not prefixes or any(partition == p or partition.startswith(p + '/') for p in prefixes)
        ):
            yield partition, file


def registered_rows(path, partition):
    records = list(rows(path))
    for index, record in enumerate(records, 1):
        try:
            validate(record)
            if record['partition'] != partition:
                raise ValueError(f"记录分区应为 {partition}")
        except (AssertionError, KeyError, TypeError, ValueError) as exc:
            raise ValueError(f'{path} 第 {index} 条记录不符合术语库格式') from exc
    if len({record['id'] for record in records}) != len(records):
        raise ValueError(f'{path} 含重复义项 ID')
    return records


def merge(root, incoming):
    entries = defaultdict(list)
    for path in incoming:
        for index, row in enumerate(rows(path), 1):
            try:
                validate(row)
            except (AssertionError, KeyError, TypeError) as exc:
                raise ValueError(f'{path} 第 {index} 条候选记录不符合术语库格式') from exc
            entries[row['partition']].append(row)
    root.mkdir(parents=True,exist_ok=True)
    with (root/'.terms.lock').open('a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX)
        grouped = {}
        legacy = []
        for partition, path in registered_files(root):
            try:
                grouped[partition] = registered_rows(path, partition)
            except ValueError as exc:
                if partition in entries:
                    raise
                legacy.append(partition)
                print(f'保留待整理的分区 {partition}。{exc}', file=sys.stderr)
        for partition, additions in entries.items():
            merged = reconcile(grouped.get(partition, []), additions)
            for row in merged:
                validate(row)
            grouped[partition] = merged
        for partition in entries:
            put(root/f'{partition}.jsonl',''.join(canonical(r)+'\n' for r in grouped[partition]))
        summary=['# 术语索引','','| 分区 | 总数 | 联网核定 | 项目见证 | 待核 |','|---|---:|---:|---:|---:|']
        for part,group in sorted(grouped.items()):
            counts=[sum(row['status']==k for row in group) for k in ('web-verified','project-attested','pending')]
            summary.append(f'| [{part}]({part}.jsonl) | {len(group)} | '+ ' | '.join(map(str,counts))+' |')
        if legacy:
            summary.extend(['','## 待整理分区',''])
            summary.extend(f'- [{part}]({part}.jsonl)' for part in legacy)
        put(root/'INDEX.md','\n'.join(summary)+'\n')
    submitted = sum(map(len, entries.values()))
    registered = sum(map(len, grouped.values()))
    print(f'{submitted} submitted, {registered} terms in {len(grouped)} partitions',flush=True)


def matches(term,text):
    literal=normalized(term)
    if len(literal)<3:
        return False
    return re.search(r'(?<!\w)'+re.escape(literal)+r'(?!\w)',text) is not None


def snapshot(root, source, out, prefixes):
    machine = out.with_suffix('.jsonl')
    if out == machine:
        raise ValueError('请为 Markdown 快照使用 .md 等不同于 .jsonl 的后缀')
    if source.resolve() in {out.resolve(), machine.resolve()}:
        raise ValueError('术语快照与原文输入需要使用不同的路径')
    try:
        partition = machine.resolve().relative_to(root.resolve()).with_suffix('').as_posix()
    except ValueError:
        partition = ''
    if PART.fullmatch(partition) or out.resolve() == (root/'INDEX.md').resolve():
        raise ValueError('术语快照应与共享库的分区或索引使用不同的路径')
    original=list(rows(source)) if source.suffix=='.jsonl' else json.loads(source.read_text())
    text=normalized(' '.join(str(r.get('text','')) for r in original))
    # Only independently researched table entries become automatic guidance.
    # Existing book-specific approvals remain in the project glossary.
    selected = (row for partition, path in registered_files(root, prefixes)
                for row in registered_rows(path, partition))
    chosen=[r for r in selected if r['status']=='web-verified' and
            (matches(r['term'],text) or any(matches(f['term'],text) and f['relation']=='direct'
                                           for f in r.get('forms',[])))]
    lines=['# 本书术语库快照','',
           '| 适用分区 | 原文 | 中译 | 义项范围 |','|---|---|---|---|']
    for r in chosen:
        cells=[r['partition'],r['term'],r['chinese'],r['scope']]
        lines.append('| '+' | '.join((c if isinstance(c,str) else canonical(c)).replace('|','／').replace('\n',' ')
                                    for c in cells)+' |')
    put(out,'\n'.join(lines)+'\n')
    put(machine,''.join(canonical(r)+'\n' for r in chosen))
    print(f'{len(chosen)} applicable web-verified terms',flush=True)


if __name__=='__main__':
    parser=argparse.ArgumentParser()
    commands=parser.add_subparsers(dest='command',required=True)
    m=commands.add_parser('merge')
    m.add_argument('library',type=Path)
    m.add_argument('incoming',type=Path,nargs='+')
    s=commands.add_parser('snapshot')
    s.add_argument('library',type=Path)
    s.add_argument('source',type=Path)
    s.add_argument('output',type=Path)
    s.add_argument('partitions',nargs='+')
    a=parser.parse_args()
    if a.command=='merge':
        merge(a.library,a.incoming)
    else:
        snapshot(a.library,a.source,a.output,a.partitions)

"""Local candidate discovery and reverse dependency graph. Does not approve names."""
import argparse,collections,re
from pathlib import Path
from terminology import normalized, matches
from efficiency import key,load,write,compact

NAME=re.compile(r'[《「『〈“«]([^》」』〉”»\n]{2,100})[》」』〉”»]|'
                r'\b[A-ZЁА-ЯÀ-Þ][a-zёа-яß-ÿ]{2,}(?:[ -][A-ZЁА-ЯÀ-Þ][a-zёа-яß-ÿ]{2,}){0,3}\b|'
                r'[\u3400-\u9fff]{2,9}(?:天皇|氏|王|国|國|郡|県|市|町|村|寺|山|川|海|湖|宮|京|史|記|伝)|[ァ-ヿー]{3,}')
def build(units,library):
    candidates=collections.defaultdict(set)
    terms=collections.defaultdict(list)
    ids=set()
    for row in library:
        for form in [row['term']]+[f['term'] for f in row.get('forms',[]) if f.get('relation')=='direct']:
            terms[normalized(form)].append(row)
    for u in units:
        if u['id'] in ids: raise ValueError('duplicate unit')
        ids.add(u['id'])
        for m in NAME.finditer(u['text']):
            candidates[normalized(m.group(1) or m.group())].add(u['id'])
        for form,entries in terms.items():
            if matches(form,normalized(u['text'])) or any(r.get('id') in u.get('term_ids',[]) for r in entries):
                candidates[form].add(u['id'])
    result={}
    for term,refs in candidates.items():
        rows=terms.get(term,[])
        verified=[r for r in rows if r.get('status') in ('web-verified','project-verified')]
        if len(refs)<2 and not rows: continue
        status='new' if not verified else 'conflict' if len({(r.get('chinese'),str(r.get('scope'))) for r in verified})>1 else 'known'
        result[term]=dict(ids=sorted(refs),status=status,library=rows)
    return result
if __name__=='__main__':
    a=argparse.ArgumentParser()
    a.add_argument('units')
    a.add_argument('snapshot',type=Path)
    a.add_argument('out',type=Path)
    a.add_argument('--previous')
    n=a.parse_args()
    rows=[__import__('json').loads(s) for s in n.snapshot.read_text().splitlines() if s.strip()]
    current=build(load(n.units),rows)
    old=load(n.previous)['terms'] if n.previous else {}
    changed={k for k in old.keys()|current.keys() if old.get(k)!=current.get(k)}
    dirty=sorted({uid for k in changed for d in (old,current) for uid in d.get(k,{}).get('ids',[])})
    data=dict(terms=current,snapshot=key(rows),affected=dirty)
    write(n.out,data,True)
    compact(dict(snapshot=data['snapshot'],affected=len(dirty),counts=dict(collections.Counter(r['status'] for r in current.values()))))

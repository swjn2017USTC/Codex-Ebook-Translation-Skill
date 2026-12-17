"""Versioned, hash-pinned handoff. Export never authorizes translation."""
import argparse
from pathlib import Path
from efficiency import key,load,write,check as check_pin,compact,identity as check_actor

def verify(data,edition):
    checked={}
    verified=set()
    def check(ref):
        k=(ref['path'],ref['sha256'])
        if k not in checked: checked[k]=check_pin(ref)
        return checked[k]
    def identity(root,thread):
        if (root,thread) not in verified:
            check_actor(root,thread)
            verified.add((root,thread))
    if data["schema"]!='book-handoff/1' or data['source']['sha256']!=edition or not data['version']:
        raise ValueError('wrong edition or handoff')
    check(data['source'])
    text=check(data['reader']).read_text()
    out={}
    for name in ('figures','tables','indexes'):
        for ref in data[name]: check(ref)
    if not data['units']: raise ValueError('empty handoff')
    for u in data['units']:
        uid=u['id']
        if uid in out or not uid: raise ValueError('duplicate paragraph')
        i,j=u['range']
        if not 0<=i<j<=len(text) or key(text[i:j])!=u['text_hash']: raise ValueError('reading changed')
        if not u['locations']: raise ValueError('missing locations')
        for loc in u['locations']:
            l,t,r,b=loc['bbox']
            if not (loc['page']>0 and 0<=l<r and 0<=t<b): raise ValueError('invalid source position')
            check(loc['image'])
        try:
            for ref in u.get('dependencies',[]): check(ref)
            reads={}
            for ref in u['proofs']:
                obj=load(check(ref))
                role=ref['role']
                packet=load(check(ref['packet']))
                uid_block=ref['unit_block']
                b,=[b for b in packet['blocks'] if b['id']==uid_block]
                reading=obj['readings'][uid_block]
                if (key([packet,role])!=obj['job'] or packet['book']!=edition or
                    packet['page']!=ref['page'] or reading['anchor']!=key(b) or
                    obj['image_sha256']!=packet['image']['sha256'] or role not in ('primary','independent','adjudicate')):
                    raise ValueError('evidence scope')
                identity(data['root'],obj['thread'])
                group=reads.setdefault((ref['page'],uid_block),{})
                if role in group or any(record[0]==obj['thread'] for record in group.values()):
                    raise ValueError('duplicate role or actor')
                group[role]=(obj['thread'],reading,packet['image'],bool(b['tags']))
            source_text=[]
            for loc in u['locations']:
                group=reads[(loc['page'],loc['block'])]
                _,a,image,risk=group['primary']
                if image!=loc['image'] or risk!=loc['independent_required']: raise ValueError('wrong scope')
                if risk:
                    other=group['independent'][1]
                    if (other['status'],other['text'])!=(a['status'],a['text']): a=group['adjudicate'][1]
                if a['status']!='verified': a=group['adjudicate'][1]
                if a['status']!='verified': raise ValueError('reading hold')
                source_text.append(a['text'])
            if ''.join(source_text)!=text[i:j]:
                transform=load(check(u['transformation']))
                if (transform['before']!=key(source_text) or transform['after']!=u['text_hash'] or
                    transform['status']!='accepted'): raise ValueError('transformation changed')
            ok=not u['holds']
        except (ValueError,KeyError,OSError):
            ok=False
        out[uid]=dict(valid=ok,text_hash=u['text_hash'],binding=key({k:v for k,v in u.items() if k!='range'}))
    return out

if __name__=='__main__':
    a=argparse.ArgumentParser()
    a.add_argument('input')
    a.add_argument('out',type=Path)
    ns=a.parse_args()
    data=load(ns.input)
    result=verify(data,data['source']['sha256'])
    write(ns.out,data,True)
    compact(dict(units=len(result),held=sum(not x['valid'] for x in result.values()),version=data['version']))

"""Offline native usage journal. No message bodies or credentials are persisted."""
import argparse, datetime, hashlib, json, os, sqlite3, time, uuid
from pathlib import Path

RATES = {"gpt-6-luna": (2.5,.25,12.5), "gpt-5.6-luna": (5,.5,30), "gpt-6.2-sol": (50,2.5,250)}
def load(p):
    return json.loads(Path(p).read_bytes())

def key(x):
    return hashlib.sha256(json.dumps(x,ensure_ascii=False,sort_keys=True,separators=(',',':'),allow_nan=False).encode()).hexdigest()

def sha(p):
    with open(p,'rb') as f:
        return hashlib.file_digest(f,'sha256').hexdigest()

def write(p,x,immutable=False):
    p=Path(p)
    p.parent.mkdir(parents=True,exist_ok=True)
    temp=p.with_name('.'+uuid.uuid4().hex)
    try:
        with temp.open('x',encoding='utf8') as f:
            json.dump(x,f,ensure_ascii=False,sort_keys=True,allow_nan=False)
            f.flush()
            os.fsync(f.fileno())
        if immutable:
            try: os.link(temp,p)
            except FileExistsError:
                if load(p)!=x: raise ValueError('immutable conflict')
        else: os.replace(temp,p)
    finally: temp.unlink(missing_ok=True)

def check(ref):
    p=Path(ref['path'])
    if sha(p)!=ref['sha256']: raise ValueError('pin changed: '+str(p))
    return p

def connect(p):
    c=sqlite3.connect(p,timeout=60)
    c.row_factory=sqlite3.Row
    c.execute('pragma journal_mode=WAL')
    return c

def native(root):
    uuid.UUID(root)
    url=(Path.home()/'.codex/state_5.sqlite').as_uri()+'?mode=ro'
    with sqlite3.connect(url,uri=True) as db:
        rows=db.execute("""with recursive family(id) as (values (?) union select child_thread_id
        from thread_spawn_edges join family on parent_thread_id=family.id)
        select id,agent_path,model,reasoning_effort,rollout_path from threads join family using(id)""",(root,))
        return {i:(name,model,effort,log) for i,name,model,effort,log in rows}

def identity(root,thread):
    row=native(root).get(thread)
    if not row or thread==root or not row[0] or row[1:3]!=('gpt-6-luna','high'):
        raise ValueError('native actor or route mismatch')
    with open(row[3],'rb') as f:
        header=json.loads(f.readline())
    if header['type']!='session_meta' or header['payload']['id']!=thread:
        raise ValueError('native session mismatch')
    return row[0]

def timestamp(t):
    dt=datetime.datetime.fromisoformat(t.replace('Z','+00:00'))
    if dt.tzinfo is None: raise ValueError('include UTC offset')
    return dt.timestamp()

DDL="""
create table if not exists offsets(id primary key,dev,inode,pos,marker);
create table if not exists meter(id,rid,ts,model,stage,task,uncached,cached,out,thinking,cost,primary key(id,rid));
create index if not exists stage_ts on meter(stage,ts);
create table if not exists quota(ts primary key,used,reset);
create table if not exists settings(signature primary key);
create table if not exists history(ts primary key,units,cost,context,cached);
"""
def collect(state,cfg,actors=None):
    state=Path(state)
    state.mkdir(exist_ok=True,parents=True)
    root=cfg['root']
    actors=native(root) if actors is None else actors
    start=timestamp(cfg['start'])
    end=timestamp(cfg['end']) if cfg.get('end') else float('inf')
    c=connect(state/'meter.sqlite3')
    c.executescript(DDL)
    sig=key([root,start,cfg.get('end'),cfg.get('assignments'),RATES])
    warnings=[]
    counter=0
    with c:
        c.execute('begin immediate')
        if c.execute('select 1 from settings where signature!=?',(sig,)).fetchone():
            raise ValueError('meter scope changed, use a fresh state')
        c.execute('insert or ignore into settings values(?)',(sig,))
        if root not in actors: warnings.append('missing_root')
        for uid,(name,_,_,path) in actors.items():
            if not Path(path).is_file():
                warnings.append('missing_log:'+uid)
                continue
            with open(path,'rb') as f:
                st=os.fstat(f.fileno())
                old=c.execute('select * from offsets where id=?',(uid,)).fetchone()
                pos=0
                if old and (old['dev'],old['inode'])==(st.st_dev,st.st_ino) and old['pos']<=st.st_size:
                    f.seek(max(0,old['pos']-128))
                    if hashlib.sha256(f.read(min(old['pos'],128))).hexdigest()==old['marker']: pos=old['pos']
                f.seek(pos)
                for line in f:
                    if not line.endswith(b'\n'): break
                    pos+=len(line)
                    counter+=len(line)
                    if b'"token_usage_record"' not in line[:200] and not (uid==root and b'"token_count"' in line[:256]): continue
                    x=json.loads(line)
                    ts=timestamp(x['timestamp'])
                    if not start<=ts<end: continue
                    d=x['payload']
                    if x['type']=='event_msg' and d.get('type')=='token_count':
                        lim=d.get('rate_limits') or {}
                        for k in ('primary','secondary'):
                            w=lim.get(k) or {}
                            if w.get('window_minutes')==10080 and lim.get('limit_id','codex')=='codex':
                                c.execute('insert or replace into quota values(?,?,?)',(ts,w.get('used_percent'),w.get('resets_at')))
                    if x['type']!='token_usage_record' or d['thread_id']!=uid or d['session_id']!=root: continue
                    rid=d['response_id']
                    if not rid or not rid.startswith('resp_'): raise ValueError('missing response id')
                    u=d['usage']
                    a,b,o=u.get('input_tokens'),u.get('cached_input_tokens'),u.get('output_tokens')
                    a=None if a is None or b is None else a-b
                    rate=RATES.get(d['model'])
                    cost=None if not rate or None in (a,b,o) or min(a,b,o)<0 else sum(i*j for i,j in zip((a,b,o),rate))/1e6
                    assignment=cfg.get('assignments',{}).get(uid,{})
                    scope=assignment.get('turns',{}).get(d.get('turn_id'),assignment)
                    stage=scope.get('stage','root' if uid==root else 'worker')
                    task=scope.get('task',name)
                    c.execute('insert or ignore into meter values(?,?,?,?,?,?,?,?,?,?,?)',
                              (uid,rid,ts,d['model'],stage,task,a,b,o,u.get('reasoning_output_tokens'),cost))
                f.seek(max(0,pos-128))
                marker=hashlib.sha256(f.read(min(pos,128))).hexdigest()
                c.execute('insert or replace into offsets values(?,?,?,?,?)',(uid,st.st_dev,st.st_ino,pos,marker))
        rows=[dict(r) for r in c.execute("""select stage,model,count(*) responses,count(distinct id) threads,
          sum(uncached) uncached,sum(cached) cached,sum(out) output,sum(thinking) reasoning,
          sum(cost) weighted,count(*)-count(cost) unknown,max(ts)-min(ts) elapsed_span_s from meter group by stage,model""")]
        for r in rows:
            r['cache_hit']=r['cached']/((r['uncached'] or 0)+r['cached'] or 1) if r['cached'] is not None else None
        quota=[]
        for ts,used,reset in c.execute("select ts,used,reset from quota where used is not null and reset is not null order by ts"):
            if not quota or abs(reset-quota[-1]["reset"])>1800:
                quota.append(dict(low=used,high=used,reset=reset))
            w=quota[-1]
            w.update(low=min(w["low"],used),high=max(w["high"],used),reset=reset,last=ts,used=used)
        latest=c.execute('select uncached+cached,cached from meter where id=? order by ts desc limit 1',(root,)).fetchone()
        context,cached=latest or (None,None)
        total=None if warnings or any(r['unknown'] for r in rows) or not rows else sum(r['weighted'] for r in rows)
        n=cfg.get('accepted',0)
        if not c.execute('select 1 from history where units=? and cost is ?',(n,total)).fetchone():
            c.execute('insert into history values(?,?,?,?,?)',(time.time(),n,total,context,cached))
        hist=list(c.execute('select * from history where ts in (select max(ts) from history where cost is not null group by units) order by ts desc limit 4'))
        baseline=cfg.get('baseline')
        sample=cfg.get('calibration_units')
        if sample:
            row=c.execute("select cost/CAST(units AS real) from history where units>=? and cost is not null order by ts limit 1",(sample,)).fetchone()
            if row: baseline=row[0]
        hot=bool(baseline and len(hist)==4 and all(a['cost']-b['cost']>1.2*baseline*(a['units']-b['units']) for a,b in zip(hist,hist[1:])))
        cap=cfg.get('cap')
        pause=bool(warnings or (cap is not None and (total is None or total>=cap)))
        if cap is not None and total is None and not rows and not warnings and cap>0:
            pause=False
        if cfg.get('weekly_ceiling') is not None:
            pause |= not quota or quota[-1]['used']>=cfg['weekly_ceiling']
        if context and context>=cfg.get('context_limit',160000): hot=True
        per={k:total/v if total is not None and v else None for k,v in cfg.get('counts',{}).items()}
        rate=total/n if n and total is not None and (not sample or n>=sample) else baseline
        left=cfg.get('total')
        reserve=cfg.get('reserve',0)
        if cap is not None and total is not None and total+reserve>=cap: pause=True
        result=dict(asof=time.time(),bytes_read=counter,baseline=baseline,root=root,stages=rows,weighted=total,actual_paid=None,weekly_shared=quota or None,
                    per=per,context_input=context,context_cached=cached,warnings=warnings,accepted=n,
                    remaining=rate*max(0,left-n) if rate and left is not None else None,
                    limit=0 if pause else 1 if hot else 3,cap=cap)
        write(state/'usage.json',result)
    c.close()
    return result

def guard(state,root):
    p=Path(state)/'meter.json'
    if not p.exists(): return 0
    cfg=load(p)
    if cfg['root']!=root or cfg.get('end') or timestamp(cfg['start'])>time.time(): return 0
    cfg.update(progress(state))
    return collect(state,cfg)['limit']

def progress(state):
    state=Path(state)
    for which in ('visual','desktop'):
        path=state/(which+'.sqlite3')
        if not path.exists(): continue
        with sqlite3.connect(path.as_uri()+'?mode=ro',uri=True) as db:
            if which=='desktop':
                total=json.loads(db.execute("select config from settings").fetchone()[0])['total_units']
                n=db.execute("select count(*) from acceptances").fetchone()[0]
                return dict(total=total,accepted=n,counts={'accepted_unit':n})
            n,total=db.execute("""select coalesce(sum(done),0),count(*) from
              (select page,min(status='done') done from jobs where active group by page)""").fetchone()
            return dict(total=total,accepted=n,counts={'accepted_page':n})
    return {}

def dispatch_metrics(state):
    state=Path(state)
    path=state/'visual.sqlite3'
    spans=[]
    if path.exists():
        with sqlite3.connect(path.as_uri()+'?mode=ro',uri=True) as c:
            for job,stage,actor,event,ts in c.execute('select job,stage,actor,event,at from history order by seq'):
                spans.append((job,stage,actor,event,ts))
    elif (state/'desktop.sqlite3').exists():
        with sqlite3.connect((state/'desktop.sqlite3').as_uri()+'?mode=ro',uri=True) as c:
            for detail, in c.execute("select detail from events where kind='meter' order by cursor"):
                e=json.loads(detail)
                spans.append(tuple(e[k] for k in ('job','stage','actor','event','at')))
    metrics={}
    pending={}
    seen=set()
    attributed=[]
    for job,stage,actor,event,ts in spans:
        r=metrics.setdefault(stage,dict(claims=0,redispatch=0,completed=0,completed_seconds=0))
        if event=='claim':
            r['claims']+=1
            r['redispatch']+=int(job in seen)
            seen.add(job)
            pending[job]=(ts,actor)
        elif job in pending:
            start,worker=pending.pop(job)
            if worker==actor:
                if event=='done':
                    r['completed']+=1
                    r['completed_seconds']+=max(0,ts-start)
                attributed.append((job,stage,actor,start,ts))
    path=state/'meter.sqlite3'
    if path.exists():
        with connect(path) as c:
            c.execute('create index if not exists meter_actor on meter(id,ts)')
            for job,stage,actor,start,end in attributed:
                c.execute("update meter set stage=?, task=? where id=? and ts>=? and ts<? and stage='worker'",(stage,job,actor,start,end))
    claims=sum(r['claims'] for r in metrics.values())
    rework=sum(r['claims'] if k in ('repair','adjudicate','adjudication') else r['redispatch'] for k,r in metrics.items())
    return dict(stages=metrics,rework_fraction=rework/claims if claims else None)

def compact(x):
    s=json.dumps(x,ensure_ascii=False,separators=(',',':'))
    if len(s.encode())>980: raise ValueError('write full report locally, reduce summary')
    print(s)

if __name__=='__main__':
    p=argparse.ArgumentParser()
    p.add_argument('state',type=Path)
    a=p.parse_args()
    cfg=load(a.state/'meter.json')
    cfg.update(progress(a.state))
    data=collect(a.state,cfg)
    dispatch=dispatch_metrics(a.state)
    write(a.state/'dispatch.json',dispatch)
    if dispatch['stages']:
        data=collect(a.state,cfg)
    compact({k:data[k] for k in ('weighted','remaining','accepted','limit','context_input','actual_paid')})

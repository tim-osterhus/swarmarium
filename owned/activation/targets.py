"""Owner-defined thread names. Never take a host, path or thread ID from a creator."""
import json, re, unicodedata, uuid
import queues
from swarmarium import research
from swarmarium.models import hash_request
IDENTITY=('project','host','thread','role','model','pin')
def key(tag):
    """One spelling for every case, spacing and separator variant of a name."""
    return re.sub(r'[\W_]+','',unicodedata.normalize('NFKC',tag)).casefold()
def same(a,b):
    """An alias or start-time edit is not a different worker."""
    return all(a.get(k)==b.get(k) for k in IDENTITY)
def problem(c,row):
    try:
        if row['host'] not in c['hosts']:return 'its host is not enrolled'
        if row['thread']==c['reviewer']['thread']:return 'the reviewer cannot also build'
        if (str(uuid.UUID(row['thread']))!=row['thread'] or not re.fullmatch('[a-f0-9]{64}',row['pin'])
            or not row['model'] or not re.fullmatch('[a-z][a-z0-9-]*',row['role'])
            or type(row.get('after_ms',0))!=int or not all(key(t) for t in tags(row))):return 'its route is incomplete'
    except (KeyError,TypeError,ValueError,AttributeError):return 'its route is incomplete'
def tags(row):return [row['name'],*row.get('aliases',[])]
def rows(c,project):return [r for r in c.get('targets',[]) if r.get('project')==project]
def table(c,project):
    """Normalized tag -> the routes claiming it. Two routes on one tag is ambiguous, and only that tag."""
    out={}
    for row in rows(c,project):
        if not problem(c,row):
            for tag in tags(row):
                claims=out.setdefault(key(tag),[])
                if row not in claims:claims.append(row)
    return out
def names(c,project):return sorted({t for row in rows(c,project) if not problem(c,row) for t in tags(row)})
SPLIT=re.compile(r'\s*[:\uff1a]\s*|\s+[-\u2013\u2014|]+\s+|\s*[\u2013\u2014|]\s*')
JOIN=re.compile(r'\s*[/,&+|:\uff1a\u2013\u2014]\s*|\s+-+\s+|\s+and\s+',re.I)
def resolve(c,project,title,created=None,chosen=None):
    """Return (route, None) or (None, a reason the creator can act on). Never guess.
    Without created there is no age rule. chosen is the owner's route for a title that names none."""
    if project in c['separate_authority']:return None,'This project needs its own owner approval. It is not picked up here.'
    known=table(c,project)
    broken=[f"{r.get('name','unnamed')} is unavailable: {problem(c,r)}." for r in rows(c,project) if problem(c,r)]
    if not known:return None,' '.join(['No thread is registered for this project.',*broken])
    use='Start the title with '+' or '.join(json_name(n) for n in names(c,project))+'.'
    text=title.strip()
    boxed=re.match(r'\[([^\]]+)\]\s*[:\uff1a-]?\s*(.*)',text,re.S)
    if boxed:cuts=[(boxed[1],boxed[2])]
    else:cuts=[(text[:m.start()].lstrip('@'),text[m.end():]) for m in SPLIT.finditer(text)]
    # The whole address before the first colon wins over a dash inside it.
    colon=re.search('[:\uff1a]',text)
    if not boxed and colon:cuts=[(text[:colon.start()].lstrip('@'),text[colon.end():])]+cuts[:1]
    head=cuts[0][0] if cuts else ''
    if len(known.get(key(head),[]))!=1:
        named=[r for part in JOIN.split(head) for r in known.get(key(part),[])]
        if any(r!=named[0] for r in named):return None,'The title names more than one thread, so it was not sent. '+use
    for head,task in cuts[:2]:
        claims=known.get(key(head),[])
        if len(claims)>1:return None,f'{json_name(head)} is registered for more than one thread. The owner must fix that name.'
        if claims:
            if not task.strip():return None,'The title names a thread but no task. '+use
            if created is not None and created<=max(c['after_ms'],claims[0].get('after_ms',0)):
                return None,'This order is older than its route. The owner can pick exactly this one with listener.py select. Otherwise create it again.'
            return claims[0],None
    if chosen:return chosen,None
    return None,' '.join(['The title does not name a registered thread, so nothing will pick it up. '+use,*broken])
def checksum(w):return hash_request(json.loads(research.order_input(w)))
def selections():
    """Orders the owner picked, each for one exact input and registration. Anything unreadable or incomplete is no selection."""
    try:saved=json.loads(queues.private(queues.STATE/'selected.json').read_text())
    except (OSError,ValueError):return {}
    def whole(e):
        return (isinstance(e,dict) and all(isinstance(e.get(k),str) for k in ('project','sha256')) and
                all(type(e.get(k)) is int for k in ('version','at')) and isinstance(e.get('route'),dict) and set(e['route'])==set(IDENTITY))
    return {oid:e for oid,e in saved.items() if whole(e)} if isinstance(saved,dict) else {}
def route(c,project,w,picked=None):
    """resolve() for one stored order. A selection lifts only its age rule, or addresses a title that names no thread."""
    picked=picked or selections().get(w.work_order_id)
    if not picked or project in c['separate_authority']:return resolve(c,project,w.title,w.created_at_ms)
    # Its own attempts and revisions change the version. Until the first one, the selection is for exactly what the owner saw.
    if (picked['sha256']!=checksum(w) or
            picked['version']!=w.version and not (queues.STATE/w.work_order_id/'reservation.json').exists()):
        row,_=resolve(c,project,w.title,w.created_at_ms)
        return row,None if row else 'It changed after the owner selected it. The owner can check it and select its current version.'
    chosen=next((r for r in rows(c,project) if same(r,picked['route']) and not problem(c,r)),None)
    if not chosen:return None,'The thread the owner selected it for is no longer registered as it was. The owner can select it again.'
    row,why=resolve(c,project,w.title,None,chosen)
    if row and not same(row,chosen):return None,'Its title now leads to another thread than the one the owner selected. The owner can select it again.'
    # A later start time also covers earlier selections. After a restore that keeps work already sent from being sent again.
    if row and picked['at']<=max(c['after_ms'],row.get('after_ms',0)):
        return None,'The owner selected it before the start time its route has now. The owner can check it and select it again.'
    return row,why
def json_name(n):return '"'+n.strip()+': "'

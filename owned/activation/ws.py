"""The independent reviewer's own thread. Who it is comes from owner config, whether it is free from Codex."""
import json,re,subprocess,time
from contextlib import contextmanager
from pathlib import Path
import routes
@contextmanager
def session(c):
    from websockets.exceptions import WebSocketException
    from websockets.sync.client import unix_connect
    cli=routes.program(routes.host(c,c['reviewer']['host']))
    said=subprocess.check_output([cli,'app-server','daemon','version'],timeout=10)
    try:socket=json.loads(said)['socketPath']
    except (KeyError,TypeError,ValueError):socket=None
    if not socket or not isinstance(socket,str):raise ConnectionError('the reviewer daemon names no socket')  # It is not running.
    try:proc=unix_connect(path=socket,uri='ws://localhost/',open_timeout=4,close_timeout=1,max_size=None)
    except WebSocketException as exc:raise ConnectionError('reviewer connection failed') from exc
    serial=0
    def call(method,**params):
        nonlocal serial
        serial+=1
        end=time.monotonic()+5
        try:proc.send(json.dumps(dict(id=serial,method=method,params=params)))
        except WebSocketException as exc:raise ConnectionError('reviewer connection lost') from exc
        while time.monotonic()<end:
            try:frame=proc.recv(timeout=5)
            except WebSocketException as exc:raise ConnectionError('reviewer connection lost') from exc
            obj=json.loads(frame)
            if obj.get('id')==serial and 'method' not in obj:
                if 'error' in obj:raise ValueError((method,obj['error'].get('code')))
                return obj['result']
        raise TimeoutError(method)
    try:
        call.init=call('initialize',clientInfo=dict(name='swarmarium',version='0.4.0'),capabilities=dict(experimentalApi=True))
        proc.send(json.dumps(dict(method='initialized',params={})))
        yield call
    finally:proc.close()
def check(c):
    """eligible: the right thread under the right account. ready: it can take a review now."""
    r=c['reviewer']
    with session(c) as call:
        a=call('account/read',refreshToken=False).get('account') or {}
        t=call('thread/read',threadId=r['thread'],includeTurns=False)['thread']
        q=call('thread/queue/list',threadId=r['thread'],limit=1)
        try:home=Path(call.init['codexHome']).samefile(Path(r.get('home','~/.codex')).expanduser())
        except OSError:home=False  # A folder that is not there is not the registered one.
        eligible=(home and t.get('id')==r['thread'] and a.get('type')=='chatgpt' and (a.get('email') or '').lower()==r['account'].lower())
        return dict(eligible=eligible,ready=eligible and t['status']['type'] in ('idle','notLoaded') and not q['data']
                    and not q.get('nextCursor') and not t.get('pendingRequestCount'))
def deliver(c,prompt):
    """One queue attempt. Return its ID, or None when delivery cannot be confirmed. It raises only if the command never ran."""
    tid=c['reviewer']['thread']
    cli=routes.program(routes.host(c,c['reviewer']['host']))
    child=subprocess.Popen([cli,'queue','--thread',tid,'--message',prompt],stdin=subprocess.DEVNULL,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL)
    try:
        out=child.communicate(timeout=20)[0].decode('utf-8','replace')
        m=re.fullmatch(r'Queued message ([0-9a-f-]{36}) for thread '+re.escape(tid)+r'\.',out.strip())
        return m[1] if child.returncode==0 and m else None
    except Exception:return None  # It started, so it may have been delivered.
    finally:
        if child.poll() is None:child.kill();child.wait()
        child.stdout.close()
def find(c,order,sha):
    """Exact readback of one earlier delivery. None is not proof of absence."""
    tid=c['reviewer']['thread']
    def holds(value):
        if isinstance(value,str):return order in value and sha in value
        return any(map(holds,value.values() if isinstance(value,dict) else value)) if isinstance(value,(dict,list)) else False
    with session(c) as call:
        for m in call('thread/queue/list',threadId=tid,limit=100)['data']:
            if holds(m):return m.get('id') or 'queued'
        for t in call('thread/read',threadId=tid,includeTurns=True)['thread'].get('turns',[]):
            if any(i.get('type')=='userMessage' and holds(i) for i in t.get('items',[])):return t['id']

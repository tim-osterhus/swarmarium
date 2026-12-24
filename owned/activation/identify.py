"""Print a candidate for owner review. Never resume a thread, create a turn, or change a policy.
Save the output to a file, check it, then use listener.py register FILE.
usage: identify.py PROJECT NAME HOST THREAD ROLE CWD   (HOST must already be in policy.json hosts)"""
import json,os,sys,subprocess,time,uuid,re
from pathlib import Path
sys.path[:0]=[str(Path(__file__).resolve().parent),str(Path(__file__).resolve().parents[1])]
import queues,routes,targets
def need(ok,reason):
    if not ok:raise routes.Setup(reason)
def canonical(tid):
    try:return str(uuid.UUID(tid))==tid
    except ValueError:return False
def preview(c,project,name,host,tid,role,cwd):
    need(re.fullmatch(queues.NAME,project),'PROJECT must be a project name from owner.py create.')
    need(targets.key(name),'NAME needs at least one letter or digit.')
    need(re.fullmatch('[a-z][a-z0-9-]*',role),'ROLE must be a short lowercase word.')
    need(canonical(tid),'THREAD must be the full thread ID.')
    need(tid!=c['reviewer'].get('thread'),'That is the reviewer thread. It cannot also build. Choose another thread.')
    system=routes.host(c,host)['os']
    with subprocess.Popen(routes.command(c,host),stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL) as child:
        t=routes.dt._Transport(child,tid,lambda *args:False)
        try:
            init=t._call("initialize",clientInfo=dict(name="swarmarium",version="1"),capabilities={"experimentalApi":True})
            t._send(dict(method="initialized",params={}))
            a=t._call("account/read",refreshToken=False)
            meta=t._call("thread/read",threadId=tid,includeTurns=False)["thread"]
            need(not meta.get("attachedToThreadId"),'That thread is attached to another thread. Choose the main thread.')
            need(meta["cwd"]==cwd,f'That thread works in {meta["cwd"]}, not in {cwd}. Check the thread, or give its own folder.')
            try:pin=routes.identity(role,tid,init,a,meta,system)
            except ValueError:raise routes.Setup('That is not a saved thread of a ChatGPT account signed in on that host.') from None
            row=dict(project=project,name=name,host=host,thread=tid,role=role,pin=pin,model=meta['model'],after_ms=time.time_ns()//1000000)
            if why:=targets.problem(c,row):raise routes.Setup('This thread cannot be registered: '+why+'.')
            return row
        finally:
            try:child.stdin.close()
            except OSError:pass
            try:child.wait(5)
            except subprocess.TimeoutExpired:child.kill()
def main(args):
    """One line the owner can act on, whatever is wrong."""
    if len(args)!=6:raise SystemExit(__doc__.splitlines()[-1])
    try:c=json.loads(queues.private(queues.STATE/'policy.json').read_text())
    except FileNotFoundError:raise SystemExit('There is no policy yet. Run listener.py init FILE first.') from None
    except PermissionError:
        if os.name=='posix':raise
        raise SystemExit('Owner services need macOS or Linux. Run identify.py there.') from None
    try:print(json.dumps(preview(c,*args)))
    except (routes.dt.Hold,ValueError,KeyError,OSError,subprocess.SubprocessError) as exc:
        kind,reason=routes.trouble(exc)
        raise SystemExit('That host is not reachable. Check that it is on and signed in, and that Codex starts there.' if kind=='host'
                         else reason or 'The thread could not be read: '+type(exc).__name__+'.') from None
if __name__=='__main__':main(sys.argv[1:])

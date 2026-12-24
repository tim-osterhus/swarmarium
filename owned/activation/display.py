"""Read-only status from the listener's own observations and the owner's routes."""
import json,time
import locks as fcntl
import queues,routes,targets
from swarmarium import attention,creator_access,launch_authority
from activation_status import FRESH_MS,describe,order as wording
def now():return time.time_ns()//1000000
def read(name):return json.loads(queues.private(queues.STATE/name).read_text())
def alive():
    """The listener holds this lock for as long as it runs."""
    try:
        with (queues.STATE/'listener.lock').open() as f:
            fcntl.flock(f,fcntl.LOCK_SH|fcntl.LOCK_NB)
            return False
    except BlockingIOError:return True
    except OSError:return False
def health():
    try:
        h=read('health.json')
        if 0<=now()-h['at']<FRESH_MS and alive():return h,'current'
    except (OSError,ValueError,KeyError):h={}
    return h,'stale' if alive() else 'offline'
def dispatch(project,grant):
    try:
        c=read('policy.json')
        if project in c['separate_authority']:return 'The project owner must approve each worker. Nothing is picked up automatically here.'
        names=targets.names(c,project)
        if not names:return targets.resolve(c,project,'')[1]+' request_worker requires owner approval.'
        if hold:=routes.usage_shown(c,targets.rows(c,project)):return hold+' request_worker requires owner approval.'
        h,seen=health()
        phases=[o['phase'] for o in h.get('orders',{}).values() if o.get('project')==project]
        label=describe(enabled=not queues.paused(project),observation=seen,remaining=h.get('remaining'),
                       expires_ms=grant['expires'],now_ms=now(),phases=phases)
        why=h.get('projects',{}).get(project) if seen=='current' else None
        return (label+(' '+why if why else '')+' Start the title with one of '+json.dumps([n+': ' for n in names])+
                '. '+(f"Limit {c['daily_limit']} per day ({queues.settings()['timezone']})." if 'daily_limit' in c else 'No daily limit.')+' request_worker requires owner approval.')
    except Exception:return 'Pickup status is unavailable. request_worker requires owner approval.'
def pickup(project,oid):
    """Why this order is or is not moving: the listener's recorded view, as every other read shows it, or its title until there is one."""
    try:
        with queues.opened(project) as (d,s,i),s._transaction() as db:
            w=s._load_work_order(db,oid)
            launch=launch_authority.latest(db,oid)
            named=bool(launch and 'selection' in launch.get('supervised',{})) or not creator_access._binding(db,oid)
            view=attention.pickup_view(s,db,w,listed=named)  # As the six reads ask for it.
        if w.status=='APPROVED':return 'Complete.'
        if view:return view['detail']
        if moved:=attention.moved_on(w,health()[1]=='current'):return moved['detail']
        row,why=targets.route(read('policy.json'),project,w)
        if not row:return wording(dict(phase='unrouted',reason=why))
        if queues.paused(project):return wording(dict(phase='paused'))
        said=wording(dict(phase='waiting',reason=f"Addressed to {row['name']}. Waiting for pickup."))
        return said if health()[1]=='current' else attention.offline(said)
    except Exception:return 'Pickup status is unavailable.'

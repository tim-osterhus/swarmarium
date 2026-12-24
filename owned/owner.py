"""Local owner commands for the creator queues. None of these is exposed to a creator or over a network."""
import argparse, json, os, re, secrets, sys, tempfile, time
from contextlib import contextmanager
from pathlib import Path
from swarmarium import creator_access, enrollment, orchestration, peer, peer_secrets, research, standing, supervised
from swarmarium import launch_authority as ledger
from swarmarium.models import ConflictError, SwarmariumError
from swarmarium.store import SqliteStore
sys.path.insert(0,str(Path(__file__).resolve().parent))
import queues as q

def atomic(path, text):
    with tempfile.NamedTemporaryFile(mode='w',dir=path.parent,delete=False) as tmp:
        tmp.write(text)
        tmp.flush()
        os.fsync(tmp.fileno())
    os.replace(tmp.name,path)

def init(**chosen):
    """Name this home's owner and its one creator identity. They are part of every enrollment, so they are set once."""
    settings=q.check_settings(chosen)
    q.ROOT.mkdir(mode=0o700,parents=True,exist_ok=True)
    q.private(q.ROOT,True)
    if (q.ROOT/'settings.json').exists():raise FileExistsError('This owner home is already set up')
    for p in (q.ROOT/'projects',q.ROOT/'keys',q.STATE.parent,q.STATE):p.mkdir(mode=0o700,exist_ok=True)
    atomic(q.ROOT/'settings.json',json.dumps(settings))

def create(name):
    d = q.home(name)
    me = q.settings()
    for p in (q.ROOT/'projects', q.ROOT/'keys'):
        p.mkdir(exist_ok=True, mode=0o700)
        q.private(p,True)
    d.mkdir(mode=0o700)
    with SqliteStore(d/'authority.sqlite') as store:
        info = store.initialize_project(me['owner'],name)
        invitation = store.create_invitation(device_id=me['creator_device'],agent_id=me['creator'],
            member_id=me['owner']+'-'+me['creator'],permissions=['work:read','work:create'])
        device, parent = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        paired = store.pair_device(invitation['invitation'],installation_id=info['installation_id'],
                                   device_key=device,agent_token=parent)
        expected = enrollment.fingerprint(invitation,device,parent)
        if paired['fingerprint'] != expected:
            raise PermissionError
        store.decide_device(invitation['device_id'],expected,approve=True)
        peer_secrets.create_keys(q.ROOT/'keys'/name)
        wraps(name)
        atomic(d/'device.sealed',peer_secrets.seal('device',device,info['installation_id']).decode())
        issue(store,d,info)
        atomic(d/'owner.json',json.dumps(info))

def wraps(name):
    for kind in ('device','worker'):
        f=q.private(q.private(q.ROOT/'keys'/name,True)/(kind+'.wrap'))
        os.environ['SWARMARIUM_'+kind.upper()+'_WRAP_FILE']=str(f)

def issue(store,d,info,*,publish=True):
    g=orchestration.issue_orchestrator(store,q.actor(),allow_launch=True,ttl_seconds=86400)
    sealed=peer_secrets.seal('worker',g['token'],info['installation_id']).decode()
    result=dict(sealed=sealed,grant=g['grant_id'],expires=g['expires_at_ms'])
    if publish: atomic(d/'connection.json', json.dumps(result))
    return result

def save_pins(d,items):
    path=d/'creator-read.json'
    if not items:
        path.unlink(missing_ok=True)
        return
    q.pins(items)
    atomic(path,json.dumps(items[0] if len(items)==1 else items))

def pin_read(d,receipt):
    if receipt['active'] is not True: raise PermissionError
    prior=q.bindings(d)
    value={k:receipt[k] for k in ('grant_id','work_order_id','generation')}
    if receipt['work_order_id'] in prior and prior[receipt['work_order_id']]!=value: raise PermissionError
    prior[receipt['work_order_id']]=value
    save_pins(d,list(prior.values()))

def finish_rotation(d,store):
    # The sealed next connection is staged before SQLite commit. Only publish a committed move.
    pending=d/'creator-renewal.json'
    if not pending.exists(): return
    data=json.loads(q.private(pending).read_text())
    new=data['next']
    old=data['previous']
    with store._transaction() as db:
        if not db.execute("SELECT 1 FROM scoped_grants WHERE grant_id=?",(new['grant'],)).fetchone():
            pending.unlink()
            return
        moved=[]
        for previous in (q.pins(old) if old else {}).values():
            b=creator_access._binding(db,previous['work_order_id'])
            if (not b or not b['active'] or b['grant_id']!=new['grant']
                    or b['work_order_id']!=previous['work_order_id'] or b['generation']!=previous['generation']+1
                    or json.loads(q.private(d/'connection.json').read_text())['grant'] not in (previous['grant_id'],new['grant'])):
                raise PermissionError
            moved.append({k:b[k] for k in ('grant_id','work_order_id','generation')})
    save_pins(d,moved)
    atomic(d/'connection.json', json.dumps(new))
    pending.unlink()

def attempts(oid):
    """Every pickup attempt kept for one order, oldest first."""
    first=q.STATE/oid
    later=sorted(first.glob('attempt-*'),key=lambda p:int(p.name.split('-')[1]))
    return [p for p in (first,*later) if (p/'reservation.json').is_file()]

def route_of(store):
    """The project's one route and its standing rule, or an empty one."""
    with store._transaction() as db:
        found=(db.execute("SELECT 1 FROM sqlite_schema WHERE name='supervised_route'").fetchone()
               and db.execute('SELECT route FROM supervised_route').fetchone())
        return json.loads(found[0]) if found else {},standing._latest(db)

def end(store,route,rule,reason):
    """standing.revoke() from the database alone, for an attempt that lost its own key. The owner's home is the authority."""
    with store._transaction(write=True) as db:
        me=json.loads(db.execute('SELECT identity_json FROM scoped_grants WHERE grant_id=?',(route['peer_id'],)).fetchone()[0])
        peer.stop(store,db,route,me,reason)
        if rule and rule['route'].get('peer_id')==route['peer_id']:
            db.execute('UPDATE standing_rules SET revoked_ms=coalesce(revoked_ms,?) WHERE revision=?',(store._now_ms(),rule['revision']))
            standing._stop(store,db,rule['revision'],reason)

def free(store):
    """End a route the listener made and no readable attempt has any more. The attempt itself stays as it is."""
    route,rule=route_of(store)
    if not re.fullmatch('owner-builder-[0-9a-f]{12}',route.get('builder','')) or 'peer_id' not in route: return
    with store._transaction() as db:
        if not db.execute('SELECT 1 FROM scoped_grants WHERE grant_id=? AND revoked_ms IS NULL',(route['peer_id'],)).fetchone(): return
    end(store,route,rule,'ROUTE_REPLACED')

def retire(store,project,path,*,replaced,stopped=False):
    """Free the project's one route from this attempt. Its launch, reservation and answer stay as they are.
    replaced: only the route moved on, so a confirmed answer may still be recorded later.
    stopped: the owner ended it, which also counts when a renewal had moved the route on before."""
    if not any((path/n).exists() for n in ('roles.json','dispatcher.private')): return  # It never had one.
    try: builder=json.loads(q.private(path/'roles.json').read_text())['builder']
    except (KeyError,OSError,TypeError,ValueError): builder=None
    route,rule=route_of(store)
    # Damaged. An attempt that has not given up its route still has it, as a project has only one.
    if not route or route.get('builder')!=builder and (builder or (path/'released.json').exists()): return
    if rule and rule['route'].get('peer_id')==route['peer_id']:
        if rule['revoked_ms'] is not None:  # Already ended. Only a stop after a mere replacement changes the reason recorded then.
            if stopped:
                with store._transaction(write=True) as db: supervised.stop_affected(store,db,'POLICY_REVOKED',grant_id=route['peer_id'])
            return
        reason='ROUTE_REPLACED' if replaced else 'POLICY_REVOKED'
        try: standing.revoke(store,json.loads(q.private(path/'dispatcher.private').read_text()),project_id=project,revision=rule['revision'],reason=reason)
        except (OSError,ValueError,SwarmariumError): end(store,route,rule,reason)
    else: orchestration.revoke_grant(store,route['peer_id'])

STOPPED=('held','cancel_requested')
class Live(Exception): pass

@contextmanager
def step(store):
    """One order's part of a shared rotation. A refusal leaves nothing of it behind."""
    db=store.current
    db.execute('SAVEPOINT step')
    try: yield
    except BaseException:
        db.execute('ROLLBACK TO step')
        raise
    finally: db.execute('RELEASE step')

def unresolved(db,grant):
    if not db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='launches'").fetchone(): return []
    rows=[json.loads(raw) for raw, in db.execute("SELECT record FROM launches WHERE unresolved=1")]
    return [r for r in rows if r['grant_id']==grant and r['state'] not in STOPPED]

def rotate(name,d,store,info,last):
    """Move every order of this access to its replacement in one transaction. Raise Live while a launch depends on the old one."""
    pins=list(q.bindings(d).values())
    left={}
    now=int(time.time()*1000)
    device=q.unlock(d,'device',q.private(d/'device.sealed').read_text(),info['installation_id'])
    with q.KEYS, store.rotation() as db:
        wraps(name)
        for r in unresolved(db,last['grant']):
            paths=attempts(r['request']['work_order_id'])[-1:] if r['attempt_id'] else []
            if r['expires_at_ms']>now and not any((p/'uncertain.json').exists() for p in paths): raise Live
            # Started, then its connection was lost or its lease ran out. Uncertain, not running.
            # A stop by the owner has already been recorded by the listener. A pause alone decides nothing about this one.
            for path in paths:
                retire(store,name,path,replaced=True)
        if last['expires']>now:
            # Orders nobody has bound yet belong to this same valid access. Never take one from an earlier access.
            for oid, in db.execute("""SELECT o.work_order_id FROM work_orders o JOIN scoped_order_origin g USING(work_order_id)
                    WHERE o.created_by=? AND o.status='OPEN' AND g.grant_id=?""",(q.actor(),last['grant'])).fetchall() \
                    if db.execute("SELECT 1 FROM sqlite_schema WHERE name='scoped_order_origin'").fetchone() else ():
                if creator_access._binding(db,oid): continue
                wo=store._load_work_order(db,oid)
                try:
                    with step(store):
                        pins.append(creator_access.enable(store,grant_id=last['grant'],work_order_id=oid,
                            expected_version=wo.version,input_sha256=supervised._sha(research.order_input(wo))))
                except ConflictError as exc: left[oid]=exc.code
        store.renew_agent(device,installation_id=info['installation_id'],agent_token=secrets.token_urlsafe(32))
        new=issue(store,d,info,publish=False)
        moved=[]
        for pin in pins:
            pin={k:pin[k] for k in ('grant_id','work_order_id','generation')}
            try:
                with step(store):
                    creator_access.rotate(store,work_order_id=pin['work_order_id'],grant_id=pin['grant_id'],
                                          expected_generation=pin['generation'],replacement_grant_id=new['grant'])
                moved.append(pin)
            except ConflictError as exc:
                if exc.code!='ACTIVE_ASSIGNMENT': raise
                row=ledger.latest(db,pin['work_order_id'])
                if row and row['state'] not in STOPPED: raise Live from None
                left[pin['work_order_id']]=exc.code
        orchestration.revoke_grant(store,last['grant'])
        atomic(d/'creator-renewal.json',json.dumps(dict(previous=moved,next=new)))
    if left:
        path=d/'left-behind.json'
        prior=json.loads(q.private(path).read_text()) if path.exists() else {}
        atomic(path,json.dumps(prior|left))

def maintain(name, renew_before_ms=3600000):
    with q.opened(name,owner=True) as (d,store,info):
        if (d/'paused').exists(): return 'paused'
        finish_rotation(d,store)
        last=json.loads(q.private(d/'connection.json').read_text())
        me=q.settings()
        # Never recreate revoked access. Parent rotation invalidates the previous scoped grant.
        with store._transaction() as db:
            row=db.execute('''SELECT g.revoked_ms, e.agent_revoked_at_ms, e.device_revoked_at_ms,
                   a.active, g.parent_hash=a.token_hash, a.permissions_json
                   FROM scoped_grants g JOIN actors a ON a.actor_id=?
                   JOIN enrolled_devices e ON e.agent_id=a.actor_id
                   WHERE g.grant_id=? AND e.device_id=? ''',(me['creator'],last['grant'],me['creator_device'])).fetchone()
        if not row or tuple(row[:5])!=(None,None,None,1,1) or set(json.loads(row[5]))!={'work:read','work:create'}:
            return 'disabled'
        if last['expires'] > time.time()*1000 + renew_before_ms: return 'current'
        if any(last['grant']!=p['grant_id'] for p in q.bindings(d).values()):
            return 'disabled'
        try: rotate(name,d,store,info,last)
        except Live: return 'deferred'
        finish_rotation(d,store)
        return 'renewed'

def inbox(name, detail=False):
    with q.opened(name) as (d,store,info), store._transaction() as db:
        rows=[store._load_work_order(db,oid) for oid, in db.execute("""SELECT work_order_id FROM work_orders
              WHERE created_by=? AND status!='APPROVED' ORDER BY created_at_ms""",(q.actor(),)).fetchall()]
        # The version and digest name exactly one input for listener.py select.
        orders=[dict(id=w.work_order_id,version=w.version,sha256=supervised._sha(research.order_input(w)),status=w.status,
                     **(dict(title=w.title,description=w.description) if detail else {})) for w in rows]
        requests=[]
        if db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='launches'").fetchone():
            for raw, in db.execute('SELECT record FROM launches WHERE unresolved=1'):
                r=json.loads(raw)
                if r['requester']==q.actor() and (r['attempt_id'] or r['expires_at_ms']>time.time()*1000):
                    requests.append(dict(id=r['launch_id'],state=r['state'],expires=r['expires_at_ms']))
        left=d/'left-behind.json'
        # These stayed on replaced access. Their creator must submit them again.
        return dict(orders=orders,requests=requests,**({'left_behind':json.loads(q.private(left).read_text())} if left.exists() else {}))

if __name__=='__main__':
    p=argparse.ArgumentParser()
    ops=p.add_subparsers(dest='operation',required=True)
    first=ops.add_parser('init',help='Set up this private owner home once')
    first.add_argument('--owner',default='owner')
    first.add_argument('--creator',default='creator')
    first.add_argument('--creator-device',default='creator-device')
    first.add_argument('--timezone',default='UTC',help='IANA name. The daily allowance resets at its midnight')
    for op in ('create','inbox','pause','resume','maintain'): ops.add_parser(op).add_argument('project')
    args=p.parse_args()
    name=getattr(args,'project',None)
    if args.operation=='init': init(owner=args.owner,creator=args.creator,creator_device=args.creator_device,timezone=args.timezone)
    elif args.operation=='create': create(name)
    elif args.operation=='inbox': print(json.dumps(inbox(name,True),indent=2))
    elif args.operation=='maintain': print(maintain(name))
    else:
        with q.opened(name,owner=True) as (d,store,info):
            if args.operation=='pause': (d/'paused').touch()
            else: (d/'paused').unlink(missing_ok=True)

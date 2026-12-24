"""One disposable private authority for a single approved text order.

Two periods with separate ends:
- Execution. Pairing, the decision and one bounded release. It ends with the
  worker's consent, and close_execution() revokes everything that could run work.
- Review. The submitted answer waits in private.db. review() records the verdict
  later, from a new process if need be, with no server, worker or model call.

Importing this file reads nothing. Everything about the order comes from the owner's order file.
"""
from contextlib import contextmanager
import hashlib,json,os,re,secrets,threading,time
from swarmarium import budgets,creator_access,orchestration,peer,scoped_grants,standing,supervised
from swarmarium.client import SwarmariumClient
from swarmarium.http_api import create_server
from swarmarium.models import canonical_json,hash_request
from swarmarium.store import SqliteStore
if not __debug__:raise SystemExit('Run without -O. The checks here must stay on.')
EXECUTION_MS=18*60*1000
RELEASE_MS=5*60*1000
REVIEW_SECONDS=14*24*3600
SPEC={'project','fields','input_sha256','expected_result','expected_text','model','effort','approver','reviewer','request_owner','worker_owner'}
def verified(spec):
 """The owner's one order. Nobody may both build and judge it, and the text must be the text that was agreed."""
 assert isinstance(spec,dict) and set(spec)==SPEC,'The order file needs exactly: '+', '.join(sorted(SPEC))
 assert set(spec['fields'])=={'title','description','payload'}
 assert hash_request(spec['fields'])==spec['input_sha256'],'The order text differs from its agreed digest'
 names=[spec[k] for k in ('project','approver','reviewer','request_owner','worker_owner')]
 assert all(isinstance(n,str) and re.fullmatch('[a-z][a-z0-9-]{0,62}',n) for n in names)
 assert spec['reviewer'] not in (spec['approver'],spec['worker_owner']) and spec['approver']!=spec['worker_owner']
 assert all(isinstance(spec[k],str) and spec[k].strip() for k in ('expected_result','expected_text','model','effort'))
 return spec
def ms():return time.time_ns()//1000000
def save(path,o):
 """Whole file or no file, and never a second version."""
 tmp=path.with_suffix('.writing')
 tmp.unlink(missing_ok=True)
 with os.fdopen(os.open(tmp,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600),'wb') as f:
  f.write(canonical_json(o).encode());f.flush();os.fsync(f.fileno())
 os.link(tmp,path);tmp.unlink()
def load(path):return json.loads(path.read_bytes())
def take(path,deadline):
 while ms()<deadline:
  if (path.parent/'STOP').exists():raise RuntimeError('Stopped by the owner')
  if path.is_file():return load(path)
  time.sleep(.5)
 raise TimeoutError(path.name)
PERMS={'creator':['work:read','work:create'],'dispatcher':['work:read'],'reviewer':['work:read','work:review'],'builder':['work:read','work:claim','work:submit']}
RUNS=('builder','dispatcher')
def invite(store,role):
 # The creator and reviewer only read and review after the run, so theirs may outlive it.
 return store.create_invitation(member_id='member-'+role,device_id='device-'+role,agent_id=role,permissions=PERMS[role],
                                agent_ttl=1800 if role in RUNS else REVIEW_SECONDS)
def accounting(store):
 """Reserved attempts, settled units, settled attempts."""
 with store._transaction() as db:
  return list(db.execute('select count(*),coalesce(sum(actual),0),count(settled_ms) from budget_operations').fetchone())
@contextmanager
def serve(server):
 with server:
  thread=threading.Thread(target=server.serve_forever,args=(.1,),daemon=True)
  thread.start()
  try:yield server.server_port
  finally:server.shutdown();thread.join(4)
class Authority:
 def __init__(self,root,store,spec):
  self.root=root;self.s=store;self.spec=spec
  self.install=store.initialize_project('authority',spec['project'])['installation_id']
  self.devices={};self.actors={}
  for r in ('creator','dispatcher','reviewer'):
   i=invite(store,r);d,w=secrets.token_urlsafe(32),secrets.token_urlsafe(32)
   paired=store.pair_device(i['invitation'],installation_id=self.install,device_key=d,agent_token=w)
   store.decide_device(i['device_id'],paired['fingerprint'],approve=True)
   self.devices[r]=d;self.actors[r]=w
  self.g=orchestration.issue_orchestrator(store,'creator',ttl_seconds=REVIEW_SECONDS)
  budgets.configure(store,'requests',1)
  self.invite=invite(store,'builder')
  self.execution_until=ms()+EXECUTION_MS
  self.order=self.policy=None
 def configure(self,packet,p):
  self.p=p
  self.route=supervised.configure(self.s,creator='creator',builder='builder',reviewer='reviewer',dispatcher='dispatcher',agent_profile=p,reset_at_ms=self.execution_until+5000,**packet['peer_binding'])
 def accounting(self):return accounting(self.s)
 def idle(self):
  v=peer.waiting(self.s,peer_id=self.route['peer_id'])
  assert v['state']=='observed' and v['policy_revision']==1 and v['expires_at_ms']>ms()
  return v
 def status(self):
  return self.client.scoped_call('work_status',dict(work_order_id=self.order))
 def intake(self):
  digest=self.spec['input_sha256']
  assert not self.order and self.accounting()==[0,0,0]
  self.idle()
  fields={k:v for k,v in self.spec['fields'].items() if v!={}}
  self.order=self.client.scoped_call('create_work_order',dict(fields,idempotency_key='order-'+digest[:32]))['work_order_id']
  creator_access.enable(self.s,work_order_id=self.order,grant_id=self.g['grant_id'],expected_version=1,input_sha256=digest)
  self.selection=dict(work_order_id=self.order,version=1,input_sha256=digest,expected_result=self.spec['expected_result'])
  # Beside private.db, readable by the same account only. No server accepts these after the run.
  save(self.root/'review-access.json',dict(order=self.order,project=self.spec['project'],reviewer=self.actors['reviewer'],creator=self.g['token'],grant_id=self.g['grant_id'],peer_id=self.route['peer_id'],input_sha256=digest))
  return self.status()
 def release(self,until):
  now=ms()
  assert now<until<=min(now+RELEASE_MS,self.execution_until)
  assert self.status()['status']=='OPEN' and self.status()['version']==1 and self.accounting()==[0,0,0]
  self.idle()
  self.policy=standing.install(self.s,self.devices['dispatcher'],project_id=self.spec['project'],expected_revision=0,creator_grant_id=self.g['grant_id'],workspace=self.route['pool'],task=self.spec['expected_result'],max_input_bytes=self.p.get('max_input_bytes'),max_requests=1,expires_at_ms=until,ordinary_intake=False,selection=self.selection)
  return self.policy
def evidence(store,access,spec):
 """The exact submitted answer. Safe to repeat, from any process."""
 e=supervised.inspect_evidence(store,access['reviewer'],project_id=access['project'],work_order_id=access['order'],include_actions=True)
 assert e['actions']==[] and e['text']==spec['expected_text'] and e['sha256']==hashlib.sha256(e['text'].encode()).hexdigest()
 assert accounting(store)==[1,1,1]
 return e
def order_state(store,access):
 return orchestration.scoped_call(store,access['creator'],'work_status',dict(work_order_id=access['order']))
def close_execution(store,root,peer_id=None):
 """End everything that could still run or start work. Keeps the answer and its review."""
 if peer_id:
  with store._transaction() as db:
   row=db.execute('SELECT revoked_ms FROM scoped_grants WHERE grant_id=?',(peer_id,)).fetchone()
  if row and row[0] is None:scoped_grants.revoke_grant(store,peer_id)
 for r in RUNS:store.revoke_access(device_id='device-'+r)
 with store._transaction() as db:
  sessions=db.execute('select count(*) from worker_sessions').fetchone()[0] if peer_id else 0
 assert not sessions
 if not (root/'execution-closed.json').exists():save(root/'execution-closed.json',dict(at_ms=ms(),worker_sessions=sessions))
def cleanup(store,root,grant_id,peer_id=None,order=None):
 close_execution(store,root,peer_id)
 if order and (record:=binding(store,order)) and record['active']:
  creator_access.withdraw(store,work_order_id=order,grant_id=grant_id,expected_generation=record['generation'])
 scoped_grants.revoke_grant(store,grant_id)
 for r in PERMS:store.revoke_access(device_id='device-'+r)
 with store._transaction() as db:
  assert db.execute('select count(*) from enrolled_devices where device_revoked_at_ms is null').fetchone()==(0,)
  remaining=db.execute('select count(*) from scoped_grants where revoked_ms is null').fetchone()[0]
 assert not remaining
 if not (root/'cleanup.json').exists():save(root/'cleanup.json',dict(devices=0,unrevoked=remaining,worker_sessions=0))
 (root/'review-access.json').unlink(missing_ok=True)
def binding(store,order):
 with store._transaction() as db:return creator_access._binding(db,order)
def review(root,spec):
 """Record the independent verdict on the saved submission. Runs no work and needs no worker."""
 access=load(root/'review-access.json');verdict=load(root/'verdict.json');report=load(root/'for-review.json')
 with SqliteStore(root/'private.db') as store:
  close_execution(store,root,access['peer_id'])
  assert access['input_sha256']==spec['input_sha256']
  e=evidence(store,access,spec)
  assert report['order']==access['order'] and report['evidence']==e
  assert verdict['reviewer']==spec['reviewer'] and verdict['work_order_id']==access['order'] and verdict['revision']==1
  assert verdict['sha256']==e['sha256'] and verdict['decision'] in ('APPROVE','REQUEST_CHANGES') and verdict['notes'].strip()
  approve=verdict['decision']=='APPROVE'
  store.review_work_order(access['reviewer'],work_order_id=access['order'],expected_version=3,submission_revision=1,artifact_sha256=e['sha256'],verdict=verdict['decision'],notes=verdict['notes'],idempotency_key='review-'+access['order'])
  r=order_state(store,access)
  assert r['status']==('APPROVED' if approve else 'CHANGES_REQUESTED') and r['version']==4
  assert not approve or r['evidence']['text']==spec['expected_text']
  assert accounting(store)==[1,1,1]
  name='approved.json' if approve else 'changes-requested.json'
  if not (root/name).exists():save(root/name,dict(ts=ms(),readback=r,settled=accounting(store),reviewed_sha256=hash_request(verdict)))
  cleanup(store,root,access['grant_id'],access['peer_id'],access['order'])
  return r
@contextmanager
def authority(root,spec):
 """The authority on this computer's loopback only, for as long as the execution period."""
 with SqliteStore(root/'private.db') as s:
  a=Authority(root,s,spec)
  try:
   with serve(create_server(s,'127.0.0.1',0,quiet=True)) as port:
    a.url='http://127.0.0.1:'+str(port)
    a.client=SwarmariumClient(a.url,a.g['token'])
    yield a
  finally:
   peer_id=a.route['peer_id'] if hasattr(a,'route') else None
   if a.order and submitted(s,a.order):close_execution(s,root,peer_id)
   else:cleanup(s,root,a.g['grant_id'],peer_id,a.order)
def submitted(store,order):
 with store._transaction() as db:
  return store._load_work_order(db,order).status=='SUBMITTED'

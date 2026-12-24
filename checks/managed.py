"""Whole participant flow on this computer: python checks/managed.py DIST macos|windows pause|withdraw [project]

The computer registers first, with nobody else present. Without `project` the owner then offers the one-text setup test and it is declined.
With it, the participant agrees to project work, two different jobs are done by a fake worker, and a second window stops it.
Uses the built kit, the real origin code, a disposable authority and a fake Codex. No outside traffic, credentials or task.
The kit for the other system runs here with a simulated platform report. That does not replace a run there. On Windows the owner
service, which itself supports only macOS, runs in this one process with a stand-in for its file lock.
"""
from contextlib import ExitStack
import hashlib, importlib, json, os, runpy, secrets, shutil, sys, tempfile, threading, time, zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

W=Path(__file__).resolve().parents[1]
# Synthetic decision fixture. Nothing here names a real project or person.
FIELDS=dict(title='Setup check',description='Which line contains the words blue ledger?\n1. red folder\n2. blue ledger\nReturn only its number.',payload={'tag':'demo'})
EXPECTED='2'
class Crash(BaseException):
 """Stands for a closed window or a lost computer."""

def windows_fixture():
 """One process, so no other can hold the owner's lock. This is not a claim that the owner service runs on Windows."""
 if os.name!='nt':return
 sys.modules.setdefault('fcntl',SimpleNamespace(LOCK_EX=2,LOCK_SH=1,LOCK_NB=4,LOCK_UN=8,flock=lambda *a:None))

def run(dist,target,action,project=None,observe=None):
 os.umask(0o077)
 windows_fixture()
 with tempfile.TemporaryDirectory() as temp, ExitStack() as stack:
  root=Path(temp).resolve()
  kit=root/'extracted'
  with zipfile.ZipFile(Path(dist)/f'swarmarium-{target}.zip') as z:z.extractall(kit)
  # The kit's own runtime comes first. Authority-only modules come from the staged source.
  sys.path[:0]=[str(kit),str(W/'guide')]
  sys.path.append(str(W))
  import swarmarium
  swarmarium.__path__.append(str(W/'swarmarium'))
  from werkzeug.test import EnvironBuilder
  from werkzeug.wrappers import Request
  from swarmarium import connect,registration,provision,orchestration,budgets,owner_agent as owner,participant_link as link
  from swarmarium.http_api import create_server
  from swarmarium.store import SqliteStore
  from swarmarium.enrollment_cli import make_private_directory
  from swarmarium.models import hash_request
  from owner import devices,enroll,relay
  import operator_window as manager
  setup=runpy.run_path(str(kit/'setup.py'));g=setup['main'].__globals__
  setup['verify'](kit,setup['PACKAGE'][1])
  # Codex is replaced by the disposable text peer behind the real provision.py.
  inner,app,base=root/'inner',root/'app',root/'Swarmarium Contributor'
  (inner/'tests').mkdir(parents=True);app.mkdir();make_private_directory(base)
  shutil.copytree(kit/'swarmarium',inner/'swarmarium');shutil.copyfile(kit/'provision.py',inner/'provision.py')
  for name in ('text_cli.py','text_peer.py'):
   (inner/'tests'/name).write_text((W/'tests'/name).read_text('utf8').replace('"platformOs": "linux"',f'"platformOs": "{target}"'))
  shutil.copyfile(kit/'setup.py',app/'setup.py')
  if project:
   for f in (W/'tests').glob('*.py'):
    if not (inner/'tests'/f.name).exists():shutil.copyfile(f,inner/'tests'/f.name)
   shutil.copytree(W/'swarmarium',inner/'swarmarium',dirs_exist_ok=True,ignore=lambda d,names:[n for n in names if (inner/'swarmarium'/n).exists()])
   # A simulation has no container to pin, so the settings file is asked for but not passed on.
   (app/'contribute.py').write_text(f"import runpy,sys\nif '--runtime' in sys.argv:\n i=sys.argv.index('--runtime');del sys.argv[i:i+2]\nsys.path.insert(0,{str(inner)!r})\nrunpy.run_path({str(inner/'tests/contributor_cli.py')!r},run_name='__main__')\n")
  (app/'provision.py').write_text(f"import runpy\nrunpy.run_path({str(inner/'tests/text_cli.py')!r},run_name='__main__')\n")

  s=stack.enter_context(SqliteStore(root/'fixture.db'))
  inst=s.initialize_project('authority','demo-project')['installation_id']
  def invite(role,rights):
   return s.create_invitation(agent_id=role,member_id='member-'+role,device_id='device-'+role,permissions=rights,agent_ttl=1800)
  for role,rights in [('creator',['work:read','work:create']),('reviewer',['work:read','work:review']),('dispatcher',['work:read'])]:
   inv=invite(role,rights)
   device=secrets.token_urlsafe(32)
   req=s.pair_device(inv['invitation'],installation_id=inst,device_key=device,agent_token=secrets.token_urlsafe(32))
   s.decide_device(inv['device_id'],req['fingerprint'],approve=True)
   if role=='dispatcher':dispatcher=device
  grant=orchestration.issue_orchestrator(s,'creator')
  budgets.configure(s,'requests',2 if project else 1)
  inv=invite('builder',['work:read','work:claim','work:submit'])
  end=int(time.time()*1000)+180000
  origin=stack.enter_context(create_server(s,'127.0.0.1',0,quiet=True))
  t=threading.Thread(target=origin.serve_forever,daemon=True);t.start()
  stack.callback(t.join,3);stack.callback(origin.shutdown)
  provision.MODE='simulation'
  folder=root/'participant-window'
  plan=manager.begin(folder,'demo',inv,target,hashlib.sha256((kit/'setup.py').read_bytes()).hexdigest(),origin.server_port,end,None if project else FIELDS)
  me=SimpleNamespace(locator='demo',expires=end,item='item')
  # The registered devices of this workspace. Both kits are the ones just built.
  state=root/'state';make_private_directory(state)
  known=devices.Devices(state,'demo-project','item',{t:(Path(dist)/f'swarmarium-{t}.zip').read_bytes() for t in ('macos','windows')})
  board=dict(assignments=dict(item=dict(project='Demo')))
  def rejected(f,*args):
   try:f(*args)
   except ValueError:return
   raise AssertionError('expected reconciliation')
  routes=[]
  def operator(op,m):
   if op=='request' and not (folder/'envelope.json').exists() and not (folder/'sent').exists():
    req=json.loads((folder/'request.json').read_bytes())
    args=m['proof'],inv,FIELDS,grant['grant_id'],'fixture-worker'
    if project:
     sys.path.insert(1,str(W))
     from tests.contributor_cli import context_pin
     args=m['proof'],inv,dict(installation_id=inst,project_id='demo-project',creator_member='member-creator',builder_member='member-builder',
      request_owner='alpha',worker_owner='beta',context_sha256=context_pin(),configuration_sha256='b'*64,proof_sha256='c'*64,proof_until_ms=end,
      model='example',harness='project-stdio',mode='simulation',required=['commandExecution'],max_input_bytes=150000,max_output_bytes=180000,max_requests=2,max_seconds=90)
    respond=manager.respond_project if project else manager.respond
    rejected(respond,folder,'0'*64,*args)
    respond(folder,None,None,*args[1:])  # The registered device's key matched it. The digests come from the files.
    assert req['registration']['device']==registered['device'] and KEY() not in json.dumps(req)
   if op=='compare' and not (folder/'approved.json').exists():
    m=json.loads((folder/'pending.json').read_bytes())
    p=json.loads((folder/'envelope.json').read_bytes())['profile']
    def witness(profile,receipt):
     assert (project or receipt is None) and profile==p and profile['mode']=='simulation'
     return dict(profile=owner.profile(p),scope='project',mode='simulation',boundary='reciprocal',receipt=hash_request(receipt) if receipt else None,project_binding=owner.project_binding(p))
    s.owner_witness=witness
    packet=m['pairing']
    if observe:observe(folder,p,plan,m,FIELDS,EXPECTED)
    rejected(manager.approve,folder,s,p,'0'*64,m['confirmation'])
    routes.append(manager.approve(folder,s,p))
    assert not (folder/'envelope.json').exists()
  log=[];crash_after=['request','ready','compare','status'];lost=['status']
  def fetch(path,payload,mime):
   """Cloudflare Access and the network. Everything behind them is the real origin code."""
   e=EnvironBuilder(path='/owner/v1/contributor'+path,method='POST',content_type=mime,data=payload)
   req=Request(e.get_environ())
   if not path:
    r=relay.relay(req,me,end,manager.current(folder))
    return link.answer(r.status_code,r.get_data())
   if path=='/device':
    r=known.respond(req,board,me)
    return link.answer(r.status_code,r.get_data())
   m=json.loads(payload);op=m['action']
   if closed:return 403,b'{"state":"refused"}'
   r=enroll.exchange(req,me,end,manager.current(folder),folder,lambda device,key=None:known.registered(me,device,key))
   log.append((op,m['device_request'],r.status_code))
   assert r.status_code==200,(op,r.status_code)
   operator(op,m)
   if op in crash_after:crash_after.remove(op);raise Crash(op)
   if op in lost:lost.remove(op);raise link.Disconnected()
   return r.status_code,r.get_data()
  link.fetch=fetch;link.tool=lambda name:'/usual/'+name;link.sign_in=lambda:True
  registration.APP,registration.SYSTEM=app,target
  # The registration client runs here instead of in the installed environment, so that the stand-ins above reach it.
  g['register']=lambda app,python,base,action,*options:registration.main([action,'--root',str(base),*options])
  KEY=lambda:registration.key_of(base)
  g['credential']=lambda *_:dict(device=registration.device_id(KEY()),key=KEY(),usage='included-only')
  connect.time=SimpleNamespace(time_ns=time.time_ns,sleep=lambda n:None)
  answers=[];asked=[]
  def answer(prompt=''):
   asked.append(prompt)
   for start,value in answers:
    if prompt.startswith(start):return value
   raise AssertionError('Unexpected question: '+prompt)
  for stream in (sys.stdin,sys.stdout):stack.enter_context(patch.object(stream,'isatty',return_value=True))
  stack.enter_context(patch('builtins.input',answer))
  def start(action=None):return setup['guide'](app,sys.executable,base,action)

  answers[:]=[('1, 2, or Enter','')]
  start();assert known.shown(me)==[] and not (base/'registration').exists()
  answers[:]=[('1, 2, or Enter','1')]
  assert start()==0 and len(known.shown(me))==1 and not log
  (registered,)=devices.inventory(state,{'demo'})
  assert registered['platform']==target and registered['usage']=='included-only'
  print('Registered once, by one answer, without the owner.')
  closed=[True];answers[:]=[]
  assert start('work')==0 and not (base/'device').exists() and not (base/'setup-request.json').exists()
  closed.clear()
  settings=root/'guest.json';settings.write_text('{}')
  answers[:]=[('Path of that environment',str(settings)),('If this is what you agreed','')]
  crashes=0
  while crash_after:
   before=len(crash_after)
   try:start('work')
   except Crash:crashes+=1
   assert len(crash_after)==before-1
  start('work')
  assert crashes==4 and len({nonce for _,nonce,_ in log})==1 and sum(p.startswith('1, 2, or Enter') for p in asked)==2
  with s._transaction() as db:assert db.execute('select count(*) from enrollment_requests').fetchone()[0]==4
  assert not (base/'setup-request.json').exists() and (base/'comparison.json').exists()
  assert any(p.startswith('If this is what you agreed') for p in asked)
  print('The offer survived a restart after every step, with one request and one local pairing.')
  answers[:]=[('Choose work','reset')]
  try:start();raise AssertionError('active offer was reset')
  except SystemExit as exc:assert 'still active' in str(exc)
  if project:work(s,dispatcher,grant,routes[0],end,start,answers,action,base)
  else:assert start(action)==0
  assert project or (base/'device/state/STOP').read_bytes()==action.encode()
  assert [d['state'] for d in devices.inventory(state,{'demo'})]==[dict(pause='paused',withdraw='withdrawn')[action]]
  assert start('status')==(0 if action=='pause' else 1)
  answers[:]=[('Type RESET','RESET')]
  start('reset')
  (kept,)=[p for p in (base/'previous').iterdir() if (p/'device').exists()]
  assert (kept/'device/state/config.json').exists() and (kept/'comparison.json').exists() and not (base/'device').exists()
  assert (base/'registration').exists()==(action=='pause')
  print('Local relay, private handoff, offer review, stop and reset passed. Fake provider and identity.')

def work(s,dispatcher,grant,route,end,start,answers,action,base):
 from swarmarium import creator_access,owner_agent as owner,peer,standing
 from swarmarium.client import SwarmariumClient
 from swarmarium.models import hash_request
 deadline=time.monotonic()+60
 def until(ready):
  while not ready():
   assert time.monotonic()<deadline;time.sleep(.1)
 answers[:]=[('Choose work','work'),('If this is what you agreed','ALLOW PROJECT')]
 done,errors=[],[]
 def owner_side():
  try:
   def idle():
    try:return peer.waiting(s,peer_id=route['peer_id'])['state']=='observed'
    except Exception:return False
   until(idle)
   url=json.loads((base/'device/state/config.json').read_bytes())['url'];assert url
   client=SwarmariumClient('http://127.0.0.1:'+str(json.loads((base.parent/'participant-window/plan.json').read_bytes())['port']),grant['token'])
   standing.install(s,dispatcher,project_id='demo-project',expected_revision=0,creator_grant_id=grant['grant_id'],ordinary_intake=True,
    workspace=route['pool'],task=owner.TASK,max_input_bytes=150000,max_requests=2,expires_at_ms=end)
   for title in ('Draft the notes','Check the list'):
    fields=dict(title=title,description=title+' for the demo.',payload={'item':title})
    r=client.scoped_call('create_work_order',dict(fields,idempotency_key=title.replace(' ','-')))
    creator_access.enable(s,work_order_id=r['work_order_id'],grant_id=grant['grant_id'],expected_version=r['version'],input_sha256=hash_request(fields))
   def count():
    # Asked at the authority. An open reader of the worker's journal would block its replacement on Windows.
    with s._transaction() as db:return db.execute("select count(*) from work_orders where status='SUBMITTED'").fetchone()[0]
   until(lambda:count()>=1);done.append(1)
   until(lambda:count()>=2);done.append(2)
  except BaseException as exc:errors.append(exc)
  finally:
   if errors:(base/'device/state/STOP').write_text('withdraw')
 t=threading.Thread(target=owner_side,daemon=True);t.start()
 result=start();t.join(5)
 if errors:raise errors[0]
 assert done==[1,2] and result==0
 journal=json.loads((base/'device/state/journal.json').read_bytes())
 methods=(base/'device/methods').read_text('utf8').splitlines()
 assert journal['stage']=='closed' and methods.count('turn/start')==2
 print('Two different project jobs ran under one consent, each started once.')
 assert start(action)==0

if __name__=='__main__':
 if len(sys.argv) not in (4,5) or sys.argv[2] not in ('macos','windows') or sys.argv[3] not in ('pause','withdraw') or sys.argv[4:] not in ([],['project']):
  sys.exit(__doc__)
 run(*sys.argv[1:5])

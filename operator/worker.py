"""The one worker of an operator run: the shipped participant command on this computer.

Machine is the only part that starts it. Everything else takes a Machine as an
argument, so the whole path can be exercised offline with a stand-in.
"""
from contextlib import contextmanager
from pathlib import Path
from queue import Empty,Queue
from threading import Thread
import json,re,subprocess,sys
from authority import canonical_json,hash_request,load,ms,save
from swarmarium import billing,contribution,owner_agent as owner,provision,text_policy
CONFIG={'name','kit','state','binary_sha256','version','platform','account_email'}
def status(event,**data):print(ms(),event,canonical_json(data),flush=True)
def first_line(process,seconds):
 """One line within the time, or an error. Works for pipes on every platform."""
 lines=Queue()
 Thread(target=lambda:lines.put(process.stdout.readline()),daemon=True).start()
 try:line=lines.get(timeout=seconds)
 except Empty:raise TimeoutError('The worker did not answer') from None
 assert line,'The worker ended without an answer'
 return json.loads(line)
class Machine:
 """A verified participant kit here, with what its owner expects and that owner's billing choice.

 kit is an extracted participant kit. state is a private folder outside it."""
 def __init__(self,config,choice):
  assert isinstance(config,dict) and set(config)==CONFIG,'The worker file needs exactly: '+', '.join(sorted(CONFIG))
  self.name=config['name'];self.account=config['account_email']
  self.kit,self.state=Path(config['kit']),Path(config['state'])
  assert self.kit.is_absolute() and self.state.is_absolute() and (self.kit/'provision.py').is_file()
  self.choice=choice;self.billing=billing.choice(choice)
  self.expected={k:config[k] for k in ('binary_sha256','version','platform')}
  self.code=self.digest()
  self.root=None
 def digest(self):
  return hash_request([[p.relative_to(self.kit).as_posix(),hash_request(p.read_text('utf8'))]
                       for p in [self.kit/'provision.py',*sorted((self.kit/'swarmarium').glob('*.py'))]])
 def verify(self):assert self.digest()==self.code,'The participant kit changed during this run'
 def place(self,installation):
  assert re.fullmatch('[a-zA-Z0-9_-]+',installation)
  self.root=self.state/('device-'+installation)
 def command(self,verb,*args):
  root=[] if verb=='check' else ['--root',str(self.root)]
  choice=['--billing',self.choice] if verb in ('check','pair','wait','resume') else []
  return [sys.executable,'-IB',str(self.kit/'provision.py'),verb,*root,*args,*choice]
 def run(self,verb,*args,data=None):
  done=subprocess.run(self.command(verb,*args),input=data or b'',stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,timeout=60)
  return json.loads(done.stdout.splitlines()[-1])  # A hold is JSON with its reason.
 def compare(self,proof):
  """A second authenticated read of the same program and account, without any turn."""
  done=subprocess.run([sys.executable,'-IB','-c',COMPARE],cwd=self.kit,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,timeout=60,check=True,
                      input=json.dumps([str(self.kit),proof['challenge'],self.billing,self.account]).encode())
  return json.loads(done.stdout)
 def wait(self,consent):
  return subprocess.Popen(self.command('wait','--consent',consent),stdin=subprocess.DEVNULL,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL)
COMPARE='''import sys,json
kit,challenge,choice,email=json.load(sys.stdin)
sys.path.insert(0,kit)
from swarmarium.text_codex import opened
with opened(challenge,choice) as h:
 a=h.rpc("account/read",refreshToken=False)
 h.controls()
 print(json.dumps(dict(proof=h.proof,account=(a["account"].get("email") or "").lower()==email.lower(),allowance=h.pipe.allowance.route(),empty=not h.sent)))
'''
def inspect_host(machine,spec):
 """Zero turns. Included usage or credits the account owner allowed are equally good."""
 machine.verify()
 ready=machine.run('check')
 assert ready['state']=='ready' and ready['turns']==0,ready.get('reason')
 p=ready['proof']
 assert all(p[k]==v for k,v in machine.expected.items()) and p['billing']==machine.billing
 assert p['model']==spec['model'] and p['effort']==spec['effort'] and p['tools']==[] and p['turns']==0
 compare=machine.compare(p)
 allowance=compare.pop('allowance')  # A reset between the two reads may change this one.
 assert allowance in ('included','credits') and compare==dict(proof=p,account=True,empty=True)
 status('preflight',turns=0,kit=machine.code,binary=p['binary_sha256'],billing=p['billing'],allowance=allowance)
 return p
def commission(a,machine,proof):
 spec=a.spec;digest=spec['input_sha256']
 ctx=dict(proof=proof,kit=machine.code,machine=machine.name,input_sha256=digest,confirmed_at=ms())
 envelope=provision.commission(invitation=a.invite,proof=proof,verified_sha256=hash_request(ctx),fields=spec['fields'],creator_member='member-creator',creator_grant_id=a.g['grant_id'],request_owner=spec['request_owner'],worker_owner=spec['worker_owner'],until_ms=a.execution_until-1000)
 p=envelope['profile']
 assert p['mode']==provision.MODE and p['installation_id']==a.install and p['project_id']==spec['project'] and p['text']['input_sha256']==digest and p['text']['creator_sha256']==hash_request(a.g['grant_id'])
 assert p['required']==[] and p['max_requests']==1
 save(a.root/'provider-check.json',ctx)
 return envelope
def matches(p,pins,receipt):
 """The device's own durable record of this exact return, read out of band."""
 return (pins['stage'] in ('return','closing','closed') and pins['state']=='recorded'
  and pins['profile_sha256']==owner.profile(p) and pins['input_sha256']==p['text']['input_sha256']
  and pins['receipt_sha256']==hash_request(receipt) and pins['output_sha256']==receipt['output_sha256']
  and pins['usage']==receipt['text_meter']['stream']['usage'])
def witness_for(a,machine,p):
 def witness(profile,receipt):
  assert profile==p and ms()<p['proof_until_ms'] and hash_request(load(a.root/'provider-check.json'))==p['proof_sha256']
  assert not (a.root/'STOP').exists()
  if receipt is not None:
   c=receipt['context']
   assert receipt['actions']==[] and c['order']==a.order and c['version']==1 and c['input_sha256']==a.spec['input_sha256']
   assert c['installation_id']==a.install and c['project_id']==a.spec['project']
   text_policy.verify(p,receipt,a.spec['expected_text'])
   assert matches(p,machine.run('receipt'),receipt)
   if not (a.root/'meter.json').exists():save(a.root/'meter.json',receipt)
  return dict(profile=owner.profile(p),mode=p['mode'],scope='project',boundary='reciprocal',project_binding=owner.project_binding(p),receipt=hash_request(receipt) if receipt is not None else None)
 return witness
@contextmanager
def participant(a,machine,proof):
 env=commission(a,machine,proof)
 p=env['profile']
 machine.place(a.install)
 a.s.owner_witness=witness_for(a,machine,p)
 pair=machine.run('pair','--url',a.url,data=canonical_json(env).encode())
 assert pair['state']=='pending',pair.get('reason')
 packet=pair['pairing']
 assert hash_request(packet)==pair['confirmation']
 assert packet['device_id']=='device-builder' and packet['peer_binding']['profile_sha256']==owner.profile(p)
 assert any(r['device_id']==packet['device_id'] and r['fingerprint']==packet['fingerprint'] for r in a.s.pending_devices())
 contribution.approve(a.s,packet,fingerprint=packet['fingerprint'],confirmation=pair['confirmation'],profile=p)
 a.configure(packet,p)
 view=machine.run('inspect')
 offer=view['offer']
 assert view['state']=='approved' and view['consent']==hash_request(offer) and offer['profile']==p and offer['worker']=='builder' and offer['device']=='device-builder' and offer['permission']=='one_exact_text_input' and offer['slots']==1
 assert offer['policy_revision']==1 and offer['until_ms']==p['proof_until_ms'] and offer['workspace']==a.route['pool']
 status('approved',configuration=owner.profile(p),orders=a.accounting())
 machine.verify()
 with machine.wait(view['consent']) as w:
  try:
   idle=first_line(w,60)
   assert idle['state']=='idle',idle.get('reason')
   assert idle['limit']==1 and idle['model']==a.spec['model']
   status('waiting',**a.idle())
   yield w,view,packet
  finally:
   if w.poll() is None:
    try:
     status('pause',state=machine.run('pause')['state'])
     w.wait(timeout=10)
    except Exception:
     if w.poll() is None:w.terminate()

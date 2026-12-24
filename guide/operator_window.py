"""One attended setup window for one project. No dispatch, creator, policy or account admin API.
With `fields` it offers one exact synthetic text test. Without, `respond_project` offers ordinary project work."""
import hashlib,json,os,secrets,time
from pathlib import Path
from swarmarium import contribution, owner_agent, provision, supervised
from swarmarium.models import hash_request,canonical_json
def check(condition):
 if not condition:raise ValueError('Reconcile this setup before proceeding')
def write(path,data,*,replace=False):
 tmp=path.with_suffix('.pending')
 with os.fdopen(os.open(tmp,os.O_CREAT|os.O_EXCL|os.O_WRONLY,0o600),'wb') as f:
  f.write(canonical_json(data).encode())
  f.flush()
  os.fsync(f.fileno())
 if replace:os.replace(tmp,path)
 else:os.link(tmp,path);tmp.unlink()
def read(path):return json.loads(path.read_bytes())
def begin(root,review,invitation,platform,kit,port,expires,fields=None):
 check(invitation['project_id'] and platform in ('macos','windows') and review)
 check(time.time_ns()//1000000 < expires and 1024<=port<=65535 and len(kit)==64)
 root.mkdir(mode=0o700)
 plan=dict(review=review,installation=invitation['installation_id'],expires=expires,platform=platform,model=provision.native.MODEL,effort=provision.native.EFFORT,kit=kit,generation=secrets.token_hex(32),input_sha256=hash_request(fields) if fields is not None else None,invite=hashlib.sha256(invitation['invitation'].encode()).hexdigest(),project=invitation['project_id'],peer='',port=port,body_bytes=1048576)
 write(root/'plan.json',plan)
 return plan
def current(root):
 check(not (root/'stop').exists())
 p=read(root/'plan.json')
 check(p['expires']>time.time_ns()//1000000)
 return p
def request(root,comparison=None,proof=None,invitation=None):
 """The participant's saved request, matched to this window. The billing choice in it is theirs.

 The origin has checked a registered device's own key, so its request needs no digest and no call. Any other request does."""
 plan=current(root)
 req=read(root/'request.json')
 if 'registration' in req:comparison,proof=comparison or hash_request(req),proof or req['proof']
 check(comparison==hash_request(req) and req['generation']==plan['generation'] and req['proof']==proof and req['kit']==plan['kit'])
 check(all(proof[k]==plan[k] for k in ('platform','model','effort')))
 check(invitation['installation_id']==plan['installation'] and hashlib.sha256(invitation['invitation'].encode()).hexdigest()==plan['invite'])
 check(not (root/'sent').exists())
 return plan
def respond(root,comparison=None,proof=None,invitation=None,fields=None,creator_grant_id=None,worker_owner=None,*,creator_member='member-creator',request_owner='workspace-owner',max_seconds=300,max_output_bytes=128):
 plan=request(root,comparison,proof,invitation)
 req=read(root/'request.json')
 check(plan['input_sha256']==hash_request(fields))
 envelope=provision.commission(invitation=invitation,proof=req['proof'],verified_sha256=hash_request(req),fields=fields,creator_member=creator_member,creator_grant_id=creator_grant_id,request_owner=request_owner,worker_owner=worker_owner,until_ms=plan['expires'],max_seconds=max_seconds,max_output_bytes=max_output_bytes)
 # The participant checks this text against the agreed digest and reads it before consenting.
 write(root/'envelope.json',dict(envelope,task=fields))
 return envelope['profile']
def respond_project(root,comparison=None,proof=None,invitation=None,profile=None):
 """Ordinary project work, under a profile the project owner prepared."""
 plan=request(root,comparison,proof,invitation)
 owner_agent.profile(profile)
 check(plan['input_sha256'] is None and 'text' not in profile and owner_agent.scope(profile)=='project')
 check(profile['project_id']==plan['project'] and profile['installation_id']==plan['installation'] and profile['builder_member']==invitation['member_id'])
 write(root/'envelope.json',dict(invitation=invitation,profile=profile))
 return profile
def approve(root,store,profile,fingerprint=None,confirmation=None):
 plan=current(root)
 check((root/'sent').is_file() and not plan['peer'] and not (root/'approved.json').exists())
 info=read(root/'pending.json')
 packet=info['pairing']
 b=packet['peer_binding']
 if 'registration' in read(root/'request.json'):fingerprint,confirmation=fingerprint or packet['fingerprint'],confirmation or info['confirmation']
 check(info['confirmation']==confirmation==hash_request(packet) and packet['fingerprint']==fingerprint)
 check(profile==read(root/'envelope.json')['profile'] and owner_agent.profile(profile)==b['profile_sha256'])
 check(profile['installation_id']==plan['installation'] and profile['project_id']==plan['project'] and profile.get('text',{}).get('input_sha256')==plan['input_sha256'])
 check(any(row['device_id']==packet['device_id'] and row['fingerprint']==fingerprint for row in store.pending_devices()))
 contribution.approve(store,packet,confirmation=confirmation,fingerprint=fingerprint,profile=profile)
 route=supervised.configure(store,creator='creator',builder='builder',dispatcher='dispatcher',reviewer='reviewer',agent_profile=profile,reset_at_ms=plan['expires']+10000,**b)
 current(root)
 plan.update(invite='',peer=b['peer_token_sha256'])
 write(root/'plan.json',plan,replace=True)
 write(root/'approved.json',dict(confirmation=confirmation,generation=plan['generation']))
 (root/'envelope.json').unlink()
 return route

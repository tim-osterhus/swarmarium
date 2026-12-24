"""One work window on a pre-authorized project. No account admin or approval through this API.
Every step may be repeated: the same device gets the same answer, a different request is refused.
A request from a registered device is matched by that device's own key, so nobody compares numbers.
"""
import hashlib,json,os,tempfile,time,re
from werkzeug.wrappers import Response
PATH='/owner/v1/contributor/setup'
# The account owner chooses between these on their own computer. The request shows the choice to the operator.
USAGE={'included-only':'included-only','ordinary-usage-with-existing-credit-consent':'existing-credits'}
PROOF={'harness','version','binary_sha256','challenge','account_sha256','settings_sha256','platform','model','effort','billing','tools','turns'}
def reply(data,status=200):
 return Response(json.dumps(data,separators=(',',':')),status,mimetype='application/json',headers={'Cache-Control':'no-store','X-Content-Type-Options':'nosniff'})
def digest(value):
 return hashlib.sha256(json.dumps(value,sort_keys=True,separators=(',',':'),ensure_ascii=False,allow_nan=False).encode()).hexdigest()
def record(path,data):
 """Whole file or no file. True when this exact data is on record, now or from before."""
 fd,name=tempfile.mkstemp(dir=path.parent,prefix='.'+path.name)
 try:
  with os.fdopen(fd,'w') as f:
   json.dump(data,f);f.flush();os.fsync(f.fileno())
  try:os.link(name,path)
  except FileExistsError:return json.loads(path.read_bytes())==data
  return True
 finally:os.unlink(name)
def valid(s):return isinstance(s,str) and re.fullmatch('[0-9a-f]{64}',s)
def proof_ok(p):
 """A Codex check that used no turn and no tool."""
 return (isinstance(p,dict) and set(p)==PROOF and type(p['turns']) is int and p['turns']==0 and p['tools']==[]
         and p['harness']=='isolated-text-v1' and isinstance(p['billing'],str) and p['billing'] in USAGE
         and all(isinstance(p[k],str) and p[k].strip() for k in ('version','platform','model','effort'))
         and all(valid(p[k]) for k in ('binary_sha256','challenge','account_sha256','settings_sha256')))
def envelope_ok(env,request,plan):
 p=env['profile']
 if (p['project_id']!=plan['project'] or p['installation_id']!=plan['installation']
     or hashlib.sha256(env['invitation']['invitation'].encode()).hexdigest()!=plan['invite']):return False
 if 'text' in p:
  return (p['text']['preflight']==request['proof'] and p['text']['input_sha256']==plan['input_sha256']
          and p['max_requests']==1 and not p['required'])
 # Ordinary project work names no single input. It stays between two owners.
 return plan.get('input_sha256') is None and p['request_owner']!=p['worker_owner']
def exchange(req,review,deadline,plan,folder,registered=None):
 # `registered(device,key)` is the origin's own check of an available registration, or None where computers do not register.
 # The key is never recorded. Later steps ask again by device, so a pause or withdrawal also ends a request in progress.
 # Called while holding the existing origin transaction lock, after normal Access and assignment checks.
 deny=reply({},403)
 try:
  if (not review or review.locator!=plan['review'] or req.method!='POST' or req.path!=PATH or req.query_string
      or req.headers.get('Origin') or req.mimetype!='application/json' or not 0<(req.content_length or 0)<=16384
      or time.time_ns()//1000000>=min(review.expires,deadline,plan['expires'])
      or not valid(plan["generation"]) or (folder/'stop').exists()):return deny
  m=req.get_json(silent=True)
  if not isinstance(m,dict) or not valid(m.get("device_request")):return deny
  token_hash=hashlib.sha256(m['device_request'].encode('ascii')).hexdigest()
  def read(name):return json.loads((folder/name).read_bytes())
  op=m.get('action')
  if op=='request':
   named={'device','key'} if registered else set()
   if set(m)!={'device_request','action','proof','kit'}|named or m['kit']!=plan['kit'] or not valid(m['kit']):return deny
   p=m['proof']
   if not proof_ok(p) or any(p[k]!=plan[k] for k in ('platform','model','effort')):return deny
   reqdoc=dict(device_hash=token_hash,proof=p,kit=m['kit'],generation=plan['generation'])
   if named:
    known=registered(m['device'],m['key'])
    if not known or known['usage']!=USAGE[p['billing']] or known['platform']!=p['platform']:return deny
    reqdoc['registration']=dict(device=known['device'],confirmation=known['confirmation'])
   if not record(folder/'request.json',reqdoc):return deny
   return reply({'state':'requested','comparison':digest(reqdoc)})
  request=read('request.json')
  if request['generation']!=plan['generation'] or request['device_hash']!=token_hash:return deny
  if registered and not registered(request['registration']['device']):return deny
  if op=='ready' and set(m)=={'device_request','action'}:
   if not (folder/'envelope.json').exists():
    # Approval removes the envelope. Before that, the operator has not answered yet.
    return deny if (folder/'approved.json').exists() else reply({'state':'pending'})
   env=read('envelope.json')
   if not envelope_ok(env,request,plan):return deny
   if not (folder/'sent').exists():record(folder/'sent',{'at':time.time_ns()//1000000})
   return reply({'state':'pair','envelope':env})
  if op=='compare' and set(m)=={'device_request','action','packet'} and (folder/'sent').is_file():
   packet=m['packet']
   if set(packet)!={'state','pairing','confirmation'} or packet['state']!='pending' or digest(packet['pairing'])!=packet['confirmation']:return deny
   if not record(folder/'pending.json',packet):return deny
   return reply({'state':'compare'})
  if op=='status' and set(m)=={'device_request','action'} and (folder/'pending.json').is_file():
   if not (folder/'approved.json').exists():return reply({'state':'pending'})
   a=read('approved.json')
   if a['confirmation']!=read('pending.json')['confirmation'] or a['generation']!=plan['generation']:return deny
   return reply({'state':'approved','confirmation':a['confirmation']})
 except (AttributeError,TypeError,ValueError,KeyError,FileNotFoundError):pass
 except OSError:return reply({"state":"disconnected"},503)
 return deny

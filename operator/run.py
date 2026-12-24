"""One supervised text order on this computer, from a check without a turn to an independent review.

 run.py check ORDER WORKER                      no order, no turn
 run.py run ORDER WORKER ROOT                   one order, up to the independent review request
 run.py approve ORDER ROOT --as NAME --sha256 D  the approver's decision, while run waits for it
 run.py stop ROOT                               the owner's stop
 run.py recover ORDER WORKER ROOT               after an interruption, rebuild that request from durable records
 run.py verdict ORDER ROOT --as NAME --sha256 D APPROVE|REQUEST_CHANGES NOTES
                                                the independent reviewer's decision, any time later

ORDER and WORKER are the owner's own JSON files, see docs/operator.md. ROOT is a new private folder.
Only `run` can start work, once. The others never send anything to a model.
"""
from pathlib import Path
import argparse,sys,time
here=Path(__file__).resolve().parent
sys.path[:0]=[str(here),str(here.parent)]  # Use this package even under python -I.
from authority import (RELEASE_MS,SqliteStore,accounting,authority,close_execution,evidence,hash_request,load,ms,review,save,
                       submitted,take,verified)
from worker import Machine,billing,inspect_host,matches,participant,status
from swarmarium.enrollment_cli import make_private_directory,require_private
def report(store,root,spec,controller=None):
 """The request for independent review. Built from the accepted submission, never from memory."""
 access=load(root/'review-access.json');e=evidence(store,access,spec);meter=load(root/'meter.json')
 assert meter['output_sha256']==e['sha256'] and meter['context']['order']==access['order']
 value=dict(order=access['order'],version=3,revision=1,evidence=e,receipt=hash_request(meter),billing=meter['text_meter'].get('allowance'),accounting=accounting(store),controller=controller,at_ms=ms())
 if not (root/'for-review.json').exists():save(root/'for-review.json',value)
 status('review_required',reviewer=spec['reviewer'],sha256=e['sha256'],billing=value['billing'])
 return load(root/'for-review.json')
def finish(a,machine,w,stop):
 """Wait for the one return. A lost connection to the worker is not a lost answer."""
 while w.poll() is None and ms()<stop+10000:
  if (a.root/'STOP').exists():raise RuntimeError('Stopped by the owner')
  time.sleep(.4)
 last={}
 if w.poll() is not None:
  lines=w.stdout.read().splitlines()
  if lines:last=load_line(lines[-1])
 status('return',rc=w.returncode,state=last.get('state'),reason=last.get('reason'),accounting=a.accounting(),visible=a.status()['status'])
 if not submitted(a.s,a.order) and w.poll() is not None and ms()<stop:
  try:kept=machine.run('receipt').get('stage')=='return'
  except Exception:kept=False
  if kept:last=machine.run('resume')  # This stage can only return the saved answer.
 if not submitted(a.s,a.order):
  save(a.root/'held.json',dict(order=a.order,reason=last.get('reason'),diagnostic=last.get('diagnostic'),at_ms=ms()))
  raise RuntimeError('Worker held. Reconcile before any further work.')
 return last
def load_line(line):
 import json
 return json.loads(line)
def pilot(a,machine,proof,w,view,packet):
 root=a.root;spec=a.spec
 assert not (root/'STOP').exists()
 started=ms()
 ready=a.idle()
 assert ready['observed_at_ms']<=started
 initial=a.intake()
 assert initial['status']=='OPEN' and initial['version']==1 and initial['revision']==0
 summary=dict(project=spec['project'],fields=spec['fields'],**a.selection,created_ms=started,installation_id=a.install,creator_grant_id=a.g['grant_id'],creator_readback=initial,device=packet['device_id'],controller=machine.name,code=machine.code,billing=proof['billing'],proof=proof,consent=view['consent'],offer=view['offer'],prior_usage=a.accounting(),approver=spec['approver'],reviewer=spec['reviewer'],idle=ready)
 save(root/'order.json',summary)
 digest=hash_request(summary)
 status('approval_required',order=a.order,approver=spec['approver'],sha256=digest)
 choice=take(root/'approval.json',a.execution_until-60000)
 assert choice['decision']=='APPROVE' and choice['work_order_id']==a.order and choice['version']==1
 assert choice['input_sha256']==spec['input_sha256'] and choice['request_sha256']==digest and choice['approver']==spec['approver']
 bound=choice['approved_at_ms']
 assert type(bound) is int and started<=bound<=ms()
 stop=min(bound+RELEASE_MS,a.p['proof_until_ms'],a.execution_until-5000)
 assert stop>ms()+25000 and w.poll() is None
 machine.verify()
 assert not (root/'STOP').exists()
 save(root/'release-intent.json',dict(decision=hash_request(choice),stop=stop,ts=ms()))
 policy=a.release(stop)
 save(root/'released.json',dict(policy=policy['revision'],until=stop,ts=ms()))
 status('released',revision=policy['revision'])
 last=finish(a,machine,w,stop)
 close_execution(a.s,root,a.route['peer_id'])
 return report(a.s,root,spec,last)
def start(root,machine,spec):
 """This order runs once. A second run needs a new folder and a new decision."""
 proof=inspect_host(machine,spec)
 make_private_directory(root)
 with authority(root,spec) as a:
  with participant(a,machine,proof) as (w,view,packet):
   value=pilot(a,machine,proof,w,view,packet)
 status('execution_closed',**load(root/'execution-closed.json'))
 return value
def recover(root,machine,spec):
 """After a crash or lost connection. Reads what exists and never repeats or resubmits work."""
 if (root/'recovered.json').is_file():
  return load(root/'recovered.json')
 if (root/'review-access.json').is_file():
  access=load(root/'review-access.json')
  with SqliteStore(root/'private.db') as store:
   close_execution(store,root,access['peer_id'])
   if submitted(store,access['order']):return report(store,root,spec)
  order=access['order']
 else:
  # Cleanup deliberately removes the credentials. Keep the original uncertain.
  # No database open, grant restoration or new attempt after that point.
  assert load(root/'cleanup.json')==dict(devices=0,unrevoked=0,worker_sessions=0)
  assert not (root/'for-review.json').exists()
  order=load(root/'order.json')['work_order_id']
  if (root/'held.json').is_file():assert load(root/'held.json')['order']==order
 summary=load(root/'order.json')
 assert summary['work_order_id']==order and summary['input_sha256']==spec['input_sha256']
 machine.place(summary['installation_id'])
 p=summary['offer']['profile'];pins=machine.run('receipt')
 meter=load(root/'meter.json') if (root/'meter.json').exists() else None
 value=dict(order=order,state='not_accepted',device=pins,matches=bool(meter and pins.get('state')=='recorded' and matches(p,pins,meter)),at_ms=ms())
 if not (root/'recovered.json').exists():save(root/'recovered.json',value)
 status('reconcile',order=order,device=pins.get('stage'),reason=pins.get('reason'))
 return value
def approve(root,spec,name,sha256):
 """The named approver, on exactly the order they were shown."""
 summary=load(root/'order.json')
 assert name==spec['approver'] and sha256==hash_request(summary) and summary['input_sha256']==spec['input_sha256'],'Not this approver or not this order'
 save(root/'approval.json',dict(decision='APPROVE',approver=name,work_order_id=summary['work_order_id'],version=1,input_sha256=spec['input_sha256'],request_sha256=sha256,approved_at_ms=ms()))
def verdict(root,spec,name,sha256,decision,notes):
 """The named reviewer, on exactly the answer they read. Nothing is recorded on a mismatch."""
 value=load(root/'for-review.json')
 assert name==spec['reviewer'] and sha256==value['evidence']['sha256'],'Not this reviewer or not this answer'
 assert decision in ('APPROVE','REQUEST_CHANGES') and notes.strip()
 save(root/'verdict.json',dict(reviewer=name,work_order_id=value['order'],revision=1,sha256=sha256,decision=decision,notes=notes))
 return review(root,spec)
def main(argv=None):
 parser=argparse.ArgumentParser(description=__doc__,formatter_class=argparse.RawDescriptionHelpFormatter)
 actions=parser.add_subparsers(dest='action',required=True)
 for name in ('check','run','approve','stop','recover','verdict'):
  cmd=actions.add_parser(name)
  if name!='stop':cmd.add_argument('order',type=Path)
  if name in ('check','run','recover'):
   cmd.add_argument('worker',type=Path)
   cmd.add_argument('--billing',choices=billing.CHOICES,default='included-only',help="The account owner's choice. Default included-only.")
  if name!='check':cmd.add_argument('root',type=Path)
  if name in ('approve','verdict'):
   cmd.add_argument('--as',dest='name',required=True)
   cmd.add_argument('--sha256',required=True)
  if name=='verdict':
   cmd.add_argument('decision',choices=('APPROVE','REQUEST_CHANGES'))
   cmd.add_argument('notes')
 args=parser.parse_args(argv)
 spec=verified(load(args.order)) if 'order' in args else None
 machine=Machine(load(args.worker),args.billing) if 'worker' in args else None
 if args.action=='check':
  inspect_host(machine,spec)
  return
 root=args.root.absolute()
 if args.action=='run':
  start(root,machine,spec)
  return
 require_private(root,directory=True)
 if args.action=='approve':approve(root,spec,args.name,args.sha256)
 elif args.action=='stop':(root/'STOP').touch(mode=0o600)
 elif args.action=='recover':recover(root,machine,spec)
 else:
  r=verdict(root,spec,args.name,args.sha256,args.decision,args.notes)
  status('creator_readback',state=r['status'],rev=r['revision'],version=r['version'])
if __name__=='__main__':main()

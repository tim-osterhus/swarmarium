import os
import pytest
from tests.test_provision import lab
from swarmarium import standing,creator_access,supervised,owner_agent as owner,orchestration
from swarmarium.models import hash_request,SwarmariumError

def test_ready_first_selected(lab):
 c=lab
 with c.idle() as (proc,q):
  order=c.issue(c.fields,"chosen")
  wrong=c.issue(dict(c.fields,payload={"tag":"different"}),"wrong")
  target=dict(work_order_id=order['work_order_id'])
  digest=hash_request(c.fields)
  def bind(grant):
   creator_access.enable(c.store,**target,grant_id=grant,expected_version=1,input_sha256=digest)
  grant=c.policy["creator_grant_id"]
  bind(grant)
  args=dict(c.policy,ordinary_intake=False,selection=dict(**target,version=1,input_sha256=digest,expected_result=owner.TASK))
  for delta in (dict(ordinary_intake=True),dict(max_requests=2),dict(selection=dict(args['selection'],revision=1)),dict(selection=dict(args['selection'],input_sha256="a"*64)),dict(selection=dict(args['selection'],version=2)),dict(selection=dict(args['selection'],work_order_id=wrong['work_order_id'])),dict(creator_grant_id=orchestration.issue_orchestrator(c.store,'creator')['grant_id'])):
   with pytest.raises(SwarmariumError):standing.install(c.store,c.dispatcher,**dict(args,**delta))
  assert c.starts()==0
  standing.install(c.store,c.dispatcher,**args)
  result=q.get(timeout=20)
  assert result["state"]=="closed",result
  assert proc.wait(6)==0 and c.starts()==1
  assert c.creator.scoped_call('work_status',target)['status']=='SUBMITTED'
  e=supervised.inspect_evidence(c.store,c.reviewer,project_id='synthetic',include_actions=True,**target)
  assert e['actions']==[] and e['text']=="Checked "+c.fields['payload']['tag']
  c.store.review_work_order(c.reviewer,**target,expected_version=3,submission_revision=1,artifact_sha256=e['sha256'],verdict='APPROVE',notes='Test only',idempotency_key='test')
  r=c.creator.scoped_call("work_status",target)
  assert r["evidence"]["text"]==e["text"] and r['status']=='APPROVED'
  for item in [wrong,c.old]:
   assert c.creator.scoped_call('work_status',dict(work_order_id=item['work_order_id']))['status']=='OPEN'
  with c.store._transaction() as db:
   assert db.execute('select count(*),sum(actual),count(settled_ms) from budget_operations').fetchone()==(1,1,1)

@pytest.mark.skipif(os.name=="nt",reason="Windows ends a process without a signal it can handle")
def test_deliberate_stop(lab):
 c=lab
 with c.idle() as (proc,q):
  proc.terminate()
  assert proc.wait(8)==0 and q.get(timeout=5)['state']=='stopped'
 assert c.once('resume',fail=True)['state']=='held' and c.starts()==0

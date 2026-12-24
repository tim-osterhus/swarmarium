"""Owner-only verification for an attended window, never installed in a participant ZIP.

The observer is independent of the worker and gateway. Unavailable evidence prevents acceptance.
"""
from hashlib import sha256
from swarmarium import owner_agent,text_policy
from swarmarium.models import hash_request
from operator_window import current,check,read

def attached(folder,profile,observe,expected):
 """`expected` is the answer the owner fixed before the test."""
 check(callable(observe))
 plan=current(folder)
 pin=owner_agent.profile(profile)
 req=read(folder/'request.json')
 check(profile['mode']=='configured' and profile['project_id']==plan['project'] and plan['installation']==profile['installation_id'])
 check(profile['proof_sha256']==hash_request(req) and profile['text']['preflight']==req['proof'])
 check(profile['text']['input_sha256']==plan['input_sha256'] and profile['max_requests']==1)
 check(req['proof']['platform'] in ('macos','windows'))
 check(req['generation']==plan['generation'] and profile['proof_until_ms']==plan['expires'])
 def witness(p,receipt):
  live=current(folder)
  check(p==profile and owner_agent.profile(p)==pin and live['generation']==plan['generation'])
  check(read(folder/'request.json')==req and live['review']==plan['review'])
  match=read(folder/'pending.json')
  packet=match['pairing']
  check(match['confirmation']==hash_request(packet) and packet['peer_binding']['profile_sha256']==pin)
  # No gateway data or submitted receipt supplied to the independent observer.
  seen=observe()
  check(seen['member_active'] is True and seen['account_current'] is True and seen['scope_verified'] is True and seen['stopped'] is False)
  check(seen['kit']==plan['kit'] and seen['host_check']==req['proof'] and seen['confirmation']==match['confirmation'])
  check(seen['fingerprint']==packet['fingerprint'] and seen['project']==plan['project'])
  check(seen['device_id']==packet['device_id'] and seen['actor']==profile['builder_member'])
  if receipt is not None:
   c=receipt['context']
   check(seen['consent_current'] is True and c==seen['attempt'] and c['version']==1 and c['project_id']==plan['project'])
   check(c['installation_id']==plan['installation'] and c['input_sha256']==plan['input_sha256'] and c['profile']==pin)
   checked=seen['journal_readback']
   check(checked['stage'] in ('return','closing','closed') and checked['state']=='recorded')
   check(checked['profile_sha256']==pin and checked['input_sha256']==plan['input_sha256'] and checked['receipt_sha256']==hash_request(receipt))
   check(checked['usage']==receipt['text_meter']['stream']['usage'])
   check(checked['output_sha256']==receipt['output_sha256']==sha256(expected.encode()).hexdigest())
   text_policy.verify(profile,receipt,expected)
  return dict(profile=pin,scope='project',mode='configured',boundary='reciprocal',
              receipt=hash_request(receipt) if receipt is not None else None,
              project_binding=owner_agent.project_binding(p))
 return witness

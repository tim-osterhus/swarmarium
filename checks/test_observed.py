"""managed.py plus the operator's independent observer: python checks/test_observed.py DIST macos|windows pause|withdraw"""
import copy,sys
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parent))
import managed

def observer(folder,profile,plan,match,fields,expected):
 import witness
 packet=match['pairing']
 proof=witness.read(folder/'request.json')['proof']
 configured=dict(profile,mode='configured')
 # The pairing carries the simulation profile. Rebind a copy to the configured mode the witness requires.
 pin=witness.owner_agent.profile(configured)
 bound=copy.deepcopy(match);bound['pairing']['peer_binding']['profile_sha256']=pin
 bound['confirmation']=witness.hash_request(bound['pairing'])
 good=dict(member_active=True,account_current=True,scope_verified=True,stopped=False,kit=plan['kit'],host_check=proof,
           confirmation=bound['confirmation'],fingerprint=packet['fingerprint'],project=plan['project'],
           device_id=packet['device_id'],actor=profile['builder_member'])
 seen=dict(good)
 real=witness.read
 witness.read=lambda path:bound if path.name=='pending.json' else real(path)
 try:
  verify=witness.attached(folder,configured,lambda:seen,expected)
  assert verify(configured,None)['profile']==pin
  for key,value in dict(member_active=False,account_current=False,scope_verified=False,stopped=True,kit='0'*64,
                        fingerprint='0'*64,project='another-project',device_id='other',actor='other').items():
   seen.clear();seen.update(good,**{key:value})
   try:verify(configured,None)
   except ValueError:continue
   raise AssertionError('observer accepted a wrong '+key)
 finally:witness.read=real
 print('Independent observer accepted the match and refused 9 differences.')

if __name__=='__main__':managed.run(*sys.argv[1:4],observe=observer)

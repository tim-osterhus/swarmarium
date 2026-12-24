"""The whole owner flow through the listener loop: allowance, one review each, a refused digest and a requested revision."""
import os,sys
sys.path.insert(0,os.path.dirname(os.path.abspath(__file__)))
import importlib.util
spec=importlib.util.spec_from_file_location('pickup_lab',os.path.join(os.path.dirname(os.path.abspath(__file__)),'test.py'))
lab=importlib.util.module_from_spec(spec);spec.loader.exec_module(lab)
l,owner=lab.l,lab.owner
def run():
    with lab.lab() as x:
        manual=x.add('Unaddressed')
        x.save(daily_limit=1)
        ids=[x.add(),x.add()]
        x.tick();x.tick()
        assert x.sent('core')==1 and l.NOTES[ids[0]]['phase']=='awaiting review' and l.NOTES[ids[1]]['reason']=='The daily allowance is used.'
        try:l.decide(l.find(ids[0]),'a'*64,'APPROVE','incorrect')
        except l.Refused:pass
        else:raise AssertionError('incorrect digest accepted')
        x.decide(ids[0]);x.tick()
        assert owner.maintain('alpha',90000000)=='renewed'
        x.save(daily_limit=3)
        x.tick();x.tick()
        x.decide(ids[1],'REQUEST_CHANGES','Add the date')
        x.tick();x.tick()
        assert 'Add the date' in x.threads['core'].sent[-1]
        x.decide(ids[1]);x.tick()
        assert [x.status(i)['status'] for i in (*ids,manual)]==['APPROVED','APPROVED','OPEN']
        assert l.allowance(l.config())==0 and x.sent('core')==3 and len(x.delivered)==3
        assert l.day(1893456000000-1)!=l.day(1893456000000)  # Midnight in the configured timezone
        print('PASS')
if __name__=='__main__':run()

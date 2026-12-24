"""Maintain access and produce an owner-only live inbox. No task or tool is executed here.
Run it regularly, for example every 15 minutes from the account's own scheduler."""
import datetime, json, sys
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parent))
import owner
from owner import q

def sync():
    results={}
    for name in q.names():
        try:
            state=owner.maintain(name)
            queue=owner.inbox(name)
            if state in ('current','renewed','deferred'):
                q.call(name,'me',{})
            results[name]=dict(access=state,**queue)
        except Exception as exc:
            results[name]={'access':'unavailable','reason':type(exc).__name__}
    return results

def refresh():
    rows=sync()
    report=dict(checked=datetime.datetime.now().astimezone().isoformat(timespec='seconds'),projects=rows)
    owner.atomic(q.ROOT/'inbox.json',json.dumps(report,indent=2)+'\n')
    print([(n,v['access']) for n,v in rows.items()])
    if any(r['access']=='unavailable' for r in rows.values()): sys.exit(1)

if __name__=='__main__': refresh()

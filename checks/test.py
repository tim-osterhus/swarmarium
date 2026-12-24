"""Offline lab for the owner listener: real SQLite stores and gateway, scripted Codex threads. Run directly or import it.
Nothing here starts Codex, opens SSH or touches an installed Swarmarium."""
import json,sys,tempfile,threading,time,uuid
from contextlib import contextmanager
from pathlib import Path
OWNED=Path(__file__).resolve().parents[1]/'owned'
NAMES=('queues','owner','service','routes','ws','targets','display','activation_status','listener','creator_mcp','identify','locks')
def load():
    """Import owned/ from this tree without leaving its short module names behind for anyone else."""
    before={n:sys.modules.pop(n) for n in list(sys.modules) if n in NAMES or n.startswith('owner.')}
    path=sys.path[:]
    sys.path[:0]=[str(OWNED/'activation'),str(OWNED)]
    try:
        import listener,display,creator_mcp
        return listener,display,creator_mcp
    finally:
        sys.path[:]=path
        for n in NAMES:sys.modules.pop(n,None)
        sys.modules.update(before)
l,display,creator_mcp=load()
q,owner,own,routes,ws,targets,supervised=l.q,l.owner,l.own,l.routes,l.ws,l.targets,l.supervised
Hold=routes.dt.Hold
class Thread(routes.dt.Interactions):
    """One Codex thread behind the transport interface. turns survive a lost connection, as they do in the app."""
    persistent=False
    def __init__(self,tid):
        self.tid,self.turns,self.sent=tid,[],[]
        self.reachable,self.busy=True,False
        self.fault=None          # 'lost' drops the connection after the send, 'vanish' also leaves no trace of it
        self.gate=threading.Event();self.gate.set()
        self.request=None        # an owner approval to ask for before finishing
        self.effort='high'
        self.respond=lambda text:'Read it: '+text
    def open(self):
        if not self.reachable:raise Hold('native_reply_lost')
        if self.busy:raise routes.dt.Busy('busy_or_locked')
        self.events=[]
        self._track_interactions()
    def watch_notifications(self,hook):self.hook=hook
    def _send(self,frame):self.reply=frame['result']
    def rpc(self,method,**p):
        assert p['threadId']==self.tid
        if not self.reachable:raise Hold('native_reply_lost')
        if method=='thread/queue/list':return dict(data=[])
        if method=='thread/read':
            return dict(thread=dict(id=self.tid,model='gpt-test',modelProvider='openai',reasoningEffort=self.effort,canAcceptDirectInput=True,
                status=dict(type='active' if self.busy else 'idle'),turns=self.turns if p['includeTurns'] else []))
        if method=='turn/interrupt':
            self.turns[-1]['status']='interrupted'
            return {}
        assert method=='turn/start'
        text,request=p['input'][0]['text'],p['clientUserMessageId']
        self.sent.append(text)
        turn=dict(id=str(uuid.uuid4()),status='inProgress',items=[dict(type='userMessage',id='u',clientId=request,content=p['input'])])
        self.reply=None
        self.finish=lambda:turn.update(status='completed',items=turn['items']+[dict(type='agentMessage',id='a',phase='final_answer',text=self.respond(text))])
        if self.fault!='vanish':self.turns.append(turn)
        if self.fault:raise Hold('native_reply_lost')
        if self.request:self._request(dict(id=7,method=self.request,params=dict(threadId=self.tid,turnId=turn['id'],command='make')))
        self.turn=turn
        return dict(turn=dict(id=turn['id'],status='inProgress'))
    def pump_notification(self,deadline):
        if not self.reachable:raise Hold('native_reply_lost')
        self._ask(quiet=True)
        if not self.gate.wait(.02) or self.interactions:
            time.sleep(.02)
            return
        self.finish()
        for item in self.turn['items']:
            for m in ('item/started','item/completed'):self.hook(m,dict(threadId=self.tid,turnId=self.turn['id'],item=item))
        self.hook('turn/completed',dict(threadId=self.tid,turn=dict(id=self.turn['id'],status='completed')))
class Lab:
    """Two enrolled hosts, three registered threads over two projects, one reviewer."""
    def __init__(self,root,projects=('alpha','beta')):
        self.root=Path(root).resolve()
        self.root.chmod(0o700)
        q.use(self.root)
        q.DISPOSABLE=True
        owner.init(owner='owner',creator='creator',creator_device='creator-device',timezone='UTC')
        for state in (l.NOTES,l.PROJECTS,l.RUNNING,l.LANES,l.RETRY):state.clear()
        self.threads={n:Thread(str(uuid.uuid4())) for n in ('core','mac','other')}
        def row(name,project,host,**more):
            return dict(name=name,project=project,host=host,role=name.lower().split()[0],thread=self.threads[more.pop('at')].tid,model='gpt-test',pin='a'*64,**more)
        self.reviewer=dict(eligible=True,ready=True)
        self.delivered=[];self.delivery='11111111-1111-4111-8111-111111111111';self.seen=None
        self.config=dict(usage='existing-credits',enabled=True,daily_limit=20,after_ms=1,separate_authority=['guest'],
            hosts=dict(laptop=dict(os='macos',cli='/opt/codex'),desktop=dict(os='windows',ssh='desktop',cli='C:/codex/bin/*/codex.exe')),
            reviewer=dict(host='laptop',thread=str(uuid.uuid4()),account='reviewer@example.invalid'),
            targets=[row('Core','alpha','desktop',at='core'),row('Mac Build','alpha','laptop',at='mac',aliases=['builder']),row('Other','beta','laptop',at='other')])
        self.policy=threading.Lock()  # Windows cannot replace a file that a lane has open, so policy.json is read or saved, never both.
        self.save()
        def locked(read):
            def alone(*a):
                with self.policy:return read(*a)
            return alone
        @contextmanager
        def connect(c,target):
            thread=next(t for t in self.threads.values() if t.tid==target['thread'])
            thread.open()
            yield thread
        def deliver(c,prompt):
            self.delivered.append(prompt)
            return self.delivery
        self.real=routes.connect,ws.check,ws.deliver,ws.find,l.config,q.paused
        l.config,q.paused=locked(l.config),locked(q.paused)
        routes.connect,ws.check,ws.deliver,ws.find=connect,lambda c:self.reviewer,deliver,lambda *a:self.seen
        for name in projects:owner.create(name)
        self.count=0
    def close(self):
        for t in self.threads.values():
            t.reachable=False;t.gate.set()
        for t in list(l.LANES.values()):t.join(20)
        routes.connect,ws.check,ws.deliver,ws.find,l.config,q.paused=self.real
    def save(self,**changes):
        self.config.update(changes)
        with self.policy:l.put(q.STATE/'policy.json',self.config)
    def add(self,title='Core: Read the README',project='alpha',**fields):
        self.count+=1
        return q.call(project,'create_work_order',dict(title=title,description='Please read it',idempotency_key='k'+str(self.count),**fields))['work_order_id']
    def tick(self):
        """One full pass, with retry delays skipped."""
        l.RETRY.clear()
        return l.tick(wait=True)
    def status(self,oid,project='alpha'):return q.call(project,'work_status',dict(work_order_id=oid))
    def decide(self,oid,verdict='APPROVE',notes='Checked'):
        j=l.last(oid)
        with q.opened(j.project) as (d,s,i):r=l.packet(d,s,j)
        l.decide(j,r['sha256'],verdict,notes)
        return r
    def units(self,oid,project='alpha'):
        """(settled, unsettled) units for one order."""
        with q.opened(project) as (d,s,i),s._transaction() as db:
            if not db.execute("SELECT 1 FROM sqlite_schema WHERE name='budget_operations'").fetchone():return 0,0
            return db.execute('SELECT coalesce(sum(actual),0),coalesce(sum(actual IS NULL),0) FROM budget_operations WHERE work_order_id=?',(oid,)).fetchone()
    def sent(self,name):return len(self.threads[name].sent)
    def restart(self):
        """What a new process knows: only the files and the database."""
        for state in (l.NOTES,l.PROJECTS,l.RUNNING,l.LANES,l.RETRY):state.clear()
@contextmanager
def lab(root=None):
    with tempfile.TemporaryDirectory() as tmp:
        made=Lab(root or tmp)
        try:yield made
        finally:made.close()
def test():
    with lab() as x:
        ids=[x.add(),x.add('core - Second')]
        for n,oid in enumerate(ids):
            x.tick()
            assert x.sent('core')==n+1,(l.NOTES,l.PROJECTS)
            x.tick()
            r=x.decide(oid)
            x.tick()
            s=x.status(oid)
            assert s['status']=='APPROVED' and s['evidence']['text']==r['text'] and x.units(oid)==(1,0)
            assert owner.maintain('alpha',90000000)=='renewed'
        print('PASS')
if __name__=='__main__':test()

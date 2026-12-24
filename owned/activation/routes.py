"""Owner-enrolled hosts and threads. No order content enters the command line."""
import base64, glob, hashlib, json, re, shutil, subprocess, time
from contextlib import contextmanager
from copy import copy
from difflib import get_close_matches
from pathlib import Path, PurePosixPath, PureWindowsPath
import swarmarium
import evidence, queues, targets
# An older installed package may not carry the transport. The packaged copy wins when present.
swarmarium.__path__.append(str(Path(__file__).resolve().parent))
from swarmarium import desktop_transport as dt,agent_review,billing
from swarmarium.enrollment_cli import replace_private_file
# Only used to recognize registrations made when the effort was still part of the pin.
EFFORTS=(None,'none','minimal','low','medium','high','xhigh','max','ultra')
class Setup(ValueError):
    """Something only the owner can put right. The text is plain and safe to show."""
class Held(dt.Hold):
    """A requirement or usage choice this route does not meet. The text is plain and safe to show."""
class Unsent(dt.Hold):
    """The start was recorded, but this process never handed that turn to the thread. cause says why."""
    def __init__(self,request,cause):
        super().__init__('It was not sent.')
        self.request,self.cause=request,cause
UNREACHABLE='Its host is not reachable.'
def trouble(exc):
    """Why a registered thread could not be opened: ('host' or 'thread', a plain reason), or (None, None) for anything else."""
    code=getattr(exc,'code',None) or str(exc)
    if isinstance(exc,Setup):return 'thread',str(exc)
    if code=='native_refused':return 'thread','Codex refused that thread. Check that it still exists on that host, or register another one.'
    if code in ('owner_mismatch','thread_mismatch'):return 'thread','The thread or account no longer matches its registration.'
    if isinstance(exc,(OSError,subprocess.SubprocessError)) or code.startswith('native_'):return 'host',UNREACHABLE
    return None,None
def now():return time.time_ns()//1000000
def _file(kind,row):
    """One file per exact registration, so another project never inherits a record."""
    return queues.STATE/f"{kind}-{digest([row.get(k) for k in targets.IDENTITY])[:32]}.json"
def _saved(kind,row):
    """This listener's own record for one route. Missing or unreadable proves nothing."""
    try:value=json.loads(queues.private(_file(kind,row)).read_text())
    except (OSError,ValueError):return {}
    return value if isinstance(value,dict) else {}
def _save(kind,row,value):replace_private_file(_file(kind,row),json.dumps(value,sort_keys=True).encode())
def _enrolled(c,row):return digest(c['hosts'].get(row.get('host')))

# Usage. An account reading is an observation, not a control. See swarmarium/billing.py.
USAGE_MS=300000         # How long one reading counts. Every pickup and send reads again.
USAGE_AGAIN_MS=60000    # How often a running turn is checked.
def _reading(c,row):
    """This route's current reading, or {}."""
    r=_saved('usage',row)
    return r if r.get('host')==_enrolled(c,row) and type(r.get('at_ms')) is int and 0<=now()-r['at_ms']<USAGE_MS else {}
def included_only_enforced(c):
    """Whether every registered account was just seen on included usage with no credits a turn could cross into.

    An observation by this listener. Codex offers no control that would enforce it."""
    rows=c.get('targets') or []
    return bool(rows) and all(_reading(c,r).get('covered') is True for r in rows)
def chosen(c):
    """The owner's usage choice. A key that contains or nearly spells the word is still a choice, and an unknown one."""
    if 'usage' not in c and any('usage' in k.casefold() or get_close_matches(k.casefold(),['usage'],cutoff=.8) for k in c):return None
    return c.get('usage','existing-credits')
def usage_hold(c,rows=None,*,strict=False):
    """Why the owner's usage choice allows no work here, or None. Never changes an account.

    A route without a current reading may still be tried, because its pickup reads first. strict refuses it.
    Without rows it asks about every registered route.
    """
    usage=chosen(c)
    if usage=='existing-credits':return None
    if usage!='included-only':return 'Pickup is on hold. policy.json has an unknown usage choice. The owner can use existing-credits or included-only, or remove it.'
    if included_only_enforced(c):return None
    why,known=[],c.get('targets') or [] if rows is None else rows
    for r in known:
        seen=_reading(c,r)
        if seen.get('covered') is True or not (seen or strict):return None
        why.append(seen.get('reason') or 'Its usage has not been read in the last few minutes.')
    return ('Pickup is on hold for the usage policy. '+(why[0] if why else 'No thread is registered.')+
            ' Included-only runs when Codex reports included usage and no credits. '
            'To run it under the account\'s ordinary settings, the owner can set usage to existing-credits in policy.json or remove it.')
def usage_shown(c,rows):
    """usage_hold for display, from what was read lately. Without any reading nothing is known, so nothing is claimed."""
    return usage_hold(c,[r for r in rows if _reading(c,r)] or rows)

# Capabilities. Only a finished turn on the same route, model, program and settings counts, for a limited time.
PROOF_MS=7*86400000
def _proofs(row):
    held=_saved('proof',row)
    return {n:e for n,e in held.items() if n in evidence.KNOWN and isinstance(e,dict)}
def _fresh(e):return type(e.get('at_ms')) is int and 0<=now()-e['at_ms']<PROOF_MS
def witnessed(row):
    """Capabilities this route demonstrated itself, from its own saved observations. Never from what an order, title or policy says."""
    return frozenset(n for n,e in _proofs(row).items() if not e.get('stopped') and _fresh(e))
def lacking(row,name):
    """Why this one capability is not proven here now."""
    if name not in evidence.KNOWN:
        return f'{json.dumps(name,ensure_ascii=False)} is not something this listener can confirm. It can confirm '+' and '.join(evidence.KNOWN)+'.'
    e=_proofs(row).get(name)
    if not e:return f'No finished order on this thread has shown {name} yet.'
    again=f' It counts again once a finished order there uses {name}.'
    if e.get('stopped'):return e['stopped']+again
    return f"Its last proof of {name} is from {evidence.day(e['at_ms'])} and is too old."+again if type(e.get('at_ms')) is int else 'Its saved proof cannot be read.'+again
def proof_digest(row,names):
    held=_proofs(row)
    return digest({n:held.get(n) for n in names})
def record(row,observed,actions,order):
    """Keep what one finished run proved. Digests, times and result addresses only."""
    held,found=_proofs(row),{}
    for name in evidence.KNOWN:
        events=[a for a in actions if a['tool']==name]
        if events:found[name]=dict(order=order,run=observed['run'],at_ms=max(a['at_ms'] for a in events),recorded_ms=now(),host=observed['host'],
                                   model=observed['model'],program=observed['program'],settings=observed['tools']['sha256'],events=events)
    # An older run never replaces a newer proof.
    found={n:e for n,e in found.items() if _fresh(e) and not (n in held and not held[n].get('stopped') and _fresh(held[n]) and held[n]['at_ms']>e['at_ms'])}
    if found:_save('proof',row,{**held,**found})
    return found
def digest(values):
    return hashlib.sha256(json.dumps(values,sort_keys=True,separators=(',',':')).encode()).hexdigest()
def _fields(tid,init,a,t,os):
    who=a.get('account') or {}
    if (who.get('type')!='chatgpt' or not a.get('userId') or t['id']!=tid or
        t['modelProvider']!='openai' or not t.get('model') or t.get('ephemeral')):raise ValueError('unexpected thread')
    path=PureWindowsPath if os=='windows' else PurePosixPath
    return [tid,str(path(init['codexHome'])),a['userId'],who.get('email'),who.get('workspaceName'),
            t['projectId'],t['cwd'],t['modelProvider']]
def identity(role,tid,init,a,t,os):
    """Account, home, project, thread, cwd and provider. Settings are reported per turn, not pinned."""
    return digest(['v2',role,*_fields(tid,init,a,t,os)])
def registered(row,init,a,t,os):
    f=_fields(row['thread'],init,a,t,os)
    return row['pin'] in {digest(['v2',row['role'],*f]),
                          *(digest([row['role'],*f,row['model'],e]) for e in {*EFFORTS,t.get('reasoningEffort')})}
def host(c,name):
    try:return c['hosts'][name]
    except KeyError:raise Setup('That host is not enrolled in policy.json.') from None
def _remote(h):
    return ['/usr/bin/ssh','-T','-oBatchMode=yes','-oConnectTimeout=8','-oServerAliveInterval=15','-oServerAliveCountMax=3',h['ssh']]
def cli(h):
    """The CLI in place now on an enrolled host. One '*' stands for the directory each update renames."""
    want=h['cli']
    if '*' not in want:return want
    if 'ssh' not in h:
        found=sorted(glob.glob(want),key=lambda p:Path(p).stat().st_mtime)
        found=found[-1:]
    else:
        if h['os']!='windows' or "'" in want:raise Setup('The cli path in policy.json cannot be resolved on that host.')
        script=f"(Get-Item -Path '{want}' | Sort-Object LastWriteTime | Select-Object -Last 1).FullName"
        r=subprocess.run([*_remote(h),'powershell -NoProfile -NonInteractive -EncodedCommand '+
                          base64.b64encode(script.encode('utf-16le')).decode()],capture_output=True,text=True,timeout=30,stdin=subprocess.DEVNULL)
        if r.returncode:raise OSError('host unreachable')
        found=[x.strip().replace('\\','/') for x in r.stdout.splitlines() if x.strip()]
    pattern=re.escape(want.replace('\\','/')).replace(r'\*','[A-Za-z0-9._-]+')
    if len(found)!=1 or not re.fullmatch(pattern,found[0],re.I if h['os']=='windows' else 0):raise Setup('The Codex program was not found on its host. Check cli in policy.json.')
    return found[0]
def program(h):
    """The CLI of an enrolled host, checked when it is on this computer."""
    path=cli(h)
    if 'ssh' not in h and not shutil.which(path):raise Setup('The Codex program was not found on its host. Check cli in policy.json.')
    return path
def command(c,name):
    h=host(c,name)
    path=program(h)
    if 'ssh' not in h:return [path,'app-server','--stdio']
    if re.search(r'\s',path):path='"'+path+'"'
    return [*_remote(h),path+' app-server --stdio']
def connect(c,row):
    """Whose thread this is. The approved model gates each send, from the job profile, and never a finished answer."""
    os=host(c,row['host'])['os']
    def verify(init,a,t):
        try:return registered(row,init,a,t,os)
        except ValueError:return False  # Another kind of account or thread.
    return dt.connected(command(c,row['host']),thread_id=row['thread'],verify_identity=verify)

class Worker(agent_review.ConfiguredThread):
    """The owner's thread with its usual tools. Requirements and included-only usage are checked on the live connection."""
    book=staticmethod(lambda name,value:None)  # Where the attempt keeps its own observations, set by the listener.
    observed=before=None
    silent=set()    # Threads whose server broke the connection when asked for its settings. Shared by all workers.
    finished=False  # The turn ended. Its answer no longer depends on usage.
    lapsed=staticmethod(lambda failed:False)  # Whether nothing but the clock ended the lease of a sent turn, set by the listener.
    ending=staticmethod(lambda:None)  # Keeps the owner's own stop before usage interrupts a sent turn, set by the listener.
    def __init__(self,c,p,row,transport):
        super().__init__(transport,thread_id=row['thread'],verify=lambda profile,t,_:profile==p and t['id']==row['thread'],observations=self.actions)
        self.c,self.p,self.row=c,p,row
        self.seen,self.read_at,self.spent,self.report=({},0,None,None)
        self.included=chosen(c)=='included-only'
        self.allowance=billing.Allowance(billing.INCLUDED_ONLY)

    def tools(self):
        """The effective settings of this thread now, and the program that reports them."""
        cwd=self.transport.rpc('thread/read',threadId=self.thread_id,includeTurns=False)['thread']['cwd']
        config=self.transport._call('config/read',cwd=cwd,includeLayers=False).get('config')
        if not isinstance(config,dict):raise dt.Hold('native_refused')
        return dict(tools=evidence.tools(config),program=self.transport.init.get('userAgent'))
    def reported(self):
        """tools(), or None when this server has no such report. A refusal is a complete reply, so the connection stays good."""
        if not hasattr(self.transport,'_call'):return None
        try:return self.tools()
        except dt.Hold as exc:
            if str(exc)!='native_refused':raise
            self.transport.failed=False
        except (AttributeError,KeyError,TypeError,ValueError):pass  # Settings in a shape this version does not know.
    def qualified(self,p):
        """The saved proof still describes this exact host, program, model and settings. Anything else holds until shown again."""
        held={n:e for n,e in _proofs(self.row).items() if n in p['required']}
        if not held:return None  # run refuses this. Before it, scan, reserve and attest do.
        is_now=self.reported()
        for name,e in held.items():
            why=('Codex there does not report its tool settings.' if is_now is None else
                 'Its host entry changed.' if e.get('host')!=_enrolled(self.c,self.row) else
                 'Its model changed.' if e.get('model')!=p['model'] else
                 'Its Codex program changed.' if e.get('program')!=is_now['program'] else
                 'Its tool settings changed.' if e.get('settings')!=is_now['tools']['sha256'] else None)
            if why:_save('proof',self.row,{**_proofs(self.row),name:{**e,'stopped':why}})
        missing=[n for n in p['required'] if n not in witnessed(self.row)]
        if missing:raise Held(' '.join(lacking(self.row,n) for n in missing))
        return is_now

    def _account(self):
        a=self.transport._call('account/read',refreshToken=False)
        account=(a.get('workspaceRouting') or {}).get('chatgptAccountId')
        if (a.get('account') or {}).get('type')!='chatgpt' or not account:raise dt.Hold('billing_account_mismatch')
        return account
    def _usage(self):return self.transport._call('account/rateLimits/read')
    def covered(self):
        """Read the account now. Raise unless included usage pays and there are no credits to cross into."""
        if not self.included:return
        why,asked=None,now()  # It counts from the question. The computer may sleep before the answer is seen.
        if not hasattr(self.transport,'_call'):  # Nothing to ask. Only an earlier reading of this route can speak for it.
            if not usage_hold(self.c,[self.row],strict=True):return
            why='Its usage could not be read.'
        else:
            try:
                self.allowance.read(self._usage(),self._account())
                self.allowance.bounded()
            except dt.Hold as exc:
                if str(exc) not in billing.MESSAGES and str(exc)!='native_refused':raise  # The connection failed. That says nothing about usage.
                if str(exc)=='native_refused':self.transport.failed=False  # A complete reply. The turn can still be stopped here.
                why=billing.MESSAGES.get(str(exc),'Its usage could not be read.')
            except (AttributeError,KeyError,TypeError,ValueError):why='Its usage could not be read.'
        self.read_at=asked
        _save('usage',self.row,dict(at_ms=self.read_at,host=_enrolled(self.c,self.row),covered=why is None,reason=why))
        if why:raise Held(usage_hold(self.c,[self.row],strict=True) or why)

    def aged(self,failed):
        """The usage reading grew too old inside this check, as when the computer slept. The refusal may be about nothing else."""
        return (self.included and not self.finished and bool(self.read_at) and now()-self.read_at>=USAGE_MS and
                getattr(failed,'code',None)=='HOST_CONTROL_UNPROVEN')

    def _notify(self,method,params):
        if method=='account/rateLimits/updated' and self.included:
            try:
                self.allowance.update(params.get('rateLimits'),running=self.stream is not None)
                self.allowance.bounded()
            except dt.Hold as exc:self.spent=Held('It was stopped for the usage policy. '+billing.MESSAGES.get(str(exc),'Its usage could not be read.'))
        if method=='item/completed' and self.stream is not None and params.get('threadId')==self.thread_id:
            item=params.get('item')
            try:call=evidence.call(item)
            except (AttributeError,TypeError,ValueError):call=None  # Watching never disturbs the run.
            if call:self.seen[item['id']]=dict(run=params.get('turnId'),call=call,at_ms=now())
        super()._notify(method,params)

    def probe(self,p):
        current=self.transport.rpc('thread/read',threadId=self.thread_id,includeTurns=False)['thread']
        if current['model']!=p['model']:raise dt.Hold('model_not_approved')  # A plain reason before the general check.
        ready=super().probe(p)
        if p['required']:self.qualified(p)
        elif self.before is None and self.thread_id not in self.silent:  # What an ordinary run may show later. Never a condition for it.
            self.silent.add(self.thread_id)  # If this connection is lost over it, the next one does not ask.
            self.before=self.reported() or {}
            self.silent.discard(self.thread_id)
        self.covered()
        return ready
    def run(self,p,context,text,guard,progress,deadline):
        try:return self._send(p,context,text,guard,progress,deadline)
        except Exception as exc:
            # used holds a request from just before its send. Without it the turn never left. A busy thread is tried again here.
            if str(agent_review.UUID(context['request'])) in self.used or getattr(exc,'code',None)=='WRITER_BUSY':raise
            raise Unsent(context['request'],exc) from exc
    def _send(self,p,context,text,guard,progress,deadline):
        self.seen,self.spent,self.finished={},None,False
        have=self.qualified(p) if p['required'] else self.before
        if p['required'] and not have:raise Held('Its saved proof is gone.')
        self.covered()
        self.observed=dict(run=None,model=p['model'],host=_enrolled(self.c,self.row),sent_ms=now(),events={},**(have or {}))
        before,stream=copy(self.allowance),None
        def watched(*operation):
            nonlocal stream
            stream=self.stream or stream
            try:
                if self.spent:raise self.spent
                if stream and stream.rerouted and (self.included or p['required']):raise Held('Codex moved it to another model, so it was stopped.')
                if self.included and self.read_at and now()-self.read_at>=USAGE_AGAIN_MS:self.covered()
            except Held:
                if not (stream and stream.ended):
                    if stream and stream.turn:self.ending()
                    raise
            while True:
                self.finished=bool(stream and stream.ended)  # A finished answer is never judged by usage.
                try:return guard(*operation)
                except Exception as exc:
                    if not (stream and stream.turn):raise
                    if self.aged(exc):
                        try:self.covered()
                        except Exception as failed:
                            if not (isinstance(failed,Held) and stream.ended):
                                self.ending()
                                raise
                        continue  # The whole check again. Whatever else refused it still does.
                    # A lease that merely ran out is no reason to interrupt our running turn. It is watched to its end, and its
                    # answer is then recorded like that of any uncertain attempt.
                    if not self.lapsed(exc):raise
                    return
        def counted():
            """Only a count. If it is refused, the next check decides within a second, on a connection that can still interrupt."""
            try:progress()
            except Exception:pass
        if p['required']:self.book('observed.json',self.observed)
        self.transport.worker_window=(watched,deadline)
        try:result=super().run(p,context,text,watched,counted,deadline)
        finally:
            self.transport.worker_window=None
            if stream and stream.turn:self._keep(stream.turn)
        if self.included and self.read_at:
            try:self.book('usage.json',before.report('included',self._usage,self._account()))
            except Exception:pass  # A finished answer does not depend on this report.
        return result
    def reconcile(self,p,context,guard,deadline,settings=None):
        if self.stream is not None and self.stream.turn:self._keep(self.stream.turn)
        try:return super().reconcile(p,context,guard,deadline,settings)
        except agent_review.SwarmariumError as exc:
            if exc.code!='TURN_IN_PROGRESS' or not self.included or not hasattr(self.transport,'_call'):raise
            try:
                if self.spent:raise self.spent
                if now()-self.read_at>=USAGE_AGAIN_MS:self.covered()
            except Held:
                self._interrupt(context['request'])
                raise
            raise
    def _interrupt(self,request):
        """Stop exactly our own turn, found by its request, after a reconnect. The owner's usage choice no longer covers it."""
        turns=self.transport.rpc('thread/read',threadId=self.thread_id,includeTurns=True)['thread']['turns']
        mine=[t['id'] for t in turns if t['status']=='inProgress' and any(
            i.get('type')=='userMessage' and i.get('clientId')==str(agent_review.UUID(request)) for i in t['items'])]
        if len(mine)==1:self.transport._call('turn/interrupt',threadId=self.thread_id,turnId=mine[0])
    def _keep(self,run):
        """Times and request digests of this run's own events. No query, page or answer."""
        mine={k:e for k,e in self.seen.items() if e['run']==run}
        if self.observed is not None and (mine or self.p['required']):
            self.observed=dict(self.observed,run=run,events={**self.observed['events'],**mine})
            self.book('observed.json',self.observed)

    def history(self,run):
        """This exact completed turn, read back from the thread itself."""
        turns=self.transport.rpc('thread/read',threadId=self.thread_id,includeTurns=True)['thread'].get('turns') or []
        found=[t for t in turns if t.get('id')==run]
        if (len(found)!=1 or found[0].get('status')!='completed' or found[0].get('itemsView','full')!='full' or found[0].get('truncated')
            or len({i.get('id') for i in found[0]['items']})!=len(found[0]['items'])):raise Held('The thread does not show that finished turn completely.')
        return found[0]
    def proven(self,run,observed):
        return evidence.actions(self.history(run),observed['tools'],observed['events'],run,observed['sent_ms'],now())
    def actions(self,context,run,items):
        """Tool evidence for a run whose order asks for it. An ordinary run needs none."""
        need=self.p['required']
        if not need:return []
        seen=self.observed or {}
        if not seen.get('tools') or seen['run'] not in (None,run):raise Held('The settings this run used were not recorded, so its tool use cannot be confirmed.')
        self._keep(run)
        found=[a for a in self.proven(run,self.observed) if a['tool'] in need]
        missing=[n for n in need if n not in {a['tool'] for a in found}]
        if missing:raise Held('The finished run does not show '+' or '.join(missing)+' with a dated result.')
        self.book('evidence.json',dict(run=run,actions=found,read_ms=now()))
        return found

@contextmanager
def worker(c,p,row,*,new_order=False):
    with connect(c,row) as transport:
        if new_order:
            # Capture the owner's current choice before hashing a new reservation.
            # The registered model is retained only to verify the legacy pin.
            p['model']=transport.rpc('thread/read',threadId=row['thread'],includeTurns=False)['thread']['model']
        yield Worker(c,p,row,transport)

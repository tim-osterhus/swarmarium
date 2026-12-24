"""Owner-local project homes. The MCP server imports only the scoped adapter."""
import json, os, re, stat, sys
from contextlib import contextmanager
from pathlib import Path
from zoneinfo import ZoneInfo
from swarmarium import orchestration, peer_secrets
from swarmarium.store import SqliteStore
from swarmarium.mcp_server import _ScopedProfile
from . import locks as fcntl

def default_root():
    """SWARMARIUM_OWNER_HOME, or the usual private application folder of this account."""
    chosen = os.environ.get('SWARMARIUM_OWNER_HOME')
    if chosen:
        if not Path(chosen).is_absolute():
            raise ValueError('SWARMARIUM_OWNER_HOME must be an absolute path')
        return Path(chosen)
    if sys.platform == 'darwin':
        return Path.home() / 'Library' / 'Application Support' / 'Swarmarium' / 'owned'
    return Path.home() / '.local' / 'share' / 'swarmarium' / 'owned'

ROOT = default_root()
# Set only by the offline checks. Windows cannot prove POSIX ownership, so real use there is refused.
DISPOSABLE = False
os.umask(0o077)

def private(path, directory=False):
    s = path.lstat()
    valid = stat.S_ISDIR(s.st_mode) if directory else stat.S_ISREG(s.st_mode) and s.st_nlink == 1
    if os.name != 'posix' and not DISPOSABLE:
        raise PermissionError("Owner services need macOS or Linux")
    if not valid or os.name == 'posix' and (s.st_uid != os.getuid() or s.st_mode & 0o077):
        raise PermissionError("Expected private owner storage")
    return path

NAME = '[a-z][a-z0-9-]{0,62}'

def check_settings(value):
    if (not isinstance(value, dict) or set(value) != {'owner', 'creator', 'creator_device', 'timezone'}
            or not all(isinstance(v, str) for v in value.values())
            or not all(re.fullmatch(NAME, value[k]) for k in ('owner', 'creator', 'creator_device'))):
        raise ValueError('settings.json needs owner, creator, creator_device and timezone')
    ZoneInfo(value['timezone'])
    return value

def settings():
    """Who owns this home and which one creator identity its connector uses. Written once by owner.py init."""
    return check_settings(json.loads(private(ROOT/'settings.json').read_text()))

def actor():
    return settings()['creator']

def home(project):
    if not re.fullmatch(NAME, project):
        raise ValueError("Invalid registered name")
    return ROOT / 'projects' / project

def names():
    return sorted(x.name for x in private(ROOT/'projects', True).iterdir()
                  if not x.name.startswith('.') and (x/'owner.json').is_file())

class OwnerStore(SqliteStore):
    """One writer under owner.json. Any failed lifecycle step rolls back the whole renewal."""
    current = None

    def _transaction(self, *, write=False):
        if self.current is None:
            return super()._transaction(write=write)
        from contextlib import nullcontext
        return nullcontext(self.current)

    @contextmanager
    def rotation(self):
        with super()._transaction(write=True) as conn:
            self.current=conn
            try:
                yield
            finally:
                self.current=None

@contextmanager
def opened(project, owner=False):
    d = home(project)
    for parent in (ROOT, d.parent, d):
        private(parent, True)
    with private(d/'owner.json').open() as handle:
        fcntl.flock(handle, fcntl.LOCK_EX if owner else fcntl.LOCK_SH)
        info = json.load(handle)
        if info['owner_id'] != settings()['owner'] or info['project_id'] != project:
            raise PermissionError
        with (OwnerStore if owner else SqliteStore)(private(d/'authority.sqlite'), init_schema=False) as store:
            if store.project_info() != info:
                raise PermissionError
            yield d, store, info

def unlock(d, kind, sealed, installation):
    if not sealed.startswith(peer_secrets.PREFIX):
        raise PermissionError
    keydir = private(private(ROOT/'keys', True)/d.name, True)
    wrap = private(keydir/(kind+'.wrap'))
    os.environ['SWARMARIUM_'+kind.upper()+'_WRAP_FILE'] = str(wrap)
    return peer_secrets.unseal(kind, sealed.strip(), installation)

READS = frozenset(("get_attention","list_attention","project_snapshot","get_briefing","list_activity","get_evidence"))
# A pause stops new work. The owner can still see where every order stands.
PAUSED_READS = READS | {"me","work_status","launch_status"}

def title(store, order):
    """One short printable line from this project's own record, or nothing. Untrusted text."""
    with store._transaction() as db:
        found=db.execute("SELECT title FROM work_orders WHERE work_order_id=?",(order,)).fetchone()
    line=' '.join(''.join(c for c in ' '.join(found[0].split()) if c.isprintable()).split()) if found else ''
    return line if len(line)<=60 else line[:59]+'…'

def pins(value):
    entries = value if isinstance(value,list) else [value]
    found = {}
    for b in entries:
        if (not isinstance(b,dict) or set(b) != {'work_order_id','generation','grant_id'}
                or not re.fullmatch("wo-[a-f0-9]{32}", b['work_order_id'])
                or type(b['generation']) is not int or b['generation']<1
                or not isinstance(b['grant_id'],str) or b['work_order_id'] in found):
            raise PermissionError
        found[b['work_order_id']]=b
    if len({x['grant_id'] for x in entries})!=1: raise PermissionError
    return found

def bindings(d):
    path=d/'creator-read.json'
    return pins(json.loads(private(path).read_text())) if path.exists() else {}

def binding(d):
    found=bindings(d)
    if len(found)>1: raise PermissionError
    return next(iter(found.values()),None)

def call(project, operation, params, *, dashboard=None):
    with opened(project) as (d,store,info):
        if (d/'paused').exists() and operation not in PAUSED_READS:
            raise PermissionError
        grant = json.loads(private(d/'connection.json').read_text())
        token = unlock(d,'worker',grant['sealed'],info['installation_id'])
        class Client:
            def scoped_call(self, op, args):
                return orchestration.scoped_call(store, token, op, args)
        identity = dict(project_id=project, installation_id=info['installation_id'], actor_id=actor())
        profile = _ScopedProfile(Client(), 'orchestrator', identity)
        scope=profile.initial
        if operation in READS or 'read_order_id' in scope or 'read_orders' in scope:
            pinned=bindings(d)
            allowed=scope.get('read_orders') or [dict(work_order_id=scope.get('read_order_id'),generation=scope.get('read_generation'))]
            authorized={v['work_order_id']:v['generation'] for v in allowed}
            exact={k for k,v in pinned.items() if v['grant_id']==grant['grant'] and authorized.get(k)==v['generation']}
            if not exact or not READS.issubset(profile.tools): raise PermissionError
            if operation in READS and params.get('work_order_id') not in exact: raise PermissionError
        if dashboard is not None:
            if not READS.issubset(profile.tools): raise PermissionError
            if operation == 'me':
                if dashboard: raise PermissionError
                # Only the exact orders. One that lost its binding hides itself and nothing else.
                rows=[dict(v) for v in allowed if v['work_order_id'] in exact]
                for row in rows:
                    if name:=title(store,row['work_order_id']): row['title']=name
                if len(rows)>1: return dict(project_id=project,read_orders=rows)
                row=rows[0]
                return dict(project_id=project,read_order_id=row.pop('work_order_id'),read_generation=row.pop('generation'),**row)
            from .creator_adapter import read
            if operation not in READS or dashboard['project_id']!=project: raise PermissionError
            options={k:v for k,v in params.items() if k!='work_order_id'}
            return read(profile,project,params['work_order_id'],operation,options,expected_generation=dashboard['generation'])
        return profile.call(operation,params)

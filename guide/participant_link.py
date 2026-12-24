"""Local foreground link for an approved participant. Cloudflare Access signs the person in."""
import functools,http.server,json,os,re,shutil,subprocess,sys,threading
from pathlib import Path
HOME_SITE=Path(__file__).resolve().parents[1]/'site.json'
TOOL_HELP={
    'cloudflared':"""cloudflared signs you in to the workspace. Install it yourself, then run this again.
  Mac:      brew install cloudflared
  Windows:  winget install --id Cloudflare.cloudflared
  or from   https://developers.cloudflare.com/cloudflare-one/connections/connect-networks/downloads/""",
    'curl':"""curl is started by cloudflared. macOS and current Windows include it (/usr/bin/curl, System32\\curl.exe).
  If yours is missing: https://curl.se/download.html"""}
NOT_INVITED=('This sign-in is not set up here, or its access has ended. '
             'Sign in with the address that was invited. If you did, ask the workspace owner.')
class Disconnected(Exception):
    """No answer from the workspace. The request may or may not have arrived."""
class Refused(Exception):
    """The workspace answered and said no."""
    def __init__(self,status):super().__init__(status);self.status=status
def site():
    # Owner configuration, written into the kit when it is built.
    url=json.loads(HOME_SITE.read_bytes())['site']
    if not re.fullmatch(r'https://[a-z0-9.-]+(/[A-Za-z0-9_-]+)*',url):raise ValueError('site.json')
    return url
def error(code,message):return json.dumps({'error':{'code':code,'message':message}}).encode()
def places(name,platform=None,env=None):
    """Usual install locations, for programs that a desktop launch leaves off PATH."""
    platform=platform or sys.platform;env=os.environ if env is None else env
    if platform!='win32':return [Path(d)/name for d in ('/opt/homebrew/bin','/usr/local/bin','/usr/bin')]
    found=[]
    for key,sub in (('ProgramFiles','cloudflared'),('ProgramFiles(x86)','cloudflared'),('ProgramW6432','cloudflared'),
                    ('LOCALAPPDATA','Microsoft/WinGet/Links'),('SystemRoot','System32')):
        if env.get(key):found.append(Path(env[key])/sub/(name+'.exe'))
    return found
def installed(name):
    """Every match on PATH, in order. A relative entry, or the working directory that Windows would add, never hides one."""
    ends=os.environ.get('PATHEXT','.COM;.EXE;.BAT;.CMD').split(';') if os.name=='nt' else ['']
    folders=[f.strip('"') for f in os.environ.get('PATH','').split(os.pathsep)]
    return [found for f in folders if os.path.isabs(f) for end in ends if (found:=shutil.which(os.path.join(f,name+end)))]
def tool(name):
    """Absolute path of a program that starts, or None. The working directory never counts."""
    here,kit=Path.cwd(),HOME_SITE.parent
    for path in dict.fromkeys([*installed(name),*map(str,places(name))]):
        path=Path(path)
        if not path.is_absolute() or not path.is_file():continue
        if any(path.resolve().is_relative_to(d) for d in (here,kit)):continue
        try:
            if subprocess.run([str(path),'--version'],stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL,timeout=15).returncode==0:return str(path)
        except (OSError,subprocess.SubprocessError):continue
    return None
@functools.cache
def command():
    cloud,curl=tool('cloudflared'),tool('curl')
    if not cloud or not curl:raise Disconnected('cloudflared or curl is missing')
    # `cloudflared access curl` starts curl by name, so its folder must be on PATH.
    return cloud,dict(os.environ,PATH=os.pathsep.join([str(Path(curl).parent),os.environ.get('PATH','')]))
def answer(status,data):
    """Pass a workspace answer through. Anything that is not one is a lost connection."""
    try:doc=json.loads(data)
    except ValueError:doc=None
    if status in (401,403):
        return status,data if isinstance(doc,dict) else error('ACCESS_REFUSED','Workspace sign-in was refused')
    if isinstance(doc,dict) and (status in (200,202) or 400<=status<=501):return status,data
    raise Disconnected('No usable answer from the workspace')
signing=threading.Lock()
def missing():
    """What to install first, or None."""
    return next((text for name,text in TOOL_HELP.items() if not tool(name)),None)
def _sign_in(cloud,env):
    # The output can contain a sign-in token. It is never shown or kept. A person may need minutes for an email code.
    return subprocess.run([cloud,'access','login','--quiet','--auto-close',site()],stdin=subprocess.DEVNULL,
                          stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,env=env).returncode==0
def sign_in():
    """The usual browser sign-in, or at once when it is still valid. False when it did not finish."""
    with signing:return _sign_in(*command())
def fetch(path,payload,mime):
    # One at a time: an expired sign-in opens one browser page, not one per retry.
    if not signing.acquire(timeout=20):raise Disconnected('Waiting for browser sign-in')
    try:
        cloud,env=command()
        r=subprocess.run([cloud,'access','curl',site()+path,'--silent','--max-time','25',
            '-H','Content-Type: '+mime,'--data-binary','@-','--write-out','\\n%{http_code}'],
            input=payload,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,timeout=100,env=env)
        data,_,status=r.stdout.rpartition(b'\n')
        if r.returncode or not re.fullmatch(rb'[1-5][0-9]{2}',status):raise Disconnected('No answer from the workspace')
        return answer(int(status),data)
    except subprocess.TimeoutExpired:
        # curl itself ends after 25 seconds, so a sign-in page is open. Wait for the person, not for a clock.
        _sign_in(cloud,env)
        raise Disconnected('The sign-in was renewed') from None
    except (OSError,subprocess.SubprocessError):raise Disconnected('No answer from the workspace') from None
    finally:signing.release()
def exchange(payload):return fetch('',payload,'application/octet-stream')
class AgentLink(http.server.BaseHTTPRequestHandler):
    def log_message(self,*args):pass
    def do_POST(self):
        try:status,data=self.forward()
        except Exception:
            # Never a refusal, and never retried here: the caller knows which calls may repeat.
            status,data=503,error('DISCONNECTED','The workspace could not be reached. The request may have arrived.')
        self.send_response(status)
        self.send_header('Content-Type','application/json')
        self.send_header('Content-Length',str(len(data)))
        self.send_header('Cache-Control','no-store')
        self.end_headers()
        self.wfile.write(data)
    def forward(self):
        refused=403,error('LOCAL_REQUEST_REFUSED','This link carries only this device\'s own requests')
        key=re.fullmatch(r'Bearer ([a-zA-Z0-9_.~-]+)',self.headers.get('Authorization',''))
        length=self.headers.get_all('Content-Length',[])
        if not (self.path in ('/v1/devices/pair','/v1/scoped/me','/v1/scoped/peer') and
                self.headers.get_all('Host')==['127.0.0.1:'+str(self.server.server_port)] and
                'Origin' not in self.headers and 'Transfer-Encoding' not in self.headers and
                len(self.headers.get_all('Authorization',[]))==1 and key and
                len(length)==1 and re.fullmatch('[0-9]{1,12}',length[0]) and int(length[0])>0):return refused
        n=int(length[0])
        if n>self.server.limit:return 413,error('TOO_LARGE','Over the %d byte limit of this connection'%self.server.limit)
        body=self.rfile.read(n)
        if len(body)!=n:return refused
        return self.server.exchange(self.path.encode()+b'\n'+key[1].encode()+b'\n'+body)
class Link(http.server.ThreadingHTTPServer):
    # On Windows address reuse would let two guides share one port.
    allow_reuse_address=os.name!="nt"
def server(port,limit,send=exchange):
    srv=Link(('127.0.0.1',port),AgentLink)
    srv.limit=limit;srv.exchange=send
    return srv
if __name__=='__main__':
    with server(int(sys.argv[1]),int(sys.argv[2])) as s:s.serve_forever()

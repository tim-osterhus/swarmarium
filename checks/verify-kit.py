"""Inspect both built kits and really install the one for this system offline.

    python checks/verify-kit.py [DIST] [--rebuild SITE.json WHEELHOUSE]

--rebuild also builds again from copies of the source with LF and with CRLF line endings, and compares every byte.
Nothing here signs in, contacts a workspace or starts Codex. Only the kit for this computer's system can be installed.
"""
import argparse,ast,hashlib,json,re,shutil,subprocess,sys,tempfile,zipfile
from pathlib import Path
W=Path(__file__).resolve().parents[1]
STARTERS=dict(macos='Start.command',windows='Start.cmd')
HERE=dict(darwin='macos',win32='windows').get(sys.platform)
OUTPUT=('manifest.json','swarmarium-macos.zip','swarmarium-windows.zip','web.zip')
INSTALL='''import pathlib,runpy,sys
s=runpy.run_path("setup.py")
s["verify"](s["ROOT"],s["PACKAGE"][1]);s["platform_check"](*s["PACKAGE"]);s["load_runtime"]()
base=s["destination"](pathlib.Path(sys.argv[1]))
first=s["install"](base,s["PACKAGE"][1])
assert first==s["install"](base,s["PACKAGE"][1]) and s["sealed"](first)
if sys.version_info[:2] == (3, 11):
    # Break only this temporary installation. Start must repair it from the same kit.
    next((first/"env").rglob("cryptography/fernet.py")).unlink()
    assert not s["sealed"](first)
    assert first==s["install"](base,s["PACKAGE"][1]) and s["sealed"](first)
from swarmarium.connect import transport,save
with transport(base) as u:assert u.startswith("http://127.0.0.1:")
save(base/"local-port.json",{"port":int(u.rsplit(":",1)[1])})
with transport(base,resume=True) as other:assert u==other
print("install and local bridge lifecycle passed")
'''

def check(condition,message):
 if not condition:raise SystemExit('Kit check failed. '+message)

def start(root,*args):
 return subprocess.run([sys.executable,'-IB',*args],cwd=root,stdin=subprocess.DEVNULL,capture_output=True,encoding='utf8',errors='replace',timeout=900)

def passed(result):
 print(result.returncode,result.stdout.strip()[-200:],result.stderr.strip()[-600:])
 check(result.returncode==0,'A step on this computer did not finish.')

def inspect(dist,manifest,kind,root):
 path=dist/f'swarmarium-{kind}.zip'
 data=path.read_bytes()
 check(manifest[kind]['sha256']==hashlib.sha256(data).hexdigest() and manifest[kind]['bytes']==len(data),'The manifest names other bytes.')
 with zipfile.ZipFile(path) as z:
  names=z.namelist()
  check(not z.testzip() and len(names)==len(set(names)),'The archive is damaged.')
  for f in names:
   check(not f.startswith('/') and '..' not in Path(f).parts and '\\' not in f and ':' not in f,'Unsafe name '+f)
   if f.endswith('.py'):compile(z.read(f),f,'exec')
  pins=re.search('^PACKAGE = (.*)',z.read('setup.py').decode(),re.M)[1]
  _,pins=ast.literal_eval(pins)
  check(set(names)==set(pins)|{'setup.py'} and all(hashlib.sha256(z.read(f)).hexdigest()==pin for f,pin in pins.items()),'A file is not pinned.')
  check(set(STARTERS.values())&set(names)=={STARTERS[kind]},'The launcher is for the other system.')
  host=json.loads(z.read('site.json'))['site'].split('/')[2].encode()
  check(not [f for f in names if f!='site.json' and not f.startswith('wheels/') and host in z.read(f)],'The address belongs only in site.json.')
  z.extractall(root)
 print(kind,'sealed',len(names),'files')
 # A download that changed must stop before anything is installed.
 bad=root.parent/(kind+'-changed');shutil.copytree(root,bad)
 with (bad/'swarmarium/models.py').open('ab') as f:f.write(b'#')
 r=start(bad,'setup.py','verify')
 check(r.returncode and 'A kit file changed' in r.stderr,'A changed file was accepted.')

def rebuild(dist,site,wheels,tmp):
 kept=('swarmarium','owner/public','guide')
 for name,end in (('lf',b'\n'),('crlf',b'\r\n')):
  copy=tmp/name
  files=[W/n for n in ('LICENSE','contribute.py','provision.py')]+[p for d in kept for p in (W/d).rglob('*') if p.is_file() and p.suffix!='.pyc']
  for p in files:
   to=copy/p.relative_to(W);to.parent.mkdir(parents=True,exist_ok=True)
   to.write_bytes(p.read_bytes().replace(b'\r\n',b'\n').replace(b'\n',end))
  passed(start(copy,str(copy/'guide/build.py'),'--synthetic','--site',str(site),'--wheelhouse',str(wheels),'--out',str(tmp/(name+'-out'))))
  for f in OUTPUT:check((tmp/(name+'-out')/f).read_bytes()==(dist/f).read_bytes(),f'{f} differs when built from {name} source.')
 print('Two rebuilds gave the same bytes.')

def main():
 parser=argparse.ArgumentParser(description=__doc__,formatter_class=argparse.RawDescriptionHelpFormatter)
 parser.add_argument('dist',nargs='?',type=Path,default=W/'dist')
 parser.add_argument('--rebuild',nargs=2,type=Path,metavar=('SITE','WHEELHOUSE'))
 args=parser.parse_args()
 dist=args.dist.resolve()
 manifest=json.loads((dist/'manifest.json').read_bytes())
 with tempfile.TemporaryDirectory() as folder:
  tmp=Path(folder).resolve()
  for kind in STARTERS:inspect(dist,manifest,kind,tmp/kind)
  for kind in STARTERS:
   if kind!=HERE:
    r=start(tmp/kind,'setup.py','verify')
    check(r.returncode and 'the kit for the other system' in r.stderr,'The kit for another system was accepted.')
    print(kind,'refused on this system. Its installation is not tested here.')
  if HERE:
   local=tmp/'local';local.mkdir()
   passed(start(tmp/HERE,'setup.py','verify'))
   passed(start(tmp/HERE,'-c',INSTALL,str(local)))
   if HERE=='windows':
    # The launcher finds Python itself.
    r=subprocess.run(['cmd','/d','/c',r'.\Start.cmd','verify'],cwd=tmp/HERE,stdin=subprocess.DEVNULL,capture_output=True,timeout=300)
    check(r.returncode==0 and b'Verified the platform' in r.stdout,'Start.cmd did not run the kit.')
    print('Start.cmd passed')
  if args.rebuild:rebuild(dist,*(p.resolve() for p in args.rebuild),tmp)
 print('PASS')

if __name__=='__main__':main()

"""Windows pull worker. Never execute repository code or remote shell input on the PC."""
import concurrent.futures as cf, ctypes, datetime, json, os, pathlib, re, shutil, subprocess as sp, sys, tempfile, time, threading, tarfile, hashlib, secrets
import failure_report, peer
P=pathlib.Path
base=P(__file__).resolve().parent
if os.name=='nt':
 import local_slots
 state=local_slots.STATE
 os.environ.update(local_slots.BUILD_ENV)
 if local_slots.BUILD_ENV:tempfile.tempdir=local_slots.BUILD_ENV['TEMP']
else:
 state=base/'state'
state.mkdir(exist_ok=True)
projects=json.loads((base/'projects.json').read_text()) if (base/'projects.json').is_file() else {}
docker=['docker.exe','--context','desktop-linux']
def run(argv,**kw):
 return sp.run(argv,creationflags=getattr(sp,'CREATE_NO_WINDOW',0),timeout=kw.pop('timeout',40),stderr=sp.PIPE,**kw)
def get(argv,**kw):
 return run(argv,stdout=sp.PIPE,check=True,**kw).stdout.decode('utf8','replace').strip()
def dc(*args,**kw):return get(docker+list(args),**kw)
def log(s):
 with (state/'worker.log').open('a',encoding='utf8') as f:
  f.write(time.strftime('%Y-%m-%d %H:%M:%S ')+s+'\n')
def ssh(host,*args):
 if not re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9_.-]*',host):raise ValueError('Invalid SSH alias')
 if any(not re.fullmatch('[a-z0-9_]+',x) for x in args):raise ValueError('Invalid job')
 return ['ssh.exe' if os.name=='nt' else '/usr/bin/ssh','-T','-o','StrictHostKeyChecking=yes','-o','ForwardAgent=no','-o','ClearAllForwardings=yes','-o','BatchMode=yes','-o','ConnectTimeout=7','-o','ServerAliveInterval=10','-o','ServerAliveCountMax=2',host,'~/.local/bin/local-check',*args]
def rpc(j,action,**kw):return get(ssh(j['host'],action,j['id'],j['lease']),**kw)
def layout_settings(config):
 # Only the Windows registration can select a script, workspace and browser variable.
 d=config.get('layout')
 if type(d)!=dict or set(d)-{'script','package','browserEnv','tmpEnv'}:return None
 if not all(isinstance(x,str) for x in d.values()):return None
 if not re.fullmatch(r'[a-zA-Z0-9][\w:.-]{0,62}',d.get('script','layout'),re.ASCII):return None
 if 'package' in d and not re.fullmatch(r'(?:@[a-zA-Z0-9][\w.-]*/)?[a-zA-Z0-9][\w.-]*',d['package'],re.ASCII):return None
 for k in ('browserEnv','tmpEnv'):
  if k in d and (not re.fullmatch('[A-Z][A-Z0-9_]{1,79}',d[k]) or d[k] in ('PATH','HOME','LD_PRELOAD','NODE_OPTIONS')):return None
 return d
def layout_command(config,pnpm):
 d=layout_settings(config)
 if d is None:raise ValueError('Layout not enabled')
 pm='pnpm' if pnpm else 'npm'
 if 'package' in d:pm+=(' --filter ' if pnpm else ' --workspace ')+d['package']
 return pm+' run '+d.get('script','layout')
def lint_command(pnpm):
 # Inspect the manifest only in the offline container. Never interpolate script text.
 # Biome's default display limit can be exhausted entirely by warnings and infos.
 cmd=('pnpm' if pnpm else 'npm')+' run lint'
 opts= (' ' if pnpm else ' -- ')+'--diagnostic-level=error --max-diagnostics=100'
 direct=r"""node -e 'const s=require("./package.json").scripts?.lint; process.exit(typeof s==="string" && /^biome[ \t]+check(?:[ \t]+\.)?$/.test(s.trim()) ? 0 : 1)'"""
 return 'if '+direct+'; then '+cmd+opts+'; else '+cmd+'; fi'
def valid(j):
 if not isinstance(j,dict) or j.get('project') not in projects:return False
 if 'failFast' in j and (j['failFast'] is not True or j.get('suite') not in ('test','check')):return False
 profile=projects[j['project']].get('profile','npm')
 if j.get('suite') in ('js','php') and profile!='fullstack' or j.get('suite')=='incident' and profile!='monorepo' or j.get('suite')=='typecheck' and profile in ['static-site','editor']:return False
 if j.get('suite')=='layout' and layout_settings(projects[j['project']]) is None:return False
 if re.fullmatch(r'(?:docker-[a-z][a-z0-9_-]{0,30}|run-[a-z][a-z0-9-]{0,23}(?:_[0-9a-f]{24})?)',j.get('suite','')):
  return all(re.fullmatch('[0-9a-f]{%d}'%n,j.get(k,'')) for k,n in [('commit',40),('id',16),('lease',32)])
 return (j.get('suite') in ('test','check','lint','build','typecheck','js','php','incident','layout') and all(re.fullmatch('[0-9a-f]{%d}'%n,j.get(k,'')) for k,n in [('commit',40),('id',16),('lease',32)]))
def mem():
 class Mem(ctypes.Structure):
  _fields_=[('length',ctypes.c_ulong),('percent',ctypes.c_ulong)]+[(k,ctypes.c_ulonglong) for k in ('total','available','a','b','c','d','e')]
 m=Mem();m.length=ctypes.sizeof(m)
 if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(m)):raise OSError()
 return int(m.available/1048576)
def dockmem():
 x=dc('run','--rm','--network','none','--cap-drop','ALL','--memory=32m','--user','node','node:24-bookworm','awk','/^MemAvailable:/ {print $2}', '/proc/meminfo',timeout=20)
 return int(x)//1024
RAM_TARGET=1024
RAM_MARGIN=500
AGE_SECONDS=600

def stage_busy():
 # During bounded staging startup the controller accounts for active tests.
 # Defer new claims until startup completes. An abandoned state expires.
 try:
  snap=json.loads((state/'project-previews'/'status.json').read_text())
  return snap['status'] in ('building','starting','database','checking') and 0<=time.time()-snap['at']<100
 except (KeyError,OSError,TypeError,ValueError):
  return False

def sample_outcome(result):
 # A failed assertion can still yield a measured test run. Older false entries
 # have no receipt attached and stay unqualified. Never turn a failure into a pass.
 if result.get('status')=='passed':return True
 summary=result.get('summary','')
 if (result.get('status')=='failed' and isinstance(summary,str)
     and re.match(r'^stage=(?:php|unit|test|vitest|targeted-tests|check), ',summary)
     and re.search(r', reason=exit_[12](?:, |$)',summary)
     and re.search(r', failed=[1-9][0-9]*(?:, |$)',summary)
     and 'cleanup=pending' not in summary):
  return 'tests-failed'
 return False

def estimate(profile,suite,history=()):
 # Keep a conservative starting point until a complete run has been sampled.
 kind=profile.get('profile','npm')
 initial=int(profile.get('jobMiB') or {'editor':640,'monorepo':4096,'modular':3584,
     'templates':1536,'scripts':2048,'module':1792,'static-site':2048,
     'backend':2048,'fullstack':3072}.get(kind,2560))
 if suite=='incident':initial=2048
 if suite=='layout':initial=3072
 if suite.startswith('docker-'):initial=4096
 if suite.startswith('run-'):
  cfg=profile.get('runtimes',{}).get(suite[4:].split('_')[0],{})
  initial=4096 if cfg.get('fixtures') else min(5120,int(profile.get('jobMiB',3072)))
  if suite.startswith('run-node-test_') and 'node-test' not in profile.get('runtimes',{}):initial=1024
 if suite=='php' or kind=='fullstack' and suite in ('check','test'):initial=max(initial,2560)
 samples=[(p,ok) for row in history if isinstance(row,(list,tuple)) and len(row)==2
          for p,ok in [row] if type(p)==int and 0<p<=16384 and (type(ok)==bool or ok=='tests-failed')][-6:]
 if not samples:return initial
 peak=max(p for p,_ in samples)
 safe=peak+max(256,(peak+4)//5)
 passed=sum(ok is True for _,ok in samples)
 completed=passed+sum(ok=='tests-failed' for _,ok in samples)
 floor=max(384,initial//2) if completed>=2 else initial
 # Fixture runs can miss short-lived containers. Never discount on idle samples.
 if suite.startswith('docker-') or (suite.startswith('run-') and cfg.get('fixtures')):
  floor=max(floor,3072 if sum(p>=128 and bool(ok) for p,ok in samples)>=2 else initial)
 # Lint often performs a single scan. Require a successful observation before
 # discounting the project profile, and keep all measured peaks as a lower bound.
 if suite=='lint' and passed and not profile.get('jobMiB'):
  floor=min(floor,1536)
 return max(floor,((safe+127)//128)*128)

def growth_budget(running):
 # Compare active containers with the normal and high estimates separately.
 high=sum(max(0,need-used) for need,used in running)
 normal=sum(max(0,(need*5+5)//6-used) for need,used in running)
 return normal,high

def admissible(free,running):
 # Largest padded estimate that fits both tests, including integer rounding.
 normal,high=growth_budget(running)
 return max(0,min((free-normal-RAM_TARGET)*6//5,free-high-RAM_TARGET+RAM_MARGIN))

def fit(host,vm,cost,running):
 # Both readings already include current usage. Charge only projected growth.
 expected,growth=growth_budget(running)
 free=min(host,vm)
 remaining=free-cost-growth
 # Estimates include a 20% (or larger) high-side margin. Avoid counting
 # this as normal consumption while keeping the worst-case floor explicit.
 normal=free-(cost*5+5)//6-expected
 return normal>=RAM_TARGET and remaining>=RAM_TARGET-RAM_MARGIN,remaining,growth

def memory_mib(value):
 hit=re.match(r'^\s*(\d+(?:\.\d+)?)\s*(GiB|MiB|KiB|GB|MB|kB|KB|B)\s*/',value)
 if not hit:return 0
 scale={'GiB':1024,'MiB':1,'KiB':1/1024,'B':1/1048576,
        'GB':10**9/1048576,'MB':10**6/1048576,'kB':1000/1048576,'KB':1000/1048576}[hit[2]]
 return int(float(hit[1])*scale)


def memory_samples(raw):
 values={}
 for row in raw.splitlines():
  hit=re.match(r'^(opscheck-[0-9a-f]{14})-(?:js|php|pg|fixture\d+)\s+(.+)',row)
  if hit:values[hit[1]]=values.get(hit[1],0)+memory_mib(hit[2])
 return values


def shell_containers():
 # Read the fixed local engine only. Neither names nor CLI arguments are
 # supplied by the submitting shell. Discard the names after matching.
 usage={}
 for line in dc('stats','--no-stream','--format','{{.Name}} {{.MemUsage}}',timeout=6).splitlines():
  name,_,value=line.partition(' ')
  if not name or name.startswith('opscheck-'):continue
  used=memory_mib(value)
  if used:usage[hashlib.sha256(name.encode()).hexdigest()[:32]]=used
 return usage


def parse_priority(value):
 if not isinstance(value,str) or not re.fullmatch(r'100|[1-9]?[0-9]',value):
  raise SystemExit('Use an integer priority between 0 and 100.')
 return int(value)


def ticket_info(path):
 # Immutable source ticket and a tiny optional sidecar. Reprioritizing
 # cannot recreate a consumed request, change the enqueue time or move a lease.
 if path.resolve()!=path or path.stat().st_size>4096:raise ValueError('Invalid ticket')
 job=json.loads(path.read_bytes())
 rank=job.get('priority',50)
 override=path.with_suffix('.priority')
 try:
  if override.resolve()==override and override.stat().st_size<=3:
   value=override.read_text()
   if re.fullmatch(r'100|[1-9]?[0-9]',value):rank=int(value)
 except FileNotFoundError:pass
 if type(rank)!=int or not 0<=rank<=100:raise ValueError('Invalid priority')
 return job,rank


def reprioritize(key,value):
 rank=parse_priority(value)
 if re.fullmatch('[a-f0-9]{32}',key):path=state/'slots'/(key+'.wait')
 elif re.fullmatch('[a-f0-9]{16}',key):path=state/(key+'.request')
 else:raise SystemExit('Expected the full queued job ID.')
 if not path.is_file() or path.resolve()!=path:raise SystemExit('Only queued jobs can change priority.')
 marker=path.with_suffix('.priority')
 tmp=path.with_suffix('.'+secrets.token_hex(8)+'.tmp')
 try:
  with tmp.open('x') as f:f.write(str(rank))
  os.replace(tmp,marker)
  if not path.is_file():
   marker.unlink(missing_ok=True)
   raise SystemExit('Job has already left the queue.')
 finally:tmp.unlink(missing_ok=True)
 print(key,'priority='+str(rank))


def queue_rows():
 import local_slots
 history=local_slots.load_peaks(state)
 rows=[]
 for folder,pattern in [(state,'*.request'),(state/'slots','*.wait')]:
  if folder.resolve()!=folder:continue
  for path in folder.glob(pattern):
   if not re.fullmatch('[a-f0-9]{16}|[a-f0-9]{32}',path.stem):continue
   try:
    info,rank=ticket_info(path)
    label=info.get('label','shell') if path.suffix=='.wait' else info['project']
    details=[label,info.get('suite',info.get('size','-')),info.get('commit','-')[:10],
             'session='+info.get('sourceSession','-')]
    if path.suffix=='.wait' and info.get('size') in local_slots.COSTS:
     cost,hits=local_slots.forecast(info,history)
     details+=['estimateMiB='+str(cost),'successes='+str(hits)]
    elif path.suffix=='.request' and valid(info):
     details.append('estimateMiB='+str(MemoryPlan().predict(info)))
    details.append('hint='+info.get('sizeHint','normal'))
    safe=' '.join(re.sub(r'[^a-zA-Z0-9_.=-]','_',s)[:72] for s in details)
    rows.append((-rank,path.stat().st_mtime,path.stem,safe))
   except (OSError,ValueError,TypeError,KeyError):continue
 return sorted(rows)


def manage_queue(action,args):
 if '--host' in args:
  i=args.index('--host')
  if i+2!=len(args):raise SystemExit('Expected one registered SSH alias.')
  host=args[i+1];args=args[:i]
  if host=='local' or host not in json.loads((base/'hosts.json').read_bytes())['hosts']:
   raise SystemExit('Unknown worker host.')
  if action=='priority':
   if len(args)!=2 or not re.fullmatch('[a-f0-9]{16}',args[0]):raise SystemExit('Expected a remote job ID and priority.')
   parse_priority(args[1])
  elif args:raise SystemExit('Unexpected queue arguments.')
  print(get(ssh(host,action,*args),timeout=15))
 elif action=='priority':
  if len(args)!=2:raise SystemExit('Use priority JOBID NUMBER.')
  reprioritize(*args)
 else:
  if args:raise SystemExit('Unexpected queue arguments.')
  rows=queue_rows()
  for neg,stamp,key,details in rows:
   print(key,'priority='+str(-neg),details,'wait='+str(max(0,int(time.time()-stamp)))+'s')
  if not rows:print('Queue empty.')


class MemoryPlan:
 # Local shell tickets and the most recent (forecast, resident) samples.
 native=()
 native_samples=()
 def __init__(self):
  self.sampled=-100;self.samples={};self.wait=None
  self.offers={};self.floor=0
 def predict(self,j):
  return self.budgets(j)[j.get('sizeHint','normal')]
 def budgets(self,j):
  recent=[]
  # One file per project/suite, stored privately outside the portable kit.
  path=self.history(j)
  try:recent=json.loads(path.read_text())
  except (ValueError,OSError):pass
  if not isinstance(recent,list):recent=[]
  cost=estimate(projects[j['project']],j['suite'],recent)
  small=cost
  if not recent and not j['suite'].startswith('docker-'):small=max(384,(cost*3+3)//4)
  return dict(normal=cost,small=min(cost,small),large=max(cost,min(5120,(cost*5+3)//4)))
 def history(self,j):
  # The VPS advertises one cost for all file targets of a given runtime.
  suite=peer.suite_key(j['suite'])
  key=hashlib.sha256((j['project']+'/'+suite).encode()).hexdigest()[:20]
  return state/('ram-'+key+'.json')
 def refresh(self,active,force=False):
  if not active:
   self.samples={};self.sampled=-100;return
  now=time.monotonic()
  interval=10 if any(item['suite']=='lint' for item in active) else 30
  if not force and now-self.sampled<interval:return
  try:
   values=memory_samples(dc('stats','--no-stream','--format','{{.Name}} {{.MemUsage}}',timeout=10))
  except Exception:values={}
  self.sampled=now;self.samples=values
  for item in active:
   current=values.get(item['name'],0)
   item['used']=current
   if current>=32:item['readings']=item.get('readings',0)+1
   item['peak']=max(current,item['peak'])
 def record(self,item):
  if not item['peak']:return
  try:
   path=self.history(item)
   result=json.loads((state/item['id']/'result.json').read_text())
   recent=json.loads(path.read_text()) if path.exists() else []
   # Incomplete checks may raise estimates but cannot lower them.
   if not isinstance(recent,list):recent=[]
   outcome=sample_outcome(result) if item.get('readings',1)>0 else False
   recent.append([item['peak'],outcome])
   tmp=path.with_suffix('.tmp');tmp.write_text(json.dumps(recent[-6:]));os.replace(tmp,path)
  except (OSError,ValueError,KeyError):pass
 def start(self,j,name):
  return dict(id=j['id'],project=j['project'],suite=j['suite'],name=name,
              estimate=self.predict(j),used=0,peak=0,readings=0)
 def running(self,active,unknown):
  if self.native:
   import local_slots
   self.native_samples=local_slots.reservations(self.native)
  else:self.native_samples=[]
  return [(max(x['estimate'],x['peak']),x['used']) for x in active]+[(4096,0)]*unknown+self.native_samples
 def capacity(self,host,active,unknown=0):
  free=host
  if self.wait and time.time()-self.wait['at']<40:
   free=min(host,self.wait['dockerMiB'])
  return admissible(free,self.running(active,unknown))
 def choose(self,pending,queue,busy,free,now,hosts=(),light_slot=False,engine_ready=True,extra_slot=False):
  # One order across shell tickets, local archives and current SSH offers.
  # The highest ranked aged request retains the old capacity protection.
  options=[]
  if not engine_ready:queue,hosts=(),()
  for stamp,path,cost in pending:
   if len(self.native)>=2:
    headroom=(light_slot and cost<=1536 and free>=cost+512) or (extra_slot and free>=cost+768)
    if len(self.native)>2 or not headroom:continue
   try:_,rank=ticket_info(path)
   except (OSError,ValueError,TypeError,AttributeError):continue
   options.append((rank,stamp,path,cost))
  for path in queue:
   try:
    job,rank=ticket_info(path)
    if not valid(job) or job.get('host')!='local':continue
    options.append((rank,path.stat().st_mtime,path,self.predict(job)))
   except (OSError,ValueError,TypeError,AttributeError):continue
  for host in hosts:
   at,offers=self.offers.get(host,(0,()))
   if 0<=now-at<55:
    for rank,cost,age in offers:
     options.append((rank,at-age,host,cost))
  for rank,stamp,target,cost in sorted(options,key=lambda row:(-row[0],row[1],str(row[2]))):
   if cost<=free or (busy and now-stamp>=AGE_SECONDS):
    return rank,stamp,target,cost
  return None
 def local_candidate(self,queue,free):
  # Recheck the selected request against a fresh memory sample.
  for path in queue:
   job=json.loads(path.read_text())
   if not valid(job) or job.get('host')!='local':raise ValueError('Invalid local request')
   if self.predict(job)<=free:return path,job
  return None,None
 def can_start(self,j,active,unknown=0):
  self.refresh(active,force=True)
  cost=self.predict(j)
  vm=dockmem()
  # Re-sample after slow Docker probes, including if a child has exited.
  running=self.running(active,unknown)
  host=mem()
  ok,remaining,growth=fit(host,vm,cost,running)
  self.wait=None if ok else {'job':j['id'],'estimateMiB':cost,'growthMiB':growth,
       'projectedMiB':remaining,'hostMiB':host,'dockerMiB':vm,'at':int(time.time())}
  return ok

# Vitest and Jest print a summary per package. Accept plain output and
# pnpm/Turbo package prefixes. Only numeric fields cross the worker boundary.
_TEST_PREFIX=r'^(?:[\w@./-]+(?: [\w./-]+|:[\w.-]+)?:[ \t]+)?'
_TEST_ROW=re.compile(_TEST_PREFIX+r'Tests[ \t]*:?[ \t]+(?=\d{1,9}\s)')
_TEST_FIELD=re.compile(r'(?:^|[,|]\s*)([0-9]{1,9})\s+(passed|failed|skipped|todo)\b')
_NODE_ROW=re.compile(_TEST_PREFIX+r'(?:ℹ|#) (pass|fail|skipped|todo) ([0-9]{1,9})\b')
_NODE_STATUS={'pass':'passed','fail':'failed','skipped':'skipped','todo':'todo'}

def test_totals(lines):
 totals={}
 active=True
 for raw in lines:
  line=failure_report.ANSI.sub('',raw).strip()
  if failure_report.MARK.fullmatch(line):
   stage=line[4:-4]
   active=stage in failure_report.TEST_PHASES or stage.endswith(('-test','-tests')) or stage.startswith(('plugins/','tools/'))
   continue
  if not active:continue
  row=_TEST_ROW.match(line)
  if row:
   for count,status in _TEST_FIELD.findall(line[row.end():]):
    totals[status]=totals.get(status,0)+int(count)
  else:
   node=_NODE_ROW.match(line)
   if node:
    status=_NODE_STATUS[node[1]]
    totals[status]=totals.get(status,0)+int(node[2])
 return totals

def summary_lines(stream):
 # Large individual output records cannot be summaries. Discard the whole
 # record, including continuations that might resemble a second summary.
 while raw:=stream.readline(16384):
  if len(raw)==16384 and not raw.endswith(b'\n'):
   while raw and not raw.endswith(b'\n'):raw=stream.readline(16384)
   continue
  if any(token in raw for token in (b'Tests',b'--- ',b'# ',b'\xe2\x84\xb9')):
   yield raw.decode('utf8','replace')

def log_diagnostics(path,stage,failed,hint):
 with path.open('rb') as stream:
  totals=test_totals(summary_lines(stream))
  # Bound detailed failure context separately from whole-job test counts.
  stream.seek(max(0,stream.tell()-65536))
  data=stream.read(65536).decode('utf8','replace')
 if failed:data=data.rsplit('\n--- '+stage+' ---\n',1)[-1]
 return diagnostics(data,failed,totals,hint)

def diagnostics(data,failed=False,totals=None,hint=''):
 # Emit counts and source locations only. Do not relay assertion values or raw output.
 if totals is None:totals=test_totals(data.splitlines())
 info=[tag+'='+str(totals[tag]) for tag in ('passed','failed','skipped','todo') if tag in totals]
 if hint:return ', '+', '.join(info+[hint])
 data=re.sub(r'\x1b\[[0-9;]*m','',data)
 reports=re.findall(r'(?im)^(No|\d+) layout problems? in (\d+) screenshots?',data)
 if reports:
  errors,shots=reports[-1]
  info.extend(['layout-issues='+('0' if errors.lower()=='no' else errors),'screenshots='+shots])
 if failed:
  for page,width in list(dict.fromkeys(re.findall(r'(?m)^FAIL ([a-zA-Z0-9_-]{1,80}) at ([0-9]{2,5})px:',data)))[:3]:
   info.append(page+' at '+width+'px')
 tasks=re.findall(r'Tasks:\s+(\d+) successful, (\d+) total',data)
 if tasks:info.append('tasks='+'/'.join(tasks[-1]))
 paths=re.findall(r'(?m)(?:❯ |^FAIL[ \t]+|^|/tmp/project/)([a-zA-Z0-9_./-]{1,100}\.(?:[cm]?[jt]sx?|php))[:(](\d{1,7})',data)
 for path,line in (dict.fromkeys(paths) if failed else []):
  if len(info)>=9:break
  if not path.startswith(('/','node_modules/')) and '..' not in path:info.append(path+':'+line)
 return (', '+', '.join(info))[:575] if info else ''
def grab(j,archive):
 if j['host']=='local':
  src=projects[j['project']]['path']
  args=['git','-C',src,'archive','--format=tar',j['commit']]
 else:args=ssh(j['host'],'_archive',j['id'],j['lease'])
 with archive.open('wb') as f:
  proc=sp.Popen(args,stdin=sp.DEVNULL,stdout=sp.PIPE,stderr=sp.DEVNULL,creationflags=getattr(sp,'CREATE_NO_WINDOW',0))
  timer=threading.Timer(180,proc.kill);timer.start()
  try:
   for part in iter(lambda:proc.stdout.read(131072),b''):
    f.write(part)
    if f.tell()>536870912:raise ValueError('Oversize archive')
   if proc.wait()!=0:raise ValueError('Archive transfer failed')
  finally:
   timer.cancel()
   if proc.poll() is None:proc.kill()
 with archive.open('rb') as f:
  if get(['git','get-tar-commit-id'],input=f.read(1024))!=j['commit']:raise ValueError('Different commit')
 # Never unpack on Windows. Reject live secrets and nonportable paths.
 with tarfile.open(archive,'r:') as tf:
  for item in tf:
   parts=item.name.split('/')
   if item.name.startswith('/') or '..' in parts or '\\' in item.name or '.git' in parts:raise ValueError('Unsafe source path')
   if parts[-1] in ['.env','.env.e2e','.env.production','.env.local','gh-token.txt','id_rsa','deploy_key','auth.json'] and not any('fixture' in x for x in parts):raise ValueError('Secret filename in archive')
# A slow monorepo may stay productive for hours. A silent Docker client
# alone is insufficient evidence of a stall.
SLOW_STAGES={'unit','test','check','build','layout','targeted-tests','vitest','php','typecheck'}
class FailFast(Exception):
 pass

class CheckLimit(Exception):
 def __init__(self,reason,limit,quiet):
  self.reason=reason;self.limit=int(limit);self.quiet=int(quiet)
  super().__init__(reason)

class Watch:
 def __init__(self,now,size,limit,ceiling=None):
  self.ceiling=limit if ceiling is None else max(limit,ceiling)
  self.previous=None
  self.start=self.last=now;self.size=size;self.limit=limit;self.idle=0;self.probe=0
 def tick(self,now,size,cpu):
  elapsed=int(now-self.start)
  if size!=self.size:
   if size>self.size:self.previous=self.last
   else:self.previous=None
   self.size=size;self.last=now;self.idle=0
  quiet=int(now-self.last)
  if elapsed>=self.limit:
   # Require continued output, not merely a busy CPU or a single late write.
   if (elapsed>=self.ceiling or self.previous is None or now-self.previous>900
       or self.previous<=self.start):
    raise CheckLimit('time_limit',self.limit,quiet)
   self.limit=min(self.ceiling,self.limit+900)
  if quiet>=900 and now-self.probe>=30:
   self.probe=now
   percent=cpu()
   self.idle=self.idle+1 if percent is not None and 0<=percent<1 else 0
   if self.idle>=3:raise CheckLimit('idle_timeout',900,quiet)
  return elapsed,quiet

def describe_error(err):
 if isinstance(err,FailFast):return 'reason=fail_fast'
 if isinstance(err,CheckLimit):return f'reason={err.reason}, limit_s={err.limit}, quiet_s={err.quiet}'
 if isinstance(err,sp.TimeoutExpired):return 'reason=tool_timeout, limit_s='+str(int(err.timeout))
 if isinstance(err,sp.CalledProcessError):
  why={137:'killed_137',143:'terminated_143',125:'container_error'}.get(err.returncode,'exit_'+str(err.returncode))
  return 'reason='+why
 return 'reason='+re.sub('[^a-zA-Z0-9_-]','',type(err).__name__)[:32]

def marker_for(folder,name):
 return 'dev.claude-checks.job='+folder.name+'-'+name

class CpuPlan:
 """Adjust only the primary test container. Admission and test fan-out stay independent."""
 def __init__(self):
  self.next=0;self.sample=None;self.applied={}
 def utilization(self,cores):
  if os.name!='nt':return os.getloadavg()[0]/cores
  idle,kernel,user=(ctypes.c_ulonglong() for _ in range(3))
  if not ctypes.windll.kernel32.GetSystemTimes(ctypes.byref(idle),ctypes.byref(kernel),ctypes.byref(user)):
   raise OSError('CPU counters unavailable')
  old=self.sample
  self.sample=(idle.value,kernel.value+user.value)
  if old is None or self.sample[1]<=old[1]:return None
  return 1-(idle.value-old[0])/(self.sample[1]-old[1])
 @staticmethod
 def quota(cores,busy,free,count,prior):
  reserve=2 if cores>=6 else 1
  if count*2>cores-reserve or free<RAM_TARGET or (busy is not None and busy>=.85):return 1
  if busy is not None and busy<.70 and free>=RAM_TARGET+512:return 2
  return prior
 def refresh(self,entries,free,unknown=0,engine_cores=None):
  now=time.monotonic()
  if now<self.next:return
  self.next=now+25
  entries=list(entries)
  if not entries:
   self.applied.clear();self.sample=None;return
  try:
   host=len(os.sched_getaffinity(0)) if hasattr(os,'sched_getaffinity') else os.cpu_count() or 1
   busy=self.utilization(host)
   if engine_cores is not None:engine=engine_cores
   elif P(docker[0]).name=='podman':
    engine=int(json.loads(dc('info','--format','json',timeout=5))['host']['cpus'])
   else:engine=int(dc('info','--format','{{.NCPU}}',timeout=5))
   cores=min(host,engine)
   if stage_busy():free=0
  except Exception:
   cores,busy=1,1
  seen={}
  for item in entries:
   if item.get('suite')=='layout' or item.get('suite','').startswith('docker-'):continue
   name=item['name'];key=item['id']
   if not re.fullmatch('opscheck-[a-f0-9]{14}',name) or not re.fullmatch('[a-f0-9]{16}',key):continue
   try:
    # Address the immutable ID after matching both the private job label and exact name.
    cid=dc('ps','--no-trunc','--filter','label='+marker_for(state/key,name),
           '--filter','name=^/?'+name+'-js$','--format','{{.ID}}',timeout=5)
    if not re.fullmatch('[0-9a-f]{64}',cid):
     item.pop('cpus',None);continue
    prior=self.applied.get(cid)
    target=self.quota(cores,busy,free,len(entries)+unknown,prior)
    if target is None:continue
    if prior!=target:
     dc('update','--cpus='+str(target),cid,timeout=6)
     log(key+' test CPU quota='+str(target))
    seen[cid]=target;item['cpus']=target
   except Exception:
    item.pop('cpus',None)
  self.applied=seen

def release_owned(folder):
 """Retryable Windows Docker cleanup, scoped to a single recorded job."""
 marker=folder/'cleanup.json'
 if not marker.exists():return True
 try:
  if (not re.fullmatch('[0-9a-f]{16}',folder.name) or folder.resolve()!=folder
      or folder.parent!=state or marker.is_symlink()):return False
  data=json.loads(marker.read_text())
  name=data['name']
  if not re.fullmatch('opscheck-[a-f0-9]{14}',name):return False
  archive=folder/'input.tar'
  if archive.is_symlink() or archive.resolve()!=archive:return False
  archive.unlink(missing_ok=True)
  label='label='+marker_for(folder,name)
  fixtures=data.get('fixtures') is True
  for attempt in range(3):
   try:
    names=dc('ps','-a','--filter',label,'--format','{{.Names}}',timeout=12).splitlines()
    nets=dc('network','ls','--filter',label,'--format','{{.Name}}',timeout=12).splitlines()
    volumes=dc('volume','ls','--filter',label,'--format','{{.Name}}',timeout=12).splitlines() if fixtures else []
    if not names and not nets and not volumes:
     marker.unlink()
     return True
    if attempt==2:break
    allowed=[name+'-js',name+'-php',name+'-pg']
    if fixtures:allowed.extend(name+'-fixture'+str(i) for i in range(1,13))
    if any(n not in allowed for n in names) or any(n!=name+'-db' for n in nets) or any(v!=name+'-data' for v in volumes):return False
    if names:dc('rm','-f','-v',*names,timeout=25)
    if nets:dc('network','rm',*nets,timeout=20)
    if volumes:dc('volume','rm',*volumes,timeout=20)
   except (sp.SubprocessError,OSError):pass
   time.sleep(1)
 except (OSError,ValueError,TypeError,KeyError):pass
 return False

def replay_result(j,folder):
 # A saved result needs neither another test slot nor Docker.
 if folder.resolve()!=folder or folder.parent!=state:raise ValueError('Unexpected state link')
 path=folder/'result.json'
 if not path.is_file():return False
 if path.is_symlink():raise ValueError('Unexpected result link')
 prior=json.loads(path.read_text())
 if any(prior[k]!=j[k] for k in ['host','project','suite','commit','id']):raise ValueError('Conflicting job id')
 result={k:prior[k] for k in ['commit','status','summary']}
 if result['status'] in ('failed','error'):
  stage=re.match(r'stage=([\w/-]+)',result['summary'])
  if stage:
   rows=failure_report.for_peer(failure_report.extract(folder/'checks.log',stage[1]),j)
   if rows:result['diagnostics']=rows
 reply=rpc(j,'_result',input=json.dumps(result).encode(),timeout=14)
 if reply not in ('saved','stale') and isinstance(reply,str):raise ValueError('Unknown result response')
 (folder/'report.pending').unlink(missing_ok=True)
 log(j['id']+(' stale lease discarded' if reply=='stale' else ' delivered saved report'))
 return True

def prepare_retry(j,folder):
 # Do not lose the marker's original name, which is needed to verify ownership.
 if folder.resolve()!=folder or folder.parent!=state or folder.name!=j['id']:raise ValueError('Unexpected retry path')
 if not release_owned(folder) or (folder/'input.tar').exists():
  log(j['id']+' waiting for previous cleanup')
  rpc(j,'_release')
  return False
 folder.rename(state/(j['id']+'.partial-'+secrets.token_hex(4)))
 return True

def housekeeping(active,folders=None):
 # Only completed raw logs expire. Preserve result receipts for delivery/replay.
 for folder in (state.iterdir() if folders is None else folders):
  if (not re.fullmatch(r'[0-9a-f]{16}(?:\.partial-[0-9a-f]{8})?',folder.name) or folder.name in active
      or folder.resolve()!=folder or not folder.is_dir()):continue
  try:
   if '.partial-' in folder.name:
    out=folder/'checks.log'
    if out.is_file() and out.resolve()==out and time.time()-out.stat().st_mtime>7*86400:out.unlink()
    continue
   if (folder/'cleanup.json').is_file() and not release_owned(folder):
    log(folder.name+' cleanup pending')
   result=folder/'result.json'
   if not result.is_file() or result.is_symlink():continue
   expiry=86400*(1 if json.loads(result.read_text())['status']=='passed' else 7)
   out=folder/'checks.log'
   if time.time()-result.stat().st_mtime>expiry and out.is_file() and not out.is_symlink() and out.resolve()==out:
    out.unlink()
  except (KeyError,ValueError,OSError):pass

# A real flush of the working filesystem, for registered test fixtures that
# shell out to bare sync. Never install this into the shared dependency layer.
SCOPED_SYNC = """set -e
test -x /usr/bin/sync
sync_dir=$(mktemp -d /tmp/runner/sync.XXXXXXXX)
cat > "$sync_dir/sync" <<'WORKER_SYNC'
#!/bin/sh
if [ "$#" -eq 0 ]; then exec /usr/bin/sync -f .; fi
exec /usr/bin/sync "$@"
WORKER_SYNC
chmod 700 "$sync_dir/sync"
export PATH="$sync_dir:$PATH"
echo "worker: bare sync restricted to the test filesystem"
"""

def unit_command(config,command):
 return (SCOPED_SYNC if config.get('scopeTestSync') is True else '')+command

def blocked_tasks(name):
 # Never request command lines or environment data. Diagnostics are optional.
 try:rows=dc('top',name,'-eo','pid,state,comm,wchan:48',timeout=5).splitlines()
 except (sp.SubprocessError,OSError):return []
 result=[]
 for line in rows:
  fields=line.split()
  if len(fields)!=4 or not fields[0].isdigit() or fields[1]!='D':continue
  channel=fields[3] if re.fullmatch('[a-zA-Z0-9_]{1,48}',fields[3]) else 'unknown'
  marker='WorkerWait '+fields[2]+' '+channel
  if not failure_report.TIMEOUT_WAIT.fullmatch(marker):marker='WorkerWait other '+channel
  if marker not in result:result.append(marker)
  if len(result)==2:break
 return result

class Job:
 def __init__(self,j):
  self.j=j;self.name='opscheck-'+secrets.token_hex(7);self.net=self.name+'-db';self.network=False
  self.containers=[];self.stage='source';self.status='passed';self.killed=False
  self.folder=state/j['id'];self.folder.mkdir(exist_ok=True)
  self.out=self.folder/'checks.log'
  self.managed=P(docker[0]).name in ('docker.exe','docker')
  self.label=marker_for(self.folder,self.name)
  self.clock=time.monotonic();self.lastbeat=None;self.lastlocal=None;self.laststage=None
  self.alert=None;self.alert_sent=False;self.retry_alert=0
 def send_alert(self):
  if self.j['host']=='local':return True
  return rpc(self.j,'_alert',input=json.dumps(self.alert).encode(),timeout=8)=='saved'
 def inspect_output(self,reader):
  if self.alert_sent:return
  if self.alert is None:
   try:detail=reader.scan(self.out)
   except OSError:return
   if not detail:return
   self.alert={'stage':self.stage,'detail':detail}
   if self.j.get('failFast'):raise FailFast()
  if time.monotonic()<self.retry_alert:return
  self.retry_alert=time.monotonic()+30
  try:
   self.alert_sent=self.send_alert()
   if self.alert_sent:log(self.j['id']+' first failure reported')
  except (sp.SubprocessError,OSError,ValueError):
   log(self.j['id']+' early alert deferred')
 def cpu(self,name):
  try:
   raw=dc('stats','--no-stream','--format','{{.CPUPerc}}',name,timeout=8)
   return float(raw.strip().removesuffix('%'))
  except Exception:return None
 def progress(self,elapsed,quiet):
  now=time.monotonic()
  update={'stage':self.stage,'elapsed':elapsed,'quiet':quiet}
  if self.lastlocal is None or self.laststage!=self.stage or now-self.lastlocal>=30:
   self.lastlocal=now;self.laststage=self.stage
   try:
    path=self.folder/'progress.json';tmp=path.with_suffix('.tmp')
    snapshot=dict(update,time=int(time.time()))
    if self.alert:snapshot['alert']=self.alert
    tmp.write_text(json.dumps(snapshot));os.replace(tmp,path)
   except OSError:pass
  if self.j['host']=='local' or self.lastbeat is not None and now-self.lastbeat<90:return
  self.lastbeat=now
  try:rpc(self.j,'_heartbeat',input=json.dumps(update).encode(),timeout=9)
  except Exception:log(self.j['id']+' progress unavailable')
 def cmd(self,name,phase,line,timeout=None):
  self.stage=phase
  if self.killed:raise RuntimeError()
  limit=timeout or (10800 if phase in SLOW_STAGES else 1800)
  # Leave time for cleanup before the disposable container's lifetime ends.
  budget=24600 if self.managed else 13800
  remaining=int(budget-(time.monotonic()-self.clock))
  if remaining<=0:raise CheckLimit('job_limit',budget,0)
  # Explicit shorter limits and on-VPS Podman limits stay fixed.
  ceiling=min(21600,remaining) if self.managed and timeout is None and phase in SLOW_STAGES else None
  limit=min(limit,remaining)
  with self.out.open('ab') as f:
   f.write(('\n--- '+phase+' ---\n').encode());f.flush()
   guard=Watch(time.monotonic(),self.out.stat().st_size,limit,ceiling)
   reader=failure_report.FirstFailure(guard.size) if phase in failure_report.TEST_PHASES else None
   proc=sp.Popen(docker+['exec','-w','/tmp/project',name,'sh','-ec',line],stdout=f,stderr=sp.STDOUT,creationflags=getattr(sp,'CREATE_NO_WINDOW',0))
   try:
    while True:
     try:
      code=proc.wait(timeout=3 if reader and self.j.get('failFast') else 10)
      break
     except sp.TimeoutExpired:
      before=guard.limit
      elapsed,quiet=guard.tick(time.monotonic(),self.out.stat().st_size,lambda:self.cpu(name))
      if guard.limit!=before:log(self.j['id']+' progressing '+phase+' extended limit_s='+str(guard.limit))
      if reader:self.inspect_output(reader)
      self.progress(elapsed,quiet)
   except CheckLimit:
    for marker in blocked_tasks(name):
     f.write(('\n'+marker+'\n').encode())
    raise
   finally:
    if proc.poll() is None:
     proc.kill()
     proc.wait(timeout=10)
  if code:raise sp.CalledProcessError(code,phase)
 def clean(self):
  if self.managed:return release_owned(self.folder)
  for n in self.containers[::-1]:
   try:dc('rm','-f','-v',n,timeout=25)
   except Exception:pass
  if self.network:
   try:dc('network','rm',self.net)
   except Exception:pass
 def container(self,archive,php):
  n=self.name+('-php' if php else '-js')
  env=['HOME=/tmp/runner','CI=1','GOMAXPROCS=1','VITEST_MAX_WORKERS=1','TURBO_CONCURRENCY=1','TURBO_TELEMETRY_DISABLED=1','ASTRO_TELEMETRY_DISABLED=1','RAYON_NUM_THREADS=1','NODE_OPTIONS=--max-old-space-size=4096','npm_config_audit=false','npm_config_fund=false','npm_config_update_notifier=false','GIT_TERMINAL_PROMPT=0','PATH=/tmp/tools/bin:/usr/local/bin:/usr/bin:/bin']
  if php:env+=['DB_HOST=testdb','DB_PORT=5432','DB_CONNECTION=pgsql','DB_DATABASE=app_test','DB_USERNAME=appuser','DB_PASSWORD=fixture','APP_ENV=testing','COMPOSER_HOME=/tmp/runner/.composer']
  self.stage='container'
  self.containers.append(n)
  cfg=projects[self.j['project']]
  image=cfg['phpImage'] if php else 'node:24-bookworm'
  extra=[]
  if self.j['suite']=='layout':
   opt=layout_settings(cfg)
   if opt is None or php:raise ValueError('Layout not enabled')
   image='claude-dev-layout:node24'
   extra=['--pull=never','--shm-size=512m']
   if 'browserEnv' in opt:env.append(opt['browserEnv']+'=/usr/bin/chromium')
   if 'tmpEnv' in opt:env.append(opt['tmpEnv']+'=/tmp/layout-output')
  fixtures=self.j['suite'].startswith('docker-')
  if fixtures:
   volume=self.name+'-data'
   dc('volume','create','--label',self.label,volume)
   if dc('volume','ls','--filter','label='+self.label,'--format','{{.Name}}')!=volume:raise ValueError('Unowned fixture volume')
   extra=['--mount','type=volume,src='+volume+',dst=/fixtures,volume-nocopy']
  memory='2g' if fixtures else '5g'
  dc('run','-d','--name',n,'--label',self.label,'--init','--cpus=1','--memory='+memory,'--memory-swap='+memory,'--pids-limit=240','--security-opt=no-new-privileges','--cap-drop=ALL','--user','1000:1000','--network=bridge','--entrypoint','sh',*extra,*[v for s in env for v in ('-e',s)],image,'-ec','mkdir -p /tmp/runner /tmp/project; exec sleep 25200')
  if fixtures:dc('exec','-u','0',n,'chmod','1777','/fixtures')
  dc('cp',str(archive),n+':/tmp/input.tar',timeout=120)
  python_fixture=fixtures and self.docker_profile['argv'][0]=='python3'
  self.cmd(n,'unpack','tar --no-same-owner --no-same-permissions -xf /tmp/input.tar'+('' if python_fixture else '; test -f package.json'))
  return n
 def offline(self,n):
  dc('network','disconnect','bridge',n)
 def node(self,a,ready=None,requested=None):
  n=ready[0] if ready else self.container(a,False)
  c=lambda p,s:self.cmd(n,p,s)
  config=projects[self.j['project']];project=config.get('profile','npm');suite=requested or self.j['suite']
  if project=='auto':
   if ready:project=ready[1]
   elif not (suite.startswith('docker-') and self.docker_profile['argv'][0]=='python3'):
    import auto_runtime
    project=auto_runtime.detect(a,suite,'npm','node').manager
  if suite.startswith('docker-') and self.docker_profile['argv'][0]=='python3':
   import docker_jobs
   self.offline(n)
   docker_jobs.execute(self,n,docker,dc)
   return
  pn=project not in ['npm','fullstack','backend','editor']
  if not ready and pn:
   c('dependencies','npm install -g --prefix /tmp/tools --ignore-scripts pnpm@10.29.1 && pnpm install --frozen-lockfile --ignore-scripts --ignore-pnpmfile --child-concurrency=1 --network-concurrency=4 --reporter=append-only')
  elif not ready:
   c('dependencies','npm ci --ignore-scripts --no-audit --no-fund'+(' --legacy-peer-deps' if project=='backend' else ''))
   if project=='fullstack' and suite in ['js','check','test']:
    c('desktop-deps','cd plugins/claude-desktop && npm ci --ignore-scripts')
  if not ready:self.offline(n)
  if suite.startswith('docker-'):
   import docker_jobs
   docker_jobs.execute(self,n,docker,dc)
   return
  if suite=='lint':
   if project=='modular':c('generate','node scripts/modules.mjs generate')
   c('lint',lint_command(pn))
   return
  if suite=='layout':
   if project=='modular':c('generate','node scripts/modules.mjs generate')
   c('layout',layout_command(config,pn))
   return
  if project in ['npm','pnpm']:
   pm='pnpm' if pn else 'npm'
   if suite=='check':
    c('check',pm+' run check')
   else:c(suite,pm+' run '+suite)
   return
  if project=='editor':
   c('syntax','npm run check')
   if suite!='build':c('unit','node --test --test-concurrency=1')
   return
  if project=='fullstack':
   if suite in ['typecheck','check']:c('typecheck','npm run typecheck')
   if suite in ['test','check','js']:
    c('vitest','npm run test:js -- --maxWorkers=1 --no-file-parallelism')
    for d in ['plugins/claude-desktop','tools/lead-review-runner']:
     c(d,'cd '+d+' && node --test --test-concurrency=1 test/*.test.mjs')
   if suite in ['build','check']:c('build','npm run build')
   return
  if project=='backend':
   if suite in ['typecheck','check']:c('typecheck','node_modules/.bin/tsc --noEmit -p tsconfig.build.json')
   if suite in ['test','check']:
    if dc('exec',n,'sh','-c','find /tmp/project/src -name "*.spec.ts" -print -quit'):c('unit','npm test -- --runInBand')
    else:
     self.status='no-tests'
     if suite=='test':c('typecheck','node_modules/.bin/tsc --noEmit -p tsconfig.build.json')
   if suite in ['build','check']:c('build','npm run build')
   return
  if project=='modular':c('generate','node scripts/modules.mjs generate')
  if suite=='incident':
   if project!='monorepo':raise ValueError()
   check,tests=config['incident']
   c('typecheck',check)
   c('targeted-tests',tests)
   return
  if suite=='check' and project!='static-site':c('lint',lint_command(pn))
  if suite in ['check','typecheck'] and project!='static-site':
   c('typecheck','pnpm typecheck' if project=='templates' else 'pnpm -r --workspace-concurrency=1 --if-present run typecheck')
  if suite in ['check','test']:
   tests='pnpm test' if project=='templates' else 'pnpm -r --workspace-concurrency=1 --if-present run test'
   c('unit',unit_command(config,tests+' --maxWorkers=1 --no-file-parallelism'))
   if project in ['scripts']:c('scripts','node --test --test-concurrency=1 scripts/*.test.mjs')
   if project=='templates':c('validate','pnpm validate')
  if suite=='build' or (suite=='check' and project=='static-site'):
   if project=='templates':c('validate','pnpm validate')
   elif project in ['modular','monorepo']:c('build','pnpm exec turbo run build --concurrency=1')
   elif dc('exec',n,'sh','-c','cd /tmp/project; grep -l \'"build":\' packages/*/package.json sites/*/package.json 2>/dev/null || true'):
    c('build','pnpm -r --workspace-concurrency=1 --if-present run build')
   else:c('typecheck','pnpm -r --workspace-concurrency=1 --if-present run typecheck')
 def php(self,a):
  n=self.container(a,True)
  self.cmd(n,'composer','composer install --no-interaction --no-scripts --no-plugins --prefer-dist --no-progress')
  dc('network','disconnect','bridge',n)
  dc('network','create','--internal','--label',self.label,self.net);self.network=True
  dc('network','connect',self.net,n)
  db=self.name+'-pg';self.containers.append(db)
  self.stage='postgres'
  dc('run','-d','--name',db,'--label',self.label,'--network',self.net,'--network-alias','testdb','--memory=768m','--cpus=1','--pids-limit=100','-e','POSTGRES_DB=app_test','-e','POSTGRES_USER=appuser','-e','POSTGRES_PASSWORD=fixture','postgres:17-alpine')
  dc('exec',db,'sh','-ec','for i in $(seq 1 40); do pg_isready -h 127.0.0.1 -U appuser && exit 0; sleep 1; done; exit 1',timeout=50)
  self.cmd(n,'php','php artisan package:discover && php artisan test')
 def execute(self):
  start=time.time();j=self.j;reason=None
  log(j['id']+' start '+j['project']+' '+j['suite']+' '+j['commit'])
  try:
   with tempfile.TemporaryDirectory(prefix='opscheck-') as tmp:
    a=P(tmp)/'input.tar'
    if self.managed:
     if self.folder.resolve()!=self.folder:raise ValueError('Unexpected state link')
     a=self.folder/'input.tar'
     if a.exists() or a.is_symlink():raise ValueError('Unexpected input file')
     fixtures=j['suite'].startswith('docker-')
     if fixtures:
      import docker_jobs
      self.stage='docker-profile'
      if not docker_jobs.is_auto(j['suite']):self.docker_profile=docker_jobs.profile(j,projects)
      self.stage='source'
     with (self.folder/'cleanup.json').open('x') as marker:json.dump({'name':self.name,'fixtures':fixtures or j['suite'].startswith('run-')},marker)
    grab(j,a)
    if self.managed and fixtures and docker_jobs.is_auto(j['suite']):
     import docker_scan
     self.stage='docker-discovery'
     try:self.docker_profile=docker_jobs.discover(self,projects,a)
     except docker_scan.DiscoveryError as exc:
      with self.out.open('ab') as f:f.write(('\n--- docker-discovery ---\nError: '+str(exc)+'\n').encode())
      raise
    cfg=projects[j['project']]
    mode=cfg.get('profile','npm')
    automatic=mode=='auto' and j['suite'].startswith('run-auto-') and j['suite'][4:] not in cfg.get('runtimes',{})
    node_test=(mode!='runtime' and j['suite'].startswith('run-node-test_')
               and 'node-test' not in cfg.get('runtimes',{}))
    if node_test:
     if j['host'] not in cfg.get('workerHosts',cfg.get('dockerDiscovery',{})):raise ValueError('Unregistered host')
     self.cost=estimate(cfg,j['suite'])
    if j['suite'].startswith('run-') and not (automatic or node_test):
     import runtime_jobs
     runtime_jobs.execute(self,a,sys.modules[__name__])
    elif node_test or automatic or (mode not in ('runtime','fullstack') and j['suite'] not in ('layout','php') and not j['suite'].startswith('docker-')):
     import auto_runtime
     try:auto_runtime.execute(self,a,sys.modules[__name__])
     except auto_runtime.Unsupported as err:
      if not node_test and mode!='auto' and self.stage=='detect':
       # Retain existing specialized project workflows for nonstandard manifests.
       self.cache='legacy'
       self.node(a)
      else:
       self.setup_hint=str(err)
       with self.out.open('ab') as f:f.write(('\n--- '+self.stage+' ---\nError: '+str(err)+'\n').encode())
       raise
    elif j['suite']!='php':self.node(a)
    if projects[j['project']].get('profile')=='fullstack' and j['suite'] in ['php','test','check']:self.php(a)
  except Exception as err:
   reason=describe_error(err)
   self.status='failed' if isinstance(err,(sp.CalledProcessError,FailFast)) and self.stage not in ['source','container','dependencies','composer','unpack','base-image','save-image','dependency-input','waiting-for-image'] else 'error'
   with self.out.open('ab') as f:f.write(('\n'+type(err).__name__+' '+self.stage+' '+str(getattr(err,'returncode',''))+'\n').encode())
  finally:
   if self.clean() is False:
    log(j['id']+' cleanup pending')
    if not reason:self.status='error';reason='reason=cleanup_pending'
    else:reason+=', cleanup=pending'
  summary='stage='+self.stage+', seconds='+str(int(time.time()-start))
  if hasattr(self,'runtime'):summary+=', runtime='+self.runtime
  if hasattr(self,'cache'):summary+=', cache='+self.cache
  if hasattr(self,'node_lock'):summary+=', lock='+self.node_lock
  if hasattr(self,'node_lock_id'):summary+=', lockId='+self.node_lock_id
  if hasattr(self,'setup_hint'):summary+=', '+self.setup_hint
  if reason:summary+=', '+reason
  failed=self.status in ('failed','error')
  rows=failure_report.extract(self.out,self.stage) if failed else []
  if failed and self.alert:
   rows=failure_report.prepend(rows,self.alert['detail'])
  rows=failure_report.for_peer(rows,j)
  hint=failure_report.summary_hint(rows)
  if self.out.exists():
   summary+=log_diagnostics(self.out,self.stage,failed,hint)
  summary=re.sub(r'[^a-zA-Z0-9 .,=/:_-]','_',summary)[:750]
  result={'commit':j['commit'],'status':self.status,'summary':summary}
  peer.persist(self.folder,j,result)
  if rows:result['diagnostics']=rows
  log(j['id']+' '+self.status+' '+summary)
  if j['host']!='local':
   for retry in range(2):
    try:
     if self.killed:rpc(j,'_release')
     else:
      reply=rpc(j,'_result',input=json.dumps(result).encode(),timeout=14)
      if isinstance(reply,str) and reply not in ('saved','stale'):raise ValueError('Unknown result response')
      if reply=='stale':log(j['id']+' stale lease discarded')
     (self.folder/'report.pending').unlink(missing_ok=True)
     break
    except Exception:time.sleep(5)
   else:log(j['id']+' saved for automatic result delivery')
  return result

def local_job(name,suite):
 if name not in projects or suite not in ('test','check','lint','typecheck','build','js','php','incident','layout'):raise ValueError()
 if suite=='layout' and layout_settings(projects[name]) is None:raise ValueError('Layout not enabled')
 profile=projects[name].get('profile','npm')
 if suite in ('js','php') and profile!='fullstack' or suite=='incident' and profile!='monorepo' or suite=='typecheck' and profile in ['editor','static-site']:raise ValueError('Unsupported suite')
 src=projects[name].get('path')
 if not src:raise ValueError('Supply a verified local checkout path or submit from SSH.')
 sha=get(['git','-C',src,'rev-parse','HEAD'])
 if not re.fullmatch('[a-f0-9]{40}',sha):raise ValueError()
 return {'project':name,'host':'local','suite':suite,'id':secrets.token_hex(8),'commit':sha,'lease':'0'*32}
class EngineHealth:
 # Keep at most one probe in flight. A slow CLI or a wedged pipe can deny
 # Docker admission, but cannot stop the listener or native ticket grants.
 def __init__(self):
  self.sample=None
  self.endpoint=None
  self.next_probe=0
  self.thread=None
  self.started=0
  self.last_failure=None

 def probe(self):
  import engine_probe
  now=time.monotonic()
  if self.endpoint is None or now-self.endpoint[0]>=300:
   endpoint=get(['docker.exe','context','inspect','desktop-linux','--format','{{.Endpoints.docker.Host}}'],timeout=20)
   if not endpoint.startswith('npipe:////./pipe/'):raise ValueError('Expected a local Docker context')
   self.endpoint=(now,endpoint)
  if self.endpoint[1]==engine_probe.ENDPOINT:
   # The isolated child never launches CLI plugins and can be timed out
   # even if the Windows pipe blocks inside a system call.
   raw=get([sys.executable,'-I','-B','-S',str(base/'engine_probe.py')],timeout=6)
  else:
   # Other local Desktop pipe names retain the CLI compatibility path.
   raw=dc('info','--format','[{{json .Name}},{{json .OSType}},{{json .NCPU}}]',timeout=12)
  name,platform,cores=json.loads(raw)
  if name!='docker-desktop' or platform!='linux' or type(cores)!=int or cores<1:
   raise ValueError('Unexpected Docker Desktop engine')
  return cores

 def _update(self):
  try:
   cores=self.probe()
  except Exception as exc:
   self.sample=None
   self.endpoint=None
   now=time.monotonic()
   if self.last_failure is None or now-self.last_failure>120:
    self.last_failure=now
    log('Docker health probe failed: '+type(exc).__name__)
  else:
   self.sample=(time.monotonic(),cores)
   if self.last_failure is not None:
    self.last_failure=None
    log('Docker health probe recovered')
  finally:
   elapsed=time.monotonic()-self.started
   if elapsed>=10:log('Slow Docker health probe seconds='+str(int(elapsed)))

 def refresh(self,force=False):
  now=time.monotonic()
  if self.thread and self.thread.is_alive():return
  if now<self.next_probe and not force:return
  self.started=now
  self.next_probe=now+20
  self.thread=threading.Thread(target=self._update,name='docker-health',daemon=True)
  self.thread.start()

 def cores(self,max_age=30):
  sample=self.sample
  if sample and 0<=time.monotonic()-sample[0]<max_age:return sample[1]
  return None

 def ready(self,admission=False):
  if not admission:return self.cores() is not None
  if self.cores(5) is None:
   self.refresh(force=True)
   self.thread.join(6)
  return self.cores(5) is not None


class ListenerMonitor:
 # Only a successful dispatcher iteration can refresh status.json. This
 # separate pulse is proof of life, never a capacity sample or a grant.
 def __init__(self):
  self.token=secrets.token_hex(16)
  self.stopped=threading.Event()
  self.progress=time.monotonic()
  self.operation=('starting',self.progress)
  self.warning=None
  self.thread=threading.Thread(target=self._run,name='listener-pulse',daemon=True)

 def phase(self,name):
  self.operation=(name,time.monotonic())

 def beat(self):
  name,start=self.operation
  now=time.monotonic()
  return dict(pid=os.getpid(),listenerId=self.token,time=int(time.time()),
              operation=name,operationSeconds=max(0,int(now-start)),
              dispatchAge=max(0,int(now-self.progress)))

 def write(self):
  pulse=self.beat()
  publish_status(pulse,'listener')
  if self.warning is None and pulse['dispatchAge']>=30:
   self.warning=pulse['operation']
   log('Dispatcher delayed operation='+self.warning+' seconds='+str(pulse['dispatchAge']))
  elif self.warning and pulse['dispatchAge']<30:
   log('Dispatcher recovered after '+self.warning)
   self.warning=None

 def _run(self):
  while not self.stopped.wait(5):
   try:self.write()
   except OSError:pass  # Never advertise a heartbeat we could not save.

 def __enter__(self):
  self.write()
  self.thread.start()
  return self

 def __exit__(self,*args):
  self.stopped.set()
  self.thread.join()
  (state/'listener.json').unlink(missing_ok=True)


DISPATCH_VERSION=19
STOP_MARKER=f'stop-v{DISPATCH_VERSION}'

def publish_status(snapshot,stem='status'):
 tmp=state/(stem+'.tmp')
 tmp.write_text(json.dumps(snapshot))
 for attempt in range(6):
  try:
   os.replace(tmp,state/(stem+'.json'))
   return
  except PermissionError:
   if attempt==5:raise
   time.sleep(.02*(attempt+1))

def serve(launch_id=None):
 import msvcrt,local_slots
 f=(state/f'dispatcher-v{DISPATCH_VERSION}.lock').open('a+b');f.seek(0)
 try:msvcrt.locking(f.fileno(),msvcrt.LK_NBLCK,1)
 except OSError:sys.exit('A worker is already running')
 # During a rolling upgrade, the previous worker may be draining a lengthy
 # check. Take over polling only after its loop has stopped. Count old jobs
 # against the same global limit until their results have landed.
 draining=[];previous=[]
 older=[f'dispatcher-v{v}.lock' for v in range(DISPATCH_VERSION-1,2,-1)]
 for old_lock in older+['worker.lock','dispatcher.lock']:
  if not (state/old_lock).exists():continue
  legacy=(state/old_lock).open('a+b');legacy.seek(0)
  previous.append(legacy)
  try:msvcrt.locking(legacy.fileno(),msvcrt.LK_NBLCK,1)
  except OSError:
   if not (state/'stop').exists() or not (state/'stop-v3').exists():sys.exit('Worker still active')
   if old_lock in older:
    version=old_lock.removeprefix('dispatcher-').removesuffix('.lock')
    if not (state/('stop-'+version)).exists():sys.exit('Worker still active')
   oldfile=state/'legacy-drain.json'
   if not oldfile.exists():oldfile=state/'status.json'
   old=json.loads(oldfile.read_text())
   if time.time()-old['time']<20:sys.exit('Worker still polling')
   draining.extend(k for k in old['active'] if re.fullmatch('[0-9a-f]{16}',k))
   if old_lock in older:break
 draining=list(dict.fromkeys(draining))
 plan=MemoryPlan();active={};cpu=CpuPlan();inherited=set(draining);engine=EngineHealth()
 legacy_file=state/'legacy-drain.json'
 if draining and legacy_file.is_file():
  for entry in json.loads(legacy_file.read_text()).get('jobs',[]):
   if entry['id'] in draining and entry['project'] in projects and re.fullmatch('opscheck-[0-9a-f]{14}',entry['name']):
    active[entry['id']]=plan.start(entry,entry['name'])
    if type(entry.get('peak'))==int and 0<entry['peak']<=16384:
     active[entry['id']]['peak']=entry['peak']
 # Keep the legacy stop marker in place until the old executor finishes.
 (state/STOP_MARKER).unlink(missing_ok=True)
 log('worker started pid='+str(os.getpid()))
 # Keep slow Docker removal retries off the dispatcher.
 sweep=None
 with cf.ThreadPoolExecutor(max_workers=6) as pool, cf.ThreadPoolExecutor(max_workers=1) as janitor, ListenerMonitor() as monitor, local_slots.ShellHistory(state,shell_containers) as history:
  load=CpuPlan();low_cpu=spare_cpu=0
  jobs={};index=0;laststart=0;nextpoll={};lastfailure={};lastcleanup=-3600;nextflush=0
  while not (state/STOP_MARKER).exists():
   try:
    monitor.phase('configuration')
    jobs={k:v for k,v in jobs.items() if not k.done()}
    config=json.loads((base/'hosts.json').read_text())
    current=json.loads((base/'projects.json').read_text(encoding='utf8'))
    projects.update(current)
    if not jobs:
     for key in set(projects)-set(current):del projects[key]
    hosts=['local']+list(dict.fromkeys(config['hosts']))
    limit=min(6,max(1,int(config.get('maxJobs',3))))
    if len(hosts)>1 or active:engine.refresh()
    monitor.phase('job accounting')
    ram=mem()
    draining=[k for k in draining if not (state/k/'result.json').exists()]
    live=draining+[j.j['id'] for j in jobs.values()]
    for key in list(active):
     if key not in live:
      item=active.pop(key)
      if key not in inherited:plan.record(item)
    if not draining and legacy_file.exists():legacy_file.unlink(missing_ok=True)
    if sweep is not None and sweep.done():
     if sweep.exception():log('cleanup sweep failed')
     sweep=None
    if sweep is None and time.monotonic()-lastcleanup>=600:
     # Freeze candidates before admitting new work. A retried job may reuse
     # an old directory only after this sweep has released its resources.
     lastcleanup=time.monotonic()
     candidates=frozenset(p for p in state.iterdir() if p.name not in live)
     sweep=janitor.submit(housekeeping,tuple(live),candidates)
    monitor.phase('native tickets')
    plan.native,pending=local_slots.tickets(state,time.time(),history)
    busy=len(live)+len(plan.native)
    monitor.phase('Docker memory stats')
    plan.refresh(active.values())
    ram=mem()
    monitor.phase('Docker CPU update')
    cpu.refresh(active.values(),ram,busy-len(active),engine.cores() or 1)
    monitor.phase('capacity calculation')
    free=plan.capacity(ram,active.values(),len(live)-len(active))
    snapshot={'admissibleMiB':free,'pid':os.getpid(),'time':int(time.time()),'availableMiB':ram,'active':draining+[j.j['id'] for j in jobs.values()],'draining':draining,'hosts':hosts,'maxJobs':limit,
              'ramTargetMiB':RAM_TARGET,'marginMiB':RAM_MARGIN,'jobs':list(active.values()),'waitingForMemory':plan.wait if plan.wait and time.time()-plan.wait['at']<40 else None}
    queue=list(state.glob('*.request'))
    now=time.time()
    try:used=load.utilization(os.cpu_count() or 1)
    except OSError:used=None
    low_cpu=low_cpu+1 if used is not None and 0<=used<.65 else 0
    spare_cpu=spare_cpu+1 if used is not None and 0<=used<.50 and len(plan.native)==2 else 0
    if queue and len(hosts)==1 and not active:engine.refresh()
    choice=plan.choose(pending,queue,busy,free,now,hosts[1:],low_cpu>=2,engine.ready(),extra_slot=spare_cpu>=4)
    rank,stamp,target,cost=choice or (0,now,None,0)
    protected=bool(choice and now-stamp>=AGE_SECONDS)
    hold=None
    if pending or queue or choice:
     if busy>=limit:hold='all slots occupied'
     elif now-laststart<12:hold='start spacing'
     elif stage_busy():hold='preview startup'
     elif not choice and pending and len(plan.native)>=2:hold='local slot, CPU or memory headroom'
     elif not choice and queue and not pending and not engine.ready():hold='Docker unavailable'
     elif not choice or cost>free:hold='waiting for memory'
     elif isinstance(target,str):hold='next SSH poll'
    snapshot.update(queueHold=hold,nextEstimateMiB=cost if choice else None,
                    observedCpuPercent=round(used*100) if used is not None and 0<=used<=1 else None,
                    localQueue=True,nativeActive=len(plan.native),nativeWaiting=len(pending),
                    oldestNativeSeconds=max(0,int(now-pending[0][0])) if pending else 0,
                    priorityMiB=cost if protected else None,nextPriority=rank if choice else None,
                    shellProfiles=len(history.history),nativeEstimatesMiB=[n for n,_ in plan.native_samples],
                    nativeMeasuredMiB=sum(used for _,used in plan.native_samples),
                    nativeGrowthMiB=growth_budget(plan.native_samples)[1])
    if launch_id:snapshot['launchId']=launch_id
    snapshot['listenerId']=monitor.token
    snapshot['dockerReady']=engine.ready()
    monitor.phase('status publication')
    publish_status(snapshot)
    monitor.progress=time.monotonic()
    if time.time()>=nextflush:
     nextflush=time.time()+30
     monitor.phase('result delivery')
     peer.flush(sys.modules[__name__],hosts,live)
    monitor.phase('local dispatch')
    ready=busy<limit and time.time()-laststart>=12 and not stage_busy()
    index=(index+1)%len(hosts);h=hosts[index];j=None
    if h=='local':
     if not ready or not isinstance(target,P) or cost>free:time.sleep(1);continue
     free=plan.capacity(mem(),active.values(),len(live)-len(active))
     if target.suffix=='.wait':
      if len(plan.native)==2 and free<cost+(512 if cost<=1536 else 768):continue
      if local_slots.grant([(stamp,target,cost)],free,history):
       laststart=time.time()
       log('Granted a local Claude check slot priority='+str(rank)+' waited='+str(int(now-stamp))+'s')
      continue
     selected,j=plan.local_candidate([target],free)
    elif time.time()>nextpoll.get(h,0):
     nextpoll[h]=time.time()+25
     try:
      # A poll renews leases even when capacity is reserved. The coordinator
      # can claim newly arrived work only if it outranks our current choice.
      plan.floor=rank+(1 if target is not None and (target!=h or cost>free) else 0)
      claim=ready and plan.floor<=100
      status='ready' if claim else ('preview' if stage_busy() else 'busy')
      if claim and free<128:status='memory'
      if status=='ready' and not engine.ready():status='engine'
      renew={obj.j['id']:obj.j['lease'] for obj in jobs.values() if obj.j['host']==h}
      monitor.phase('SSH poll')
      j=peer.poll(sys.modules[__name__],h,'windows',status,busy,limit,free,renew,plan=plan)
      if plan.offers.get(h,(0,()))[1]:nextpoll[h]=time.time()+12
     except Exception:
      if time.time()-lastfailure.get(h,0)>300:log(h+' unavailable');lastfailure[h]=time.time()
      plan.offers.pop(h,None)
      nextpoll[h]=time.time()+60
    if not j:time.sleep(2);continue
    monitor.phase('claim validation')
    if not valid(j) or j.get('host')!=h:raise ValueError()
    folder=state/j['id']
    if folder.exists():
     if h=='local' or j['id'] in live:raise ValueError('Duplicate job')
     if replay_result(j,folder):continue
     if sweep is not None and folder in candidates and not sweep.done():
      rpc(j,'_release')
      continue
    if ram<=RAM_TARGET or stage_busy():
     if h!='local':rpc(j,'_release')
     time.sleep(10);continue
    try:
     monitor.phase('Docker admission')
     healthy=engine.ready(admission=True)
     if healthy:monitor.phase('container memory check')
     if not healthy or not plan.can_start(j,list(active.values()),len(live)-len(active)):
      if h!='local':rpc(j,'_release')
      time.sleep(10);continue
    except Exception:
     if h!='local':rpc(j,'_release')
     log('Docker Desktop unavailable');time.sleep(20);continue
    monitor.phase('job preparation')
    if folder.exists() and not prepare_retry(j,folder):continue
    if h=='local':
     selected.unlink()
     try:selected.with_suffix('.priority').unlink(missing_ok=True)
     except OSError:pass
    job=Job(j);active[j['id']]=plan.start(j,job.name)
    jobs[pool.submit(job.execute)]=job;laststart=time.time()
   except Exception as e:log('poll failure: '+type(e).__name__);time.sleep(8)
 for item in active.values():
  if item['id'] not in draining:plan.record(item)
 status_file=state/'status.json'
 if status_file.exists() and json.loads(status_file.read_text()).get('pid')==os.getpid():
  status_file.unlink(missing_ok=True)
 log('worker stopped')
if __name__=='__main__':
 op=sys.argv[1] if len(sys.argv)>1 else 'status'
 if op=='serve':
  if len(sys.argv)==2:serve()
  elif len(sys.argv)==3 and re.fullmatch('[0-9a-f]{32}',sys.argv[2]):
   launch_id=sys.argv[2]
   sys.stderr=(state/f'startup-{launch_id}.txt').open('x',encoding='utf8')
   serve(launch_id)
  else:sys.exit('Invalid worker launch ID')
 elif op=='stop':
  (state/'stop').touch()
  for v in range(3,DISPATCH_VERSION+1):(state/f'stop-v{v}').touch()
 elif op in ('queue','priority'):manage_queue(op,sys.argv[2:])
 elif op=='submit':
  args=sys.argv[2:]
  rank=50
  hint='normal'
  if len(args)>=2 and args[-2]=='--size':
   hint=args[-1];args=args[:-2]
   if hint not in ('small','normal','large'):sys.exit('Unknown size hint')
  if len(args)>=2 and args[-2]=='--priority':
   rank=parse_priority(args[-1]);args=args[:-2]
  fast=args[-1:]==['--fail-fast']
  if fast:args=args[:-1]
  j=local_job(*args)
  j['priority']=rank;j['sizeHint']=hint
  if fast:
   if j['suite'] not in ('test','check'):sys.exit('Use --fail-fast with test or check')
   j['failFast']=True
  t=state/(j['id']+'.tmp');t.write_text(json.dumps(j));t.rename(t.with_suffix('.request'));print('Queued local HEAD',j['id'],j['project'],j['commit'],'priority='+str(rank))
 elif op=='status':
  if (state/'status.json').exists():
   status=json.loads((state/'status.json').read_text())
   try:
    pulse=json.loads((state/'listener.json').read_bytes())
    if pulse['listenerId']==status['listenerId'] and pulse['pid']==status['pid']:
     status['listener']=pulse
   except (OSError,ValueError,KeyError):pass
   print(json.dumps(status))
   for key in status.get('active',[]):
    if not re.fullmatch('[0-9a-f]{16}',key):continue
    p=state/key/'progress.json'
    if p.is_file():print(key,p.read_text())
  if (state/'worker.log').exists():print('\n'.join((state/'worker.log').read_text().splitlines()[-10:]))
 elif op=='list':print('\n'.join(projects))
 else:sys.exit('Use serve, submit PROJECT SUITE [--priority NUMBER], queue, priority JOBID NUMBER, status, list or stop.')

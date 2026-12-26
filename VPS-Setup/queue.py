#!/usr/bin/env python3
"""Small per-user SSH queue. No arbitrary commands, log uploads or test execution."""
import os,sys,re,json,time,pathlib,subprocess,secrets,fcntl,hashlib
from contextlib import contextmanager
P=pathlib.Path
os.umask(0o077)
home=P.home()
sys.path.insert(0,str(home/'.local/share/claude-checks'))
import scheduler, notices, failure_report, worker_pool
base=home/'.local/state/claude-checks'
base.mkdir(parents=True,exist_ok=True,mode=0o700)
assert base.resolve()==base and base.stat().st_uid==os.getuid()
projects=json.loads((home/'.local/share/claude-checks/projects.json').read_text())
def stop(msg):raise SystemExit(msg)
def git(folder,*args):
 return subprocess.check_output(['git','-C',str(folder),*args],stderr=subprocess.DEVNULL,timeout=15,text=True).strip()
def repo(folder):
 origin=git(folder,'remote','get-url','origin').removesuffix('.git')
 for name,conf in projects.items():
  if origin in ('https://github.com/'+conf['slug'],'git@github.com:'+conf['slug']):return name
 stop("This remote origin isn't in projects.json.")
def allowed(key):
 name=projects[key].get('profile','npm')
 if name=='runtime':return []
 return ['test','check','lint','build']+(['typecheck'] if name not in ['static-site','editor'] else [])+(['php','js'] if name=='fullstack' else [])+(['incident'] if name=='monorepo' else [])+(['layout'] if projects[key].get('layout') is True else [])
def load(p):
 if p.is_symlink() or not p.is_file():stop('Job not found')
 return json.loads(p.read_text())
def save(j):
 p=base/(j['id']+'.json')
 t=p.with_suffix('.tmp')
 t.write_text(json.dumps(j));os.replace(t,p)
def public(j):
 return {k:v for k,v in j.items() if k not in ['folder','lease']}
def locked():
 f=(base/'.lock').open('a')
 fcntl.flock(f,fcntl.LOCK_EX)
 return f
def jobs():return sorted((load(p) for p in base.glob('*.json')),key=lambda j:j['created'])
def check_id(s):
 if not re.fullmatch('[a-f0-9]{16}',s):stop('Incorrect job ID')
 return load(base/(s+'.json'))
def priority(value):
 if not re.fullmatch(r'(?:100|[1-9]?[0-9])',value):stop('Priority must be an integer from 0 to 100.')
 return int(value)
def show(j,detail=False):
 summary=j.get('summary','')
 if j['status']=='running' and 'progress' in j:
  p=j['progress']
  age=max(0,int(time.time())-p['time'])
  summary='stage='+p['stage']+' elapsed='+str(p['elapsed'])+'s quiet='+str(p['quiet'])+'s'
  if age>240:summary+=' last-update='+str(age)+'s ago'
 print(j['id'],j['status'],j['project'],j['suite'],j['commit'],j.get('route','windows'),'priority='+str(j.get('priority',50)),'size='+j.get('sizeHint','normal'),summary)
 if j.get('failFast'):print('Fail-fast enabled')
 if j['status']=='running' and j.get('alert'):
  print('First failure reported, still running. Use local-check logs '+j['id'])
 if j.get('dockerFile'):print('Test file',j['dockerFile'])
 if j.get('targetFile'):print('Target',j['targetFile'])
 if detail and j.get('worker'):print('Worker',j['worker'])
 if detail and j['status']=='queued':print(worker_pool.describe(base,j))
 if detail and j['status'] in ('failed','error'):
  rows=failure_report.fetch(base,j)
  if rows:
   print('Untrusted diagnostic | '+rows[0][:260])
   print('Inspect: local-check logs '+j['id'])
def receipt(j):
 try:notices.track(j,early=sys.argv[2:]==['--wake'])
 except OSError:print('Notification unavailable. Use local-check status '+j['id'])
 show(j)
cmd=sys.argv[1] if len(sys.argv)>1 else 'status'
rank=None
hint='normal'
if '--size' in sys.argv[2:]:
 if cmd not in ('test','check','lint','typecheck','build','js','php','incident','layout','run','docker'):stop('Set size when submitting a job.')
 i=sys.argv.index('--size',2)
 if i+1>=len(sys.argv) or sys.argv.count('--size')!=1 or sys.argv[i+1] not in ('small','normal','large'):
  stop('Use --size small|normal|large once.')
 hint=sys.argv[i+1]
 del sys.argv[i:i+2]
if '--priority' in sys.argv[2:]:
 if cmd not in ('test','check','lint','typecheck','build','js','php','incident','layout','run','docker'):stop('Set priority when submitting a job.')
 i=sys.argv.index('--priority',2)
 if i+1>=len(sys.argv) or sys.argv.count('--priority')!=1:stop('Use --priority NUMBER once.')
 rank=priority(sys.argv[i+1])
 del sys.argv[i:i+2]
if cmd in ('queue','priority'):
 with locked():
  if cmd=='priority':
   if len(sys.argv)!=4:stop('Use local-check priority JOBID NUMBER.')
   j=check_id(sys.argv[2])
   if j['status']!='queued':stop('Only queued jobs can change priority.')
   j['priority']=priority(sys.argv[3])
   save(j)
   show(j)
  else:
   if sys.argv[2:] not in ([],['json']):stop('Use local-check queue [json].')
   snapshot=worker_pool.queue_snapshot(base,jobs())
 if cmd=='queue':
  if sys.argv[2:]:print(json.dumps(snapshot))
  else:
   activity=snapshot['activity']
   running=len(snapshot['running'])
   waiting=len(snapshot['waiting'])
   extra=sum(row[1]=='running' for row in activity)
   print('Queue','running='+str(running+extra),'waiting='+str(waiting+len(activity)-extra),
         'vpsRunning='+str(running),'vpsWaiting='+str(waiting))
   for kind in ('running','waiting'):
    for key,detail in snapshot[kind]:print(key,kind,detail)
    for ref,status,worker,seen,detail in activity:
     if status==kind:print(ref,kind,'via='+worker,detail,'last-seen='+str(seen)+'s')
   print('\n'.join(snapshot['workers']) or 'No matching worker has checked in yet.')
 sys.exit(0)
fail_fast=cmd in ('test','check') and '--fail-fast' in sys.argv[2:]
if fail_fast:sys.argv.remove('--fail-fast')
scan_sha=None
target=None
if cmd=='run':
 path=P(git('.','rev-parse','--show-toplevel')).resolve()
 name=repo(path)
 scan_sha=git(path,'rev-parse','HEAD')
 profiles=worker_pool.runtimes(base,name)
 args=sys.argv[2:]
 wake=args[-1:]==['--wake']
 if wake:args=args[:-1]
 if not args:
  lines=['local-check run '+k[4:].replace('_file',' FILE') for k in profiles]
  if 'js' in allowed(name):
   lines.extend(['local-check js  (JavaScript and bundled Node test suites)','local-check php'])
  if 'run-node-test_file' in profiles:
   lines.append('For standalone Node tests, select a committed package.json or a .test/.spec JavaScript file.')
  print('\n'.join(lines) or 'No prepared runtimes advertised. Check local-check workers.')
  sys.exit(0)
 if len(args)>2 or not re.fullmatch('[a-z][a-z0-9-]{0,23}',args[0]):stop('Use local-check run NAME [FILE] [--wake].')
 cmd='run-'+args[0]
 if (cmd+('_file' if len(args)==2 else '')) not in profiles:stop('No matching worker profile. List with local-check run.')
 if len(args)==2:
  target=args[1].removeprefix('./')
  if not re.fullmatch('[a-zA-Z0-9_@.][a-zA-Z0-9_@. /+-]{0,239}',target) or any(s in ('','.','..','.git') for s in target.split('/')):stop('Use a repository-relative file.')
  row=git(path,'--literal-pathspecs','ls-tree',scan_sha,'--',target)
  if not row.startswith(('100644 blob ','100755 blob ')) or row.partition('\t')[2]!=target:stop('Expected a committed file.')
  cmd+='_'+hashlib.sha256(target.encode()).hexdigest()[:24]
 sys.argv[1:]=[cmd]+(['--wake'] if wake else [])
 if wake and not os.environ.get('CLAUDE_CODE_SESSION_ID'):stop('Use --wake from a Claude session.')
if cmd in ('ack','inbox','follow'):
 session=os.environ.get('CLAUDE_CODE_SESSION_ID')
 if not session:stop('Use this from the Claude session that needs the receipt.')
 if cmd=='follow':
  if len(sys.argv)!=3:stop('Use local-check follow JOBID from the matching repository.')
  with locked():
   j=check_id(sys.argv[2])
   if repo(P(git('.','rev-parse','--show-toplevel')).resolve())!=j['project']:stop('Different project')
   notices.track(j,session,recover=True)
   show(j,detail=True)
 else:
  print('\n'.join(notices.inbox(session,sys.argv[2:],ack=cmd=='ack')) or 'Inbox empty.')
 sys.exit(0)
if cmd=='workers':
 print(worker_pool.describe(base))
 sys.exit(0)
if cmd=='_poll':
 raw=sys.stdin.buffer.read(262145)
 if len(raw)>262144:stop('Oversized worker registration')
 with locked():
  print(json.dumps(worker_pool.poll(base,json.loads(raw),projects,jobs,save)))
 sys.exit(0)
if cmd=='docker-config':
 if len(sys.argv)!=6:stop('Use the local Docker suite registration tool.')
 name,slug,suite,mode=sys.argv[2:]
 if mode not in ('on','off') or not re.fullmatch('[a-z][a-z0-9_-]{0,30}',suite):stop('Invalid suite')
 path=home/'.local/share/claude-checks/projects.json'
 with locked():
  projects=load(path)
  if name not in projects or projects[name]['slug']!=slug:stop('Unknown project')
  names=set(projects[name].get('dockerTests',[]))
  if mode=='on':names.add(suite)
  else:names.discard(suite)
  projects[name]['dockerTests']=sorted(names)
  tmp=path.with_suffix('.tmp')
  tmp.write_text(json.dumps(projects));os.replace(tmp,path)
 print('Docker suite',suite,mode)
 sys.exit(0)
if cmd=='docker':
 import docker_scan
 path=P(git('.','rev-parse','--show-toplevel')).resolve()
 name=repo(path)
 suites=projects[name].get('dockerTests',[])
 if sys.argv[3:] not in ([],['--wake']):stop('Use local-check docker [NAME|FILE|auto] [--wake].')
 selector=sys.argv[2] if len(sys.argv)>2 else None
 scan_sha=git(path,'rev-parse','HEAD')
 selected_paths=[]
 try:
  suite=docker_scan.choose(path,scan_sha,suites,selector,selected_paths.append)
 except (ValueError,OSError,subprocess.SubprocessError) as exc:
  stop('Docker discovery failed. '+str(exc)[:170])
 if suite is None:sys.exit(0)
 cmd='docker-'+suite
 sys.argv[1:3]=[cmd]
 if sys.argv[2:] and not os.environ.get('CLAUDE_CODE_SESSION_ID'):stop('Use --wake inside the submitting Claude session.')
if cmd=='notify':
 notices.configure(sys.argv[2:])
 sys.exit(0)
if cmd in ('test','check','lint','typecheck','build','js','php','incident','layout'):
 if sys.argv[2:] not in ([],['--wake']):stop('Usage: local-check SUITE [--wake] [--fail-fast for check or test]')
 if sys.argv[2:] and not os.environ.get('CLAUDE_CODE_SESSION_ID'):stop('Use --wake inside the submitting Claude session.')
if cmd=='layout-config':
 if len(sys.argv)!=5:stop('Use the Windows layout registration tool.')
 name,slug,mode=sys.argv[2:]
 path=home/'.local/share/claude-checks/projects.json'
 with locked():
  projects=json.loads(path.read_text())
  if mode not in ('on','off') or name not in projects or projects[name]['slug']!=slug:stop('Invalid layout registration.')
  if mode=='on':projects[name]['layout']=True
  else:projects[name].pop('layout',None)
  tmp=path.with_suffix('.tmp')
  tmp.write_text(json.dumps(projects));os.replace(tmp,path)
 print('Layout',name,mode)
elif cmd=='register':
 if len(sys.argv)!=6:stop('register NAME OWNER/REPO auto|npm|pnpm|runtime MIB')
 name,slug,profile,mem=sys.argv[2:]
 if not re.fullmatch(r'[a-z0-9][a-z0-9_-]{0,62}',name) or not re.fullmatch(r'[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+',slug) or profile not in ('auto','npm','pnpm','runtime') or mem not in ('1024','2048','3072','5120'):stop('Invalid mapping')
 item=dict(slug=slug,profile=profile,jobMiB=int(mem))
 path=home/'.local/share/claude-checks/projects.json'
 with locked():
  projects=json.loads(path.read_text())
  if projects.get(name,{}).get('layout') is True:item['layout']=True
  if 'dockerTests' in projects.get(name,{}):item['dockerTests']=projects[name]['dockerTests']
  if name in projects and projects[name]!=item:stop('Refusing to replace a registered project.')
  if any(k!=name and v['slug']==slug for k,v in projects.items()):stop('Already mapped.')
  projects[name]=item
  tmp=path.with_suffix('.tmp')
  tmp.write_text(json.dumps(projects));os.replace(tmp,path)
 print('Registered',name)
elif cmd=='_claim':
 with locked():
  pending=[j for j in jobs() if j['status'] in ['queued','running']]
  j=pending[0] if pending else None
  j=next((q for q in sorted(pending,key=worker_pool.order) if not q.get('failFast') and (q['status']=='queued' or q.get('expires',0)<time.time()) and q.get('delay',0)<time.time()),None)
  if j:
   j.pop('progress',None)
   j.pop('alert',None)
   j.update(status='running',route='windows',lease=secrets.token_hex(16),expires=int(time.time())+7200)
   save(j);print(json.dumps(dict(public(j),lease=j['lease'])))
  else:print('null')
elif cmd=='_node_lock':
 if len(sys.argv)!=4:stop('Missing job or lease')
 def lock_owner(key=None):
  with locked():
   j=check_id(sys.argv[2])
   if (j['status']!='running' or j.get('lease')!=sys.argv[3] or j.get('expires',0)<=time.time()
       or not worker_pool.PEER.fullmatch(j.get('worker','')) or j['project'] not in projects
       or projects[j['project']].get('profile')=='runtime'):
    stop('Inactive or invalid worker lease')
   if key is not None and j.get('nodeLock')!=key:
    j['nodeLock']=key
    save(j)
   return j['project'],projects[j['project']]['slug']
 try:worker_pool.node_lock(base,lock_owner,sys.stdin.buffer,sys.stdout.buffer)
 except (ValueError,OSError):stop('Shared dependency lock unavailable')
elif cmd in ['_archive','_result','_heartbeat','_release','_alert']:
 with locked():
  j=check_id(sys.argv[2])
  if j['status']!='running' or j.get('lease')!=sys.argv[3]:
   if cmd=='_result':
    print('saved' if j.get('lease')==sys.argv[3] and j['status'] in notices.FINAL else 'stale')
    sys.exit(0)
   stop('Stale job')
  if cmd=='_alert':
   raw=sys.stdin.buffer.read(4097)
   if len(raw)>4096:stop('Oversized alert')
   alert=json.loads(raw)
   if not failure_report.valid_alert(alert):stop('Invalid alert')
   if 'alert' not in j:
    j['alert']=alert
    save(j)
   print('saved')
  if cmd=='_result':
   result=json.loads(sys.stdin.buffer.read(failure_report.MAX_WIRE))
   if result['commit']!=j['commit'] or result['status'] not in ['passed','failed','error','no-tests']:stop('Invalid result')
   if not re.fullmatch(r'[a-zA-Z0-9 .,=/:_-]{1,750}',result['summary']):stop('Invalid summary')
   j.update(status=result['status'],summary=result['summary'],finished=int(time.time()))
   j.pop('alert',None)
   failure_report.store(base,j,result.get('diagnostics',[]))
   failure_report.prune(base)
   save(j);print('saved')
  if cmd=='_release':
   j.update(status='queued',delay=int(time.time())+15,summary='waiting for capacity')
   for field in ('worker','progress','lease','expires','alert'):j.pop(field,None)
   save(j)
  if cmd=='_heartbeat':
   body=sys.stdin.buffer.read(512)
   if body:
    p=json.loads(body)
    if (not isinstance(p,dict) or set(p)!={'stage','elapsed','quiet'}
        or not re.fullmatch(r'[a-z0-9_/-]{1,48}',str(p['stage']))
        or not all(type(p[k])==int and 0<=p[k]<=86400 for k in ('elapsed','quiet'))):stop('Invalid progress')
    j['progress']=dict(p,time=int(time.time()))
   j.update(expires=int(time.time())+(worker_pool.LEASE if j.get('worker') else 7200));save(j)
 if cmd=='_archive':
  path=P(j['folder'])
  if repo(path)!=j['project'] or not re.fullmatch('[0-9a-f]{40}',j['commit']):stop('Invalid source')
  wrap=home/'.local/bin/claude-limited'
  os.execv(str(wrap),[str(wrap),'/usr/bin/git','-C',str(path),'archive','--format=tar',j['commit']])
elif cmd=='capacity':
 print(scheduler.describe())
elif cmd=='logs':
 if not 3<=len(sys.argv)<=5:stop('Usage: local-check logs JOBID [--ts|--tests] [PAGE]')
 with locked():
  j=check_id(sys.argv[2])
  show(j)
  failure_report.display(base,j,sys.argv[3:])
elif cmd=='status':
 with locked():
  if len(sys.argv)>2:show(check_id(sys.argv[2]),detail=True)
  else:
   print(worker_pool.describe(base))
   for j in jobs()[-12:]:show(j)
elif cmd=='cancel':
 with locked():
  j=check_id(sys.argv[2])
  if j['status']!='queued':stop('Only queued jobs can be cancelled.')
  j['status']='cancelled';save(j);show(j)
else:
 path=P(git('.','rev-parse','--show-toplevel')).resolve()
 name=repo(path)
 if scan_sha is None and cmd not in allowed(name)+['docker-'+key for key in projects[name].get('dockerTests',[])]:stop('Available: '+' '.join(allowed(name))+' docker status cancel')
 sha=git(path,'rev-parse','HEAD')
 if scan_sha is not None and sha!=scan_sha:stop('HEAD changed during file selection. Rerun on the intended commit.')
 if git(path,'status','--porcelain','--untracked-files=normal'):stop('Only a clean commit can be queued. Follow the assigned branch workflow for your own changes. No push is needed. Preserve unrelated edits.')
 with locked():
  queue=[j for j in jobs() if j['status'] in ['queued','running']]
  for j in queue:
   if (name,sha,cmd)==(j['project'],j['commit'],j['suite']):
    if bool(j.get('failFast'))!=fail_fast:print('Existing job retained its original failure mode.',file=sys.stderr)
    if hint!='normal' and hint!=j.get('sizeHint','normal'):print('Existing size hint retained.',file=sys.stderr)
    if rank is not None and rank!=j.get('priority',50):
     print('Existing priority retained. Use local-check priority JOBID NUMBER for a queued job.',file=sys.stderr)
    receipt(j);sys.exit(0)
  if len(queue)>=20:stop('Queue full. Wait for a completion before submitting more. Nothing queued.')
  session=os.environ.get('CLAUDE_CODE_SESSION_ID')
  if session:
   source=hashlib.sha256(session.encode()).hexdigest()[:10]
   pending=[job for job in queue if job['status']=='queued' and job.get('sourceSession')==source]
   running=sum(job['status']=='running' for job in queue)
   if len(pending)>=min(8,max(4,2*running)):
    stop('Not queued. Waiting jobs from this session: '+str(len(pending))+'. Use local-check queue and wait for a completion. Do not retry in a loop.')
  j=dict(id=secrets.token_hex(8),created=int(time.time()),project=name,commit=sha,suite=cmd,folder=str(path),status='queued')
  j['priority']=50 if rank is None else rank
  j['sizeHint']=hint
  j['submittedNs']=time.time_ns()
  if session:j['sourceSession']=source
  if fail_fast:j['failFast']=True
  if target:j['targetFile']=target
  if cmd.startswith('docker-') and scan_sha is not None and selected_paths:j['dockerFile']=selected_paths[0]
  scheduler.submit(j,queue,save)
  receipt(j)
 print('Details: local-check status '+j['id'])

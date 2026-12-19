"""Windows-owned stage profiles. No build or run options come from SSH."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
import runner as r

DIRECTORY = HERE / 'profiles'
HOME = r.state / 'project-previews'
NAME = r'[a-z0-9][a-z0-9_-]{0,62}'
SHA = r'[0-9a-f]{40}'
SLUG = r'[a-zA-Z0-9_.-]+/[a-zA-Z0-9_.-]+'
KEYS = set('project host commit port internalPort image ttlMinutes modules buildMiB appMiB postgres redis mocks '
           'install build artifacts start static health readyLog html env live'.split())


class Problem(Exception):
    """Only pass fixed, public error codes to this exception."""


def require(condition, message):
    if not condition:
        raise ValueError(message)


def safe_path(value):
    return (isinstance(value, str) and bool(re.fullmatch(r'[a-zA-Z0-9_@][a-zA-Z0-9._@/-]*', value))
            and all(p not in ('', '.', '..', '.git') for p in value.split('/')))


def registration():
    projects = json.loads((r.base/'projects.json').read_text(encoding='utf-8-sig'))
    hosts = json.loads((r.base/'hosts.json').read_text(encoding='utf-8-sig'))['hosts']
    return projects, hosts


def validate(name, cfg, projects, hosts):
    require(re.fullmatch(NAME, name) and not (set(cfg)-KEYS), 'Invalid profile name or field')
    require(cfg['host'] in hosts and re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9_.-]*', cfg['host']), 'Unregistered host')
    seen = set()
    paths = set()
    require(isinstance(cfg.get('modules', []), list), 'Invalid modules')
    for source in [cfg, *cfg.get('modules', [])]:
        key = source['project']
        require(re.fullmatch(NAME, key) and key in projects and key not in seen, 'Unknown or duplicate project')
        require(projects[key].get('path') and re.fullmatch(SLUG, projects[key]['slug']), 'Register a local checkout')
        require(re.fullmatch(SHA, source['commit']), 'Use a full commit SHA')
        seen.add(key)
        if source is not cfg:
            require(set(source) == {'project','commit','path'} and safe_path(source['path'])
                    and source['path'] not in paths, 'Invalid module path')
            paths.add(source['path'])
    for field, low, high, default in [('port',1024,65535,None), ('internalPort',1024,65535,8080),
                                      ('appMiB',128,5120,512), ('buildMiB',128,5120,1536),
                                      ('ttlMinutes',1,1440,240)]:
        value = cfg.get(field, default)
        require(type(value) is int and low <= value <= high, 'Invalid '+field)
    require(re.fullmatch(r'[a-z0-9][a-zA-Z0-9./:@_-]*', cfg.get('image','node:24-bookworm')), 'Invalid image')
    for flag in ('postgres','redis','html'):
        require(type(cfg.get(flag, False)) is bool, 'Invalid '+flag)
    for field in ('install','start','readyLog'):
        require(isinstance(cfg.get(field,''), str), 'Invalid '+field)
    require(bool(cfg.get('start','').strip()) != ('static' in cfg), 'Choose either start or static')
    if 'static' in cfg:
        require(safe_path(cfg['static']), 'Use a dedicated static folder')
    for field in ('build','artifacts','health'):
        values = cfg.get(field, [])
        require(isinstance(values, list) and all(isinstance(v,str) and v for v in values), 'Invalid '+field)
    require(all(safe_path(p) for p in cfg.get('artifacts',[])), 'Invalid artifact path')
    require(cfg.get('health',['/']) and all(p.startswith('/') and not p.startswith('//')
            for p in cfg.get('health',[])), 'Invalid HTTP probe')
    env = cfg.get('env',{})
    require(type(env) is dict and all(re.fullmatch('[A-Za-z_][A-Za-z0-9_]*', k)
            and isinstance(v,str) and '\x00' not in v for k,v in env.items()), 'Invalid environment')
    mocks = cfg.get('mocks',{})
    require(type(mocks) is dict and len(json.dumps(mocks)) <= 32000 and all(
        re.fullmatch(r'(GET|POST|PUT|PATCH|DELETE) /[^\s]*', k) and type(v) is dict
        and set(v) <= {'status','body'} and type(v.get('status',200)) is int
        and 200 <= v.get('status',200) <= 599 for k,v in mocks.items()), 'Invalid fixture routes')
    if 'live' in cfg:
        policy = cfg['live']
        require(re.fullmatch(r'[a-zA-Z0-9_-]+\.json',policy['file'])
                and set(policy['approvals'].values()) == seen and policy['required']
                and all(re.fullmatch('[A-Z_][A-Z0-9_]*', k) for k in policy['required'])
                and policy['https'] in policy['required'], 'Invalid live approval policy')
        if 'merge' in policy:
            gate = policy['merge']
            require(gate['project'] in seen and type(gate['pr']) is int and gate['pr'] > 0, 'Invalid merge gate')
    return cfg


def digest(name, cfg):
    return hashlib.sha256(json.dumps([name,cfg],sort_keys=True).encode()).hexdigest()[:20]


def load():
    projects, hosts = registration()
    configs, ports = {}, set()
    for path in sorted(DIRECTORY.glob('*.json')):
        require(path.resolve()==path, 'Unexpected linked profile')
        cfg = validate(path.stem, json.loads(path.read_text(encoding='utf-8-sig')), projects, hosts)
        require(cfg['port'] not in ports, 'Duplicate Windows port')
        ports.add(cfg['port'])
        configs[path.stem] = cfg
    return configs, projects


def check_merge(gate, pins, projects):
    project = gate['project']
    prefix = 'repos/'+projects[project]['slug']
    try:
        info = json.loads(r.get(['gh','api',prefix+'/pulls/'+str(gate['pr']),
                           '--jq','{merged,merge_commit_sha,base:.base.ref}'], timeout=15))
        if (info['merged'] is not True or info['base'] != gate['branch']
                or not re.fullmatch(SHA,info['merge_commit_sha'] or '')):
            raise Problem('required-merge-pending')
        tree = r.get(['gh','api',prefix+'/git/commits/'+info['merge_commit_sha'],'--jq','.tree.sha'],timeout=15)
        pinned = r.get(['git','-C',projects[project]['path'],'rev-parse',pins[project]+'^{tree}'])
        if not re.fullmatch(SHA,pinned) or tree != pinned:
            raise Problem('merge-tree-mismatch')
    except (subprocess.SubprocessError,KeyError,OSError,ValueError):
        raise Problem('cannot-verify-merge') from None


def live_config(cfg, projects):
    policy = cfg.get('live')
    if not policy:
        return {}
    path = Path(os.environ['LOCALAPPDATA'])/'Claude-Code-VSCode-VPS'/policy['file']
    if not path.exists():
        return {}
    data = json.loads(path.read_text(encoding='utf-8-sig'))
    pins = {item['project']: item['commit'] for item in [cfg, *cfg.get('modules',[])]}
    if (any(data.pop(field,None) != pins[name] for field,name in policy['approvals'].items())
            or set(data)!=set(policy['required']) or not all(isinstance(v,str) and v.strip() for v in data.values())
            or not re.fullmatch(r'https://[a-z0-9.-]+\.[a-z]+',data[policy['https']])
            or any(data.get(k) in blocked for k,blocked in policy.get('deny',{}).items())):
        raise Problem('check-live-config')
    if 'merge' in policy:
        check_merge(policy['merge'],pins,projects)
    return {**data, **policy.get('env',{})}


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--create', metavar='PROJECT')
    ap.add_argument('--name')
    ap.add_argument('--host')
    ap.add_argument('--port', type=int)
    ap.add_argument('--commit')
    ap.add_argument('--static', metavar='FOLDER')
    ap.add_argument('--postgres',action='store_true')
    ap.add_argument('--redis',action='store_true')
    opts = ap.parse_args()
    configs, projects = load()
    if opts.create:
        name = opts.name or opts.create
        require(name not in configs and opts.create in projects, 'Choose a new profile and a registered project')
        path = projects[opts.create]['path']
        sha = opts.commit or r.get(['git','-C',path,'rev-parse','HEAD'])
        require(re.fullmatch(SHA, sha) and r.get(['git','-C',path,'cat-file','-t',sha])=='commit','Unknown commit')
        cfg = dict(project=opts.create, host=opts.host, port=opts.port, commit=sha,
                   postgres=opts.postgres,redis=opts.redis)
        if opts.static:
            cfg.update(static=opts.static,artifacts=[opts.static],appMiB=192,buildMiB=384)
        else:
            cfg.update(install='npm ci --ignore-scripts --no-audit --no-fund',
                       build=['npm run build --if-present'],start='exec npm start',health=['/'])
        validate(name,cfg,projects,registration()[1])
        require(cfg['port'] not in [c['port'] for c in configs.values()], 'Port is already configured')
        DIRECTORY.mkdir(exist_ok=True)
        require(DIRECTORY.resolve()==DIRECTORY,'Unexpected linked directory')
        with (DIRECTORY/(name+'.json')).open('x',encoding='utf8') as f:
            json.dump(cfg,f,indent=2)
            f.write('\n')
        configs, projects = load()
    for name,c in configs.items():
        print(name,c['project'],c['host'],c['port'],c['commit'][:12])


if __name__=='__main__':
    main()

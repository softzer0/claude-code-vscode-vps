"""Docker test inventory. Treat Git paths and committed source as data only."""
import hashlib
import json
from pathlib import PurePosixPath
import re
import subprocess
import tarfile

TEST = re.compile(r'^(?:(?:[A-Za-z0-9_@][A-Za-z0-9_.@+-]*)/)*'
                  r'(?P<name>[A-Za-z0-9_][A-Za-z0-9_+.-]*)\.(?:test|spec)(?:\.docker)?\.[cm]?[jt]sx?$')
PYTEST_FILE = re.compile(r'^(?:(?:[A-Za-z0-9_@][A-Za-z0-9_.@+-]*)/)*(?P<name>test_[a-zA-Z0-9_]+|[a-zA-Z0-9_]+_test)\.py$')
GATE = re.compile(r'\b(?:process\.env(?:\.|\[\s*["\x27])|os\.(?:getenv\(|environ(?:\.get\(|\[))\s*["\x27])((?:[A-Z][A-Z0-9_]{0,60}_)?DOCKER_TESTS)\b')
NAMED = re.compile(r'(?:^|[./_-])docker(?:[./_-]|$)', re.I)
IGNORED = {'node_modules','vendor','dist','build','coverage','fixtures','__fixtures__','generated'}
LIMIT = 1024*1024


class DiscoveryError(ValueError):
    pass


def candidate(path):
    return (len(path)<=220 and (TEST.fullmatch(path) or PYTEST_FILE.fullmatch(path)) and not IGNORED.intersection(path.split('/')))


def named(path):
    # A package named docker often contains plain unit tests, too.
    return NAMED.search(path.rsplit('/',1)[-1]) or re.search(r'(?:^|/)tests?/docker/',path)


def key(path):
    return 'auto-'+hashlib.sha256(path.encode()).hexdigest()[:24]


def names(paths,manual=()):
    result={}
    reserved=set(manual)|{'auto','list','changed'}
    groups={}
    for path in sorted(set(paths)):
        if not candidate(path):continue
        base=(TEST.fullmatch(path) or PYTEST_FILE.fullmatch(path))['name'].lower()
        label=re.sub(r'[^a-z0-9]+','-',re.sub(r'(^|[.-])docker(?=[.-]|$)',r'\1',base)).strip('-')
        if not label or not label[0].isalpha():label='test-'+label
        groups.setdefault(label[:30],[]).append(path)
    for label,group in groups.items():
        for path in group:
            name=label
            if len(group)>1 or name in reserved or name in result:
                name=label[:20]+'-'+key(path)[5:13]
            if name in result or name in reserved or re.fullmatch('auto-[0-9a-f]{24}',name):
                name=key(path)
            if name in result or name in reserved:raise DiscoveryError('Ambiguous test names')
            result[name]=path
    return dict(sorted(result.items()))


def git_bytes(path,*args,ok=(0,)):
    p=subprocess.run(['git','--no-optional-locks','-C',str(path),*args],stdin=subprocess.DEVNULL,
                     stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,timeout=20)
    if p.returncode not in ok or len(p.stdout)>24*1024*1024:
        raise DiscoveryError('Cannot scan this Git revision within the discovery budget')
    return p.stdout.decode('utf8','replace').split('\0')


def inventory(path,sha,manual=()):
    if not re.fullmatch('[0-9a-f]{40}',sha):raise DiscoveryError('Expected a full commit')
    rows=git_bytes(path,'ls-tree','-r','-z',sha)
    files={r.partition('\t')[2] for r in rows if r.startswith(('100644 blob ','100755 blob '))}
    targets={p for p in files if candidate(p) and named(p)}
    # Single-threaded Git read. No checkout, shell, package scripts or dependency installation.
    hits=git_bytes(path,'grep','--threads=1','--no-textconv','-lz','-E',r'(process\.env|os\.getenv|os\.environ).{1,70}DOCKER_TESTS',
                   sha,'--','*.test.*','*.spec.*','*test_*.py','*_test.py',ok=(0,1))
    targets.update(p for r in hits if (p:=r.removeprefix(sha+':')) in files and candidate(p))
    return names(targets,manual)


def choose(path,sha,manual,selector,remember=None):
    if selector in manual:return selector
    # A caller that already knows the test only needs a single tree lookup.
    # No project scan or Windows suite registration is involved.
    direct=(selector or '').removeprefix('./')
    if candidate(direct):
        if not re.fullmatch('[0-9a-f]{40}',sha):raise DiscoveryError('Expected a full commit')
        rows=git_bytes(path,'ls-tree','-z',sha,'--',direct)
        if not any(r.startswith(('100644 blob ','100755 blob ')) and r.partition('\t')[2]==direct for r in rows):
            raise DiscoveryError('Expected a committed test file relative to the repository root')
        if remember:remember(direct)
        else:print('Selected '+direct)
        return key(direct)
    items=inventory(path,sha,manual)
    if not selector or selector=='list':
        print('Docker candidates at '+sha[:12]+' (run local-check docker NAME or FILE)')
        for n in sorted(manual):print(n+'  [Windows profile]')
        for n,p in items.items():print(n+'  '+p)
        if not items and not manual:print('No supported Docker tests found.')
        return None
    if selector=='auto':
        changed=set(git_bytes(path,'diff-tree','--root','-m','-r','--no-commit-id','--name-only','-z',sha))
        options=[p for p in items.values() if p in changed]
        if not options and len(items)==1:options=list(items.values())
        if len(options)!=1:
            raise DiscoveryError('Choose the relevant suite explicitly with local-check docker NAME or FILE. List with local-check docker.')
        selected=options[0]
    else:
        selected=items.get(selector,selector.removeprefix('./'))
    if selected not in items.values():raise DiscoveryError('Unknown test. List with local-check docker.')
    if remember:remember(selected)
    else:print('Selected '+selected)
    return key(selected)


def inspect_archive(archive,identifier):
    # Recompute the file ID from the transferred revision. Never accept a remote command.
    with tarfile.open(archive,mode='r:') as tf:
        members={}
        for m in tf:
            if m.name in members:raise DiscoveryError('Duplicate archive member')
            members[m.name]=m
        matches=[p for p in members if candidate(p) and key(p)==identifier]
        if len(matches)!=1:raise DiscoveryError('Selected test missing from this commit')
        path=matches[0]
        def read(name):
            member=members[name]
            if not member.isfile() or member.size>LIMIT:raise DiscoveryError('Unsupported test or package file')
            return tf.extractfile(member).read().decode('utf8')
        body=read(path)
        gates=set(GATE.findall(body))
        # An explicit file may rely on an imported helper. A pass still requires
        # an actual fixture launch and complete test counts on the worker.
        if len(gates)>1:raise DiscoveryError('Multiple Docker test flags require an explicit profile')
        if path.endswith('.py'):
            if not re.search(r'(?m)^[ \t]*(?:from[ \t]+unittest\b|import[ \t]+(?:[\w.]+[ \t]*,[ \t]*)*unittest\b)',body):
                raise DiscoveryError('Python automatic execution currently requires unittest')
            return path,'.',['python3','-B','-m','unittest','discover','-s',str(PurePosixPath(path).parent),
                '-p',PurePosixPath(path).name],next(iter(gates),None),None
        for parent in PurePosixPath(path).parents:
            manifest=str(parent/'package.json')
            if manifest in members:
                package=json.loads(read(manifest))
                break
        else:raise DiscoveryError('Missing package manifest')
        if type(package)!=dict:raise DiscoveryError('Invalid package manifest')
        file='./'+str(PurePosixPath(path).relative_to(parent))
        tools={tool for tool in ('vitest','mocha','jest') for k in ('dependencies','devDependencies')
               if isinstance(package.get(k),dict) and tool in package[k]}
        imports=set(re.findall(r"""['"](@jest/globals|mocha|vitest|node:test)(?:/[^'"]*)?['"]""",body))
        if '@jest/globals' in imports:imports.discard('@jest/globals');imports.add('jest')
        tools=imports or tools
        if len(tools)>1:raise DiscoveryError('Multiple runners detected. Select a reviewed profile for this file')
        if 'node:test' in tools:
            argv=['node','--test','--test-concurrency=1',file]
        elif 'jest' in tools:
            argv=['jest','--ci','--runInBand','--runTestsByPath',file]
        elif 'mocha' in tools:
            argv=['mocha','--no-parallel','--reporter','spec','--no-color',file]
        elif 'vitest' in tools:
            argv=['vitest','run',file,'--maxWorkers=1','--no-file-parallelism']
        else:raise DiscoveryError('Unknown JS runner. Supported runners are Vitest, node:test, Jest and Mocha')
        return path,str(parent),argv,next(iter(gates),None),package.get('name')


if __name__=='__main__':
    import sys
    root=sys.argv[1]
    sha=git_bytes(root,'rev-parse','HEAD')[0].strip()
    choose(root,sha,[],None)

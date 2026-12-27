"""Literal build and test entry points shared by the shell hook and the VPS guard.

Setup embeds this module in the standalone guard. Never execute a command or
rewrite its arguments based on these hints.
"""
import re
import shlex


_RUNNERS = {
    'light': set('ruff flake8 pylint rubocop php-cs-fixer golangci-lint shellcheck stylelint swiftlint'.split()),
    'regular': set('pytest py.test unittest mypy pyright basedpyright phpunit pest phpstan psalm rspec '
                   'mocha ava jasmine tap svelte-check vue-tsc ctest busted'.split()),
    'large': set('tox nox mvn mvnw gradle gradlew sbt msbuild vstest.console nunit3-console '
                 'xunit make gmake ninja xcodebuild scalatest'.split()),
}
_ACTIONS = {}
for _names, _verbs in (
    ('cargo', 'build test check clippy bench doc install nextest'),
    ('bazel bazelisk', 'build test coverage run'),
    ('cypress', 'run'),
    ('playwright', 'test'),
    ('go', 'build test vet install generate'),
    ('dotnet', 'build test publish restore pack msbuild vstest format'),
    ('swift', 'build test'),
    ('flutter dart', 'build test analyze compile pub'),
    ('mix', 'compile test deps.get dialyzer credo'),
    ('deno bun', 'test build check lint install'),
    ('ng nx', 'build test lint run run-many affected e2e'),
    ('vite nuxt nuxi next astro svelte-kit', 'build check typecheck generate'),
    ('tsup parcel rollup webpack esbuild', 'build bundle'),
    ('rails', 'test test:system test:all test:models test:controllers assets:precompile'),
    ('rake', 'test spec default assets:precompile'),
    ('artisan', 'test'),
    ('manage.py django-admin django', 'test check'),
    ('uv', 'sync build'),
    ('pip pip3', 'install wheel'),
    ('poetry', 'install build sync'),
    ('bundle', 'install update'),
    ('cmake', '--build --install --workflow'),
    ('meson', 'compile test setup install'),
    ('zig', 'build test'),
    ('lein', 'test check uberjar'),
    ('composer', 'install update test check analyse analyze lint'),
    ('npm pnpm yarn bun', 'run-script ci install test check build lint typecheck'),
):
    for _tool in _names.split():
        _ACTIONS.setdefault(_tool,set()).update(_verbs.split())


def workload_size(words):
    """Match a literal invocation, including ordinary launcher prefixes."""
    args=list(words)
    for _ in range(12):
        if not args:return None
        name=re.sub(r'\.(exe|bat|cmd|phar)$','',args[0].replace('\\','/').split('/')[-1].lower())
        rest=args[1:]
        action=rest[0].lower() if rest else ''
        if name in ('env','command','exec','time','nice','nohup','&') or re.match(r'^\w+=',args[0]):
            args=rest
        elif name=='timeout' and re.fullmatch(r'\d+[smh]?',action):
            args=rest[1:]
        elif (name,action) in (('nice','-n'),('sudo','-u')) and len(rest)>1:
            args=rest[2:]
        elif name=='sudo':
            args=rest
        elif (name,action) in (('bundle','exec'),('uv','run'),('poetry','run'),('pdm','run'),
                                ('pipenv','run'),('pnpm','exec'),('yarn','exec'),('npm','exec')):
            args=rest[1:]
        elif re.fullmatch(r'python[0-9.]*|py|ruby|php[0-9.]*',name):
            if action in ('-c','-r','-e','-'):return None
            args=rest[1:] if action=='-m' else rest
        elif name in ('npx','bunx','uvx') or (name=='uv' and action=='pip'):
            args=rest
        elif name=='node' and '--test' in rest:
            return 'large'
        elif name in ('npm','pnpm','yarn','bun','composer') and action in ('run','run-script') and len(rest)>1 and re.match(
                r'^(test|build|lint|check|typecheck|validate|verify|spec|e2e|ci|coverage)(?:$|[-:_])',rest[1]):
            return 'light' if rest[1]=='lint' else 'regular' if rest[1]=='typecheck' else 'large'
        else:
            if action in ('--help','-h','--version','help','version'):return None
            if action in _ACTIONS.get(name,()):
                if action=='pub' and rest[1:2] not in (['get'],['upgrade']):return None
                if action in ('lint','vet','credo'):return 'light'
                if action in ('check','typecheck','analyze','analyse','clippy','format'):return 'regular'
                return 'large'
            if name in ('gradlew','gradle','mvnw','mvn') and not rest:return None
            for size,commands in _RUNNERS.items():
                if name in commands:return size
            return None
    return None


def workload_text(text):
    try:return workload_size(shlex.split(text.replace('\\','/')))
    except ValueError:return None

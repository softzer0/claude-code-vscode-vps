"""One-time Docker Desktop preference. Never restart Docker or change manual analysis."""
import json
import os
from pathlib import Path
import re
import secrets
import sys


def setting(data):
    obj = json.loads(data)
    if not isinstance(obj, dict):
        raise ValueError('Expected a Docker Desktop settings object')
    if obj.get('UseBackgroundIndexing') is not True:
        return data
    # Keep formatting, unknown fields and the independent SbomIndexing switch.
    result, count = re.subn(rb'("UseBackgroundIndexing"\s*:\s*)true\b', rb'\1false', data)
    if count != 1 or json.loads(result) != dict(obj, UseBackgroundIndexing=False):
        raise ValueError('Unrecognized Docker Desktop settings format')
    return result


def apply(folder, pending, running):
    path = folder / 'settings-store.json'
    if not path.exists():
        return 'No current Docker Desktop settings file. Verify background indexing in General.'
    if path.resolve() != path:
        raise ValueError('Unexpected Docker Desktop settings link')
    old = path.read_bytes()
    new = setting(old)
    if new != old:
        waiting = 'Background indexing change pending. Quit Docker Desktop after checks finish and leave the listener running.'
        if running():
            return waiting
        tmp = path.with_suffix('.' + secrets.token_hex(8) + '.tmp')
        try:
            with tmp.open('xb') as stream:
                stream.write(new)
            if running() or path.read_bytes() != old:
                return waiting
            os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)
    pending.unlink(missing_ok=True)
    return 'Docker Desktop background indexing is off or already at its default.'


def configure(slots, mode=None):
    marker = slots.STATE / 'scout-setup.pending'
    if mode == 'keep':
        marker.unlink(missing_ok=True)
        return 'Keeping the current Docker Desktop indexing setting.'
    if mode == 'off':
        marker.touch(exist_ok=True)
    if not marker.exists():
        return

    def running():
        names = set()
        slots._children(names=names)
        return not names or bool({'com.docker.backend.exe', 'docker desktop.exe'} & names)

    return apply(Path(os.environ['APPDATA']) / 'Docker', marker, running)


if __name__ == '__main__':
    if sys.platform != 'win32' or sys.argv[1:] not in (['off'], ['keep']):
        raise SystemExit('Use scout_setup.py off or keep on Windows.')
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import local_slots
    local_slots.STATE.mkdir(exist_ok=True)
    print(configure(local_slots, sys.argv[1]))

"""Pressure-triggered cache recovery for the local Docker Desktop WSL 2 VM."""
import configparser
import os
from pathlib import Path
import re
import secrets
import subprocess
import threading
import time


STALL = 25
COOLDOWN = 600
PROBE_DELAY = 120

# Fixed inputs only. Nothing from the queue, projects or SSH enters a root command.
READ = 'cat /proc/sys/kernel/osrelease /proc/meminfo /proc/buddyinfo'
DROP = 'echo 1 > /proc/sys/vm/drop_caches'
COMPACT = 'echo 1 > /proc/sys/vm/compact_memory'


def only_desktop(raw):
    # wsl.exe writes UTF-16LE to a pipe on Windows, even without a BOM.
    text = raw.decode('utf-16-le' if b'\0' in raw else 'utf-8-sig').lstrip('\ufeff')
    return text.split() == ['docker-desktop']


def permitted(path):
    config = configparser.ConfigParser(interpolation=None, strict=False, inline_comment_prefixes=('#', ';'))
    try:
        config.read_string(path.read_text(encoding='utf-8-sig'))
    except FileNotFoundError:
        return True
    for section in config.sections():
        for key, value in config[section].items():
            if key == 'automemoryreclaim' and value.strip().lower() == 'disabled':
                return False
            if key == 'pagereporting' and value.strip().lower() in ('false', '0', 'off'):
                return False
    return True


def memory(raw):
    kernel, _, body = raw.replace('\r\n', '\n').partition('\n')
    if 'microsoft' not in kernel.lower() or 'wsl2' not in kernel.lower():
        raise ValueError('Not WSL 2')
    fields = {key: int(value) for key, value in
              re.findall(r'^(\S+):\s+(\d+) kB$', body, re.M)}
    # Cached includes shared memory. Do not count tmpfs or dirty pages as cold.
    clean = max(0, fields['Cached'] - fields['Shmem'] - fields['Dirty'] - fields['Writeback'])
    cold = min(clean, fields['Inactive(file)'])
    # WSL reports contiguous 2 MiB blocks. Only count fragments smaller than
    # that on x64, with the standard 4 KiB pages.
    fragments = 0
    for line in body.splitlines():
        if line.startswith('Node ') and ', zone ' in line:
            fragments += sum(int(n) << order for order, n in enumerate(line.split()[4:13]))
    return cold // 1024, min(fragments // 256, fields['MemFree'] // 1024)


class Reclaimer:
    def __init__(self, state, run, mem, log):
        self.marker = state / 'wsl-reclaim-after'
        self.run, self.mem, self.log = run, mem, log
        self.thread = self.request = self.since = None
        self.next_probe = 0
        self.last = {}

    def tick(self, snapshot, engine, low_cpu, enabled):
        """Only the dispatcher publishes pressure. Never wait for WSL in its loop."""
        now = time.monotonic()
        # A smaller ticket cannot use the next slot during an overdue turn.
        gap = (snapshot.get('reservedMiB') or snapshot['smallestWaitingMiB'] or 0) - snapshot['dispatchBudgetMiB']
        blocked = (enabled is True and low_cpu and gap > 0
                   and snapshot['queueHold'] == 'waiting for memory')
        if not blocked:
            self.since = self.request = None
        else:
            if self.since is None or not self.request or not 0 <= now - self.request[0] <= 10:
                self.since = now
            self.request = (now, snapshot['availableMiB'], gap)
            if now - self.since >= STALL and now >= self.next_probe and not self.busy():
                # Native-only queues may not otherwise poll Docker.
                engine.refresh()
                if engine.ready():
                    self.next_probe = now + PROBE_DELAY
                    self.thread = threading.Thread(target=self._recover, name='wsl-cache', daemon=True)
                    self.thread.start()
        return dict(self.last, enabled=enabled is True, inProgress=self.busy())

    def busy(self):
        return self.thread is not None and self.thread.is_alive()

    def _wsl(self, *args):
        exe = Path(os.environ['SystemRoot']) / 'System32' / 'wsl.exe'
        # Kernel page migration can outlast a normal WSL probe. A timeout
        # kills the CLI, but does not establish whether migration completed.
        timeout = {DROP: 20, COMPACT: 45}.get(args[-1], 10)
        return self.run([str(exe), *args], check=True, stdout=subprocess.PIPE, timeout=timeout).stdout

    def _guest(self, action):
        # WSL distros can share the kernel. Recheck before each operation.
        if action not in (READ, DROP, COMPACT):
            raise ValueError('Unknown WSL operation')
        if not only_desktop(self._wsl('--list', '--running', '--quiet')):
            raise RuntimeError('Docker Desktop is not the sole running distribution')
        if action != READ and not self._pressure():
            raise InterruptedError('Pressure cleared')
        return self._wsl('--distribution', 'docker-desktop', '--user', 'root', '--cd', '/',
                         '--exec', '/bin/sh', '-c', action).decode('ascii')

    def _pressure(self):
        request = self.request
        if request and 0 <= time.monotonic() - request[0] <= 10:
            _, host, gap = request
            if self.mem() < host + gap:
                return gap
        return 0

    def _delay(self, seconds):
        # Persist before the write so that even a timeout or listener reload
        # cannot cause a second immediate eviction.
        until = int(time.time()) + seconds
        temp = self.marker.with_suffix('.' + secrets.token_hex(8) + '.tmp')
        try:
            with temp.open('x', encoding='ascii') as stream:
                stream.write(str(until))
            os.replace(temp, self.marker)
        finally:
            temp.unlink(missing_ok=True)
        self.next_probe = time.monotonic() + seconds
        return until

    def _recover(self):
        try:
            try:
                until = int(self.marker.read_text(encoding='ascii'))
            except FileNotFoundError:
                until = 0
            if until > time.time():
                self.next_probe = time.monotonic() + until - time.time()
                self.last = dict(result='cooldown', retryAt=until)
                return
            if not permitted(Path.home() / '.wslconfig'):
                self.last = dict(result='disabled by WSL configuration')
                return
            cold, fragments = memory(self._guest(READ))
            gap = self._pressure()
            if not gap:
                return
            # If enough free pages are already stranded in small blocks,
            # prefer returning them without disturbing the file cache.
            compact_only = fragments >= max(1536, gap)
            if not compact_only and cold < max(1536, min(4096, gap // 2)):
                self.last = dict(result='little inactive cache', inactiveMiB=cold)
                return
            before = self.mem()
            until = self._delay(COOLDOWN)
            actions, detail = [], {}
            phase = 'compact' if compact_only else 'clean-cache'
            try:
                if not compact_only:
                    self._guest(DROP)
                    actions.append(phase)
                    time.sleep(4)
                    if self._pressure():
                        phase = 'measurement'
                        _, fragments = memory(self._guest(READ))
                    else:
                        fragments = 0
                if fragments >= 1024 and self._pressure():
                    phase = 'compact'
                    self._guest(COMPACT)
                    actions.append(phase)
            except InterruptedError:
                if not actions:
                    raise
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
                # Preserve a successful cache drop even if a later read or
                # compaction timed out. Never repeat a write to find out.
                detail = dict(phase=phase, reason=type(exc).__name__)
            # WSL reports contiguous pages back to the host asynchronously.
            time.sleep(15)
            after = self.mem()
            if after - before < 256:
                until = self._delay(3 * COOLDOWN)
            self.last = dict(result='+'.join(actions) or 'unconfirmed', inactiveMiB=cold,
                             beforeMiB=before, afterMiB=after, retryAt=until, **detail)
            self.log(f'Docker WSL reclaim {self.last["result"]} inactiveMiB={cold} '
                     f'hostBeforeMiB={before} hostAfterMiB={after} retryAt={until}'
                     + (f' {phase}={detail["reason"]}' if detail else ''))
        except InterruptedError:
            self.last = dict(result='pressure cleared')
        except Exception as exc:
            # An unsupported backend or timeout must not block, start or restart Docker.
            self.last = dict(result='unavailable', reason=type(exc).__name__)

"""Compute a conservative SSH account budget once, before granting a login."""
import os
import sys
import time
from pathlib import Path

MIB = 1024 ** 2

def size(total, available, cores, idle):
    # Use at most half the host and leave at least a third of measured headroom.
    memory = int(min(total * .50, available * .65) // 64) * 64
    cpu = int(min(cores * 50, idle * 65))
    if memory < 1280 or cpu < 35:
        raise SystemExit("Insufficient headroom for Remote SSH. Need a 1280 MiB and 35% CPU budget. Retry on a less busy or larger VPS.")
    return memory, cpu, min(1536, max(384, memory // 4))

def sample():
    mem = {}
    for line in Path('/proc/meminfo').read_text().splitlines():
        key, rest = line.split(':', 1)
        if key in ('MemTotal', 'MemAvailable'):
            mem[key] = int(rest.split()[0]) // 1024
    total, available = mem['MemTotal'], mem['MemAvailable']
    cpus = os.sched_getaffinity(0)
    cores = len(cpus)
    groups = Path('/sys/fs/cgroup')
    for parent in (groups, groups/'user.slice'):
        if not parent.is_dir():
            continue
        if parent == groups and not {'cpu','memory','pids'} <= set((parent/'cgroup.controllers').read_text().split()):
            raise SystemExit('Missing cgroup v2 CPU, memory or PID delegation.')
        if (parent/'memory.max').exists():
            cap = (parent/'memory.max').read_text().strip()
            if cap != 'max':
                total = min(total, int(cap)//MIB)
                available = min(available,(int(cap)-int((parent/'memory.current').read_text()))//MIB)
        if (parent/'cpu.max').exists():
            cap, period = (parent/'cpu.max').read_text().split()
            if cap != 'max':
                cores = min(cores, int(cap)/int(period))
    # Exclude I/O wait and stolen time from usable CPU time.
    idle = sum(int(row.split()[4]) for row in Path('/proc/stat').read_text().splitlines()
               if row.startswith('cpu') and row.split()[0][3:].isdigit() and int(row.split()[0][3:]) in cpus)
    return total, available, cores, idle

def measure():
    samples = [sample()]
    start = time.monotonic()
    for _ in range(3):
        time.sleep(1)
        samples.append(sample())
    duration = time.monotonic()-start
    total, free, cores = (min(r[i] for r in samples) for i in range(3))
    idle = (samples[-1][3]-samples[0][3]) / os.sysconf('SC_CLK_TCK') / duration
    idle = max(0, min(idle, cores))
    print(f'Measured {total} MiB total, {free} MiB available, {cores:g} CPU cores, {idle:.2f} idle cores.', file=sys.stderr)
    return size(total, free, cores, idle)

if __name__ == '__main__':
    print(*measure())

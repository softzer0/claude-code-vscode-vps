#!/usr/bin/python3 -IS
"""Claude development guard. Adjust only the inner user slice, never the account."""
import argparse
import os
from pathlib import Path
import re
import subprocess
import time

SERVICE = 'claude-cpu.service'
PERIOD = 4


def target(base, ceiling, idle, cores, available, cpu_wait, mem_wait, io_wait, account_free):
    """Units are % of one core, MiB, and 10-second 'some' PSI percentages."""
    # Idle is measured *after* the current workload. Keep slack for host bursts.
    if (available < 512 or idle < 15 * cores or cpu_wait >= 20
            or mem_wait >= 2 or io_wait >= 10 or account_free < 60):
        return max(1, base * 3 // 4)
    if (available >= 768 and idle >= 40 * cores and cpu_wait < 8
            and mem_wait < 0.5 and io_wait < 3 and account_free >= 80
            and idle >= (ceiling - base) + 20 * cores):
        return ceiling
    return base


def decision(current, wanted, prior, count):
    # Throttle immediately. Require sustained headroom before increasing.
    count = count + 1 if wanted == prior else 1
    return (wanted if wanted < current or count >= 3 else current), wanted, count


def idle_ticks(cpus):
    rows = (r.split() for r in Path('/proc/stat').read_text().splitlines())
    return sum(int(r[4]) for r in rows if r[0] in cpus)


def pressure(name):
    some = Path('/proc/pressure', name).read_text().splitlines()[0].split()
    return float(dict(pair.split('=') for pair in some[1:])['avg10'])


def read_sample(cpus, parent, group):
    def ticks(folder):
        values = dict(row.split() for row in (folder / 'cpu.stat').read_text().splitlines())
        return int(values['usage_usec'])
    return time.monotonic(), idle_ticks(cpus), ticks(parent) - ticks(group)


def measure(cpus, previous, sample, budget):
    duration = sample[0] - previous[0]
    idle = (sample[1] - previous[1]) * 100 / os.sysconf('SC_CLK_TCK') / duration
    # Sibling use (Remote SSH, terminals, editor) as a percentage of the account.
    sibling = max(0, sample[2] - previous[2]) / duration / 10000
    available = next(int(r.split()[1]) // 1024 for r in Path('/proc/meminfo').read_text().splitlines()
                     if r.startswith('MemAvailable:'))
    return (idle, len(cpus), available, pressure('cpu'), pressure('memory'),
            pressure('io'), 100 * (budget - sibling) / budget)


def set_quota(name, value):
    subprocess.run(['/usr/bin/systemctl', '--user', 'set-property', '--runtime',
                    name, f'CPUQuota={value}%'], check=True, timeout=8)


def monitor(name, base, budget):
    account = Path('/sys/fs/cgroup/user.slice') / f'user-{os.getuid()}.slice'
    group = account / f'user@{os.getuid()}.service' / name
    cpus = {'cpu' + str(n) for n in os.sched_getaffinity(0)}
    # A smaller parent always wins. Leave at least 10% for other account work.
    ceiling = max(base, min(budget * 9 // 10, 50 * len(cpus)))
    previous = read_sample(cpus, account, group)
    current, prior, count = base, None, 0
    set_quota(name, base)
    while True:
        time.sleep(PERIOD)
        sample = read_sample(cpus, account, group)
        wanted = target(base, ceiling, *measure(cpus, previous, sample, budget))
        previous = sample
        value, prior, count = decision(current, wanted, prior, count)
        if current != value:
            set_quota(name, value)
            print(f'Claude CPU quota {current}% -> {value}%', flush=True)
            current = value


def unit(name, base, budget):
    if not re.fullmatch(r'[a-z][a-z0-9]*\.slice', name) or not 1 <= base <= budget:
        raise ValueError('Invalid Claude CPU budget')
    return f"""[Unit]
Description=Claude development guard for dynamic CPU allocation
Wants={name}
After={name}
[Service]
ExecStart=/usr/bin/python3 -IS %h/.local/bin/claude-cpu {name} {base} {budget}
ExecStopPost=/usr/bin/systemctl --user set-property --runtime {name} CPUQuota={base}%%
Restart=on-failure
RestartSec=30s
CPUWeight=10
CPUQuota=10%
MemoryMax=48M
TasksMax=8
NoNewPrivileges=yes
[Install]
WantedBy=default.target
"""


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('slice')
    parser.add_argument('base', type=int)
    parser.add_argument('budget', type=int)
    parser.add_argument('--unit', action='store_true')
    args = parser.parse_args()
    definition = unit(args.slice, args.base, args.budget)
    if args.unit:
        print(definition, end='')
    else:
        monitor(args.slice, args.base, args.budget)

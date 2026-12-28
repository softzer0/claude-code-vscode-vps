# Worker pool

The development host owns its SSH queue. Windows, Linux and macOS workers report their free slots, memory estimate, registered projects and supported suites. The first compatible worker with room claims a job under a file lock. Each development host has its own queue. Workers serving several hosts rotate through them and share their own concurrency budget.

## Add a Windows worker

Follow the [Windows setup](Windows-Worker/README.md) on the new PC. Register its SSH alias and the same repository name, origin, profile and memory setting as the submitting host. Reuse existing registration values. Keep worker state private to that PC. Prepared images and special capabilities must be available on each machine that advertises them.

## Linux and macOS setup

Linux runs the listener as a user service. The generated unit restarts it after unexpected exits, including clean exits. An explicit `systemctl --user stop claude-check-worker.service` remains effective. Run setup again to upgrade an unmodified older unit. For an additional signal from a trusted VS Code Remote SSH window on a Windows or Linux worker, see [SSH Queue Wake](SSH-Queue-Wake/README.md).

`Setup-Unix.sh` enables [ClaudeWake](VPS-Setup/ClaudeWake/README.md) for the local user by default. It can use credits to resume paused local Claude sessions after a recorded reset. Add `--skip-claudewake` if this machine only runs checks. Neither choice changes the VPS watcher. The `--check-only` command schedules nothing.

Use a trusted, non-root account with Git, OpenSSH, Python 3.11 or later and a pinned SSH alias that can reach the provisioned development account without an interactive prompt. On Linux prepare rootless Podman as described below. On macOS run Docker Desktop with the local `desktop-linux` context. Check that the worker can sign in from the background service environment. Update the VPS relay before connecting a new macOS worker.

Run these commands from the repository root, substituting your own alias, project name and repository.

```sh
sh Setup-Unix.sh --check-only
sh Setup-Unix.sh --register example-dev sample owner/repository
ssh example-dev '~/.local/bin/local-check workers'
```

The prerequisite check leaves the installation alone. The second command registers the project on the queue host, installs the worker under `~/.local/share/claude-worker` and starts a per-user service. Omit `--register` to join a project registered on the VPS already. Supply its existing profile and budget, for example `sh Setup-Unix.sh example-dev sample owner/repository npm --mib 2048`. The defaults are auto and 3072 MiB. Linux sets its slot ceiling from CPU affinity and cgroup quotas. macOS retains one slot. The Windows worker handles Docker fixture tests, browser layout checks, previews and full-stack database tests.

### Claude Code queue permissions

To let Claude manage a trusted worker across projects, add `--allow-worker-commands` to the Unix install command. The choice persists across upgrades. On an installed worker, run `python3 -I -B -S ~/.local/share/claude-worker/queue_permissions.py enable` or replace `enable` with `disable`. Prerequisite checks never enable permissions.

Use one standalone Bash invocation per tool call. The hook covers the installed `runner.py` queue, priority, scheduling, list, status and submission commands, `worker.py` check, queue and serve, and Linux start, stop, restart and inspection of `claude-check-worker.service` under `systemctl --user`. For example, use `python3 ~/.local/share/claude-worker/runner.py queue --host local`. Actual suite support still depends on the worker. Submit project checks from the [VPS relay](VPS-Setup/README.md#claude-code-queue-permissions).

The opt-in applies in default, accept-edits and auto modes. The hook pins commands to installed paths. Pipelines, chained commands, shell substitutions, other services and unrelated programs keep their usual permission checks. Reopen an existing Claude session if it has cached its hooks.

### macOS

This worker is experimental. The installer verifies Docker Desktop, primes the Node image used for memory readings, runs an offline smoke check and registers a user LaunchAgent. It runs during the logged-in desktop session. Docker Desktop must be running. Inspect the service with `launchctl print "gui/$(id -u)/dev.claude.check-worker"`. After upgrading, wait for work to finish before restarting the agent. To retire it, run `launchctl bootout "gui/$(id -u)/dev.claude.check-worker"` and remove its own `~/Library/LaunchAgents/dev.claude.check-worker.plist` from the login items.

### Linux

This worker is experimental. Use a dedicated unprivileged Linux identity with no access to a Docker socket. Install Python 3.11+, Git, OpenSSH, systemd user services, rootless Podman with delegated cgroup v2 controllers, appropriate subordinate UID and GID ranges and slirp4netns. Test containers use [Podman `--init`](https://docs.podman.io/en/latest/markdown/podman-run.1.html#init) to reap orphaned processes. Install `catatonit` if your Podman package does not include a container init binary. Check that user services persist for the intended period. For unattended operation use a user manager configured to survive logout.

1. Register the repository on the development host. Use the same project ID, repository slug, profile and memory budget everywhere. For example, `local-check register sample owner/repository npm 3072` registers an npm project.
2. Give the worker its own verified OpenSSH alias and key for that development account. Confirm that `ssh example-dev ~/.local/bin/local-check workers` works without an interactive prompt, including from the user service environment. The worker needs no Claude login. Use a separate key per machine. Only grant access to trusted machines because this login has account-level permissions.
3. On the worker, from this repository, run

```sh
python3 Linux-Worker/install.py example-dev sample owner/repository npm --mib 3072
systemctl --user status claude-check-worker.service
```

Repeat the installer to add a project or host. Windows and standalone Linux workers start checks one at a time while measured CPU and memory headroom allow it. The number of running checks can exceed the number of logical processors. Set an optional fixed ceiling with `maxJobs` in the worker's `hosts.json`. Each worker negotiates its slot report with each queue host. Older coordinators accept reports for up to six slots. Update the coordinator to use additional remote slots on larger workers. The Linux worker defaults to `throughput`. Choose `balanced` or `conservative` for more headroom with `python3 ~/.local/share/claude-worker/runner.py mode balanced`. It uses the [same adaptive scheduling rules as Windows](Windows-Worker/README.md#adaptive-scheduling), with CPU readings from its allowed cores, host and cgroup memory limits, and growth estimates from Podman. It polls sooner when a waiting job could use a free slot. The separate on-VPS development fallback stays single-job. The experimental macOS worker retains one slot. Use `systemctl --user restart claude-check-worker.service` after upgrading its code when idle. Image setup for ordinary npm and pnpm checks can require network access. Test execution runs offline. Prepared [runtime profiles](RUNTIMES.md) can run other languages. Docker fixture tests, Windows preview profiles, browser layout runs and the full-stack database suite remain on configured Windows workers.

## Scheduling across machines

Windows and standalone Linux workers learn from their own managed container peaks per repository, execution configuration and suite. The coordinator gets the worker's estimates, including adjustments for optional `--size small` and `--size large` hints. It orders eligible jobs by priority and age. The chosen worker rechecks its own capacity before starting. See [memory estimates and hints](Windows-Worker/README.md#how-the-queue-learns-memory-use). The Linux listener samples Podman while work runs. Both standalone workers [adjust parallelism within checks](Windows-Worker/README.md#parallelism-inside-a-check) as the queue and resource pressure change. A short job with no usable samples retains its starting estimate. The Windows shell hook is separate from the managed worker.

## Inspect and recover

Run `Worker.ps1 Queue` on Windows or `python3 ~/.local/share/claude-worker/runner.py queue` on Linux for one view of the local worker and its registered SSH queues. The command reads each host in parallel on demand. Use `-SshAlias` on Windows or `--host` on Linux followed by a registered alias to focus on one queue, or `local` to skip SSH. A partial report names unavailable hosts. Update their queue scripts if they predate combined reporting.

Each visible job is counted once, even when both a worker and its coordinator report it. The worker reports below the jobs include overlapping counts. Avoid adding those counts to the totals. Look at `hold` and compare `estimateMiB` with the dispatch budget when a job is waiting.

On a development host, `local-check queue` includes jobs on that host and individual checks reported by its workers. Rows starting with `view-` are read-only observations. Their references cannot cancel, reprioritize or inspect the logs of another machine's jobs. Use the originating machine for those operations. `local-check workers` shows the worker summaries and `local-check status JOBID` explains a job submitted on this host.

Windows and Linux send reports on normal outbound SSH polls. They include local jobs and directly observed eligible work from other registered queues. A report can show the task label or folder basename, check category, priority, age, estimated and measured memory, and the reason for waiting. Treat labels as visible to connected hosts. Use non-sensitive names. Command text, full paths, session IDs, control IDs and credentials are excluded from these reports. A label that fails the short-name filter appears as `private`.

Reports can lag by a poll. `last-seen` shows their age. A worker silent for more than two minutes appears offline and its individual observations disappear. Up to 256 observations fit in each worker report, subject to the existing message size limit. `omitted` indicates trimmed rows. Earlier workers supply only aggregate counts.

| Field | Meaning |
|---|---|
| `vpsWaiting` | Jobs queued on this SSH host |
| `vpsRunning` | Jobs with an active lease on this SSH host |
| `localWaiting` | Waiting shells and managed requests on that worker |
| `otherWaiting` | Recent eligible offers from other SSH hosts visible to that worker |
| `running` | Checks running across the worker |
| `hostAvailableMiB` | Physical RAM available on Windows or Linux at the last poll |
| `dispatchBudgetMiB` | Estimated capacity for a new check after growth and scheduling limits |
| `estimateMiB` | Memory estimate for the requested job |
| `reservedMiB` | Estimate of an overdue check with the next turn |

Counts from other machines reveal no commands or project names. Multiple workers can see the same offers, so read each report separately. A waiting job can have enough physical RAM and still be waiting for its turn, CPU headroom or memory for running jobs to grow.

- The coordinator renews each pool claim for five minutes. An expired claim can be taken by another eligible machine. Lease checks prevent late reports from overwriting a newer result. A connection partition can still cause repeated execution, so use checks without external side effects.
- The worker saves results before transmission and retries pending reports on later polls. A matching saved receipt can be replayed on the same machine. Automatic test placement on the development host uses its own separate resource checks.
- To retire a machine, drain its work, stop its service, revoke its individual SSH key on the queue host and remove its local registration. Windows uses `Worker.ps1 Stop`. Linux uses `systemctl --user disable --now claude-check-worker.service`. Do not copy a worker's state directory to another machine.

## Future hardening

Single-use enrollment invitations, per-worker SSH command restrictions and repository-specific transport credentials need separate implementation. Worker IDs identify a listener for scheduling. SSH keys establish trust. Validate a new Linux environment with a small job before adding a large project.

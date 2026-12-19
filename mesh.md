# Worker pool

The development host owns its SSH queue. Windows and Linux workers poll it with their free slots, memory estimate, registered projects and supported suites. The first compatible worker with room claims a job under a file lock. Each development host has its own queue. Workers serving several hosts rotate through them and share their own concurrency budget.

## Add a Windows worker

Follow the [Windows setup](Windows-Worker/README.md) on the new PC. Register its SSH alias and the same repository name, origin, profile and memory setting as the submitting host. Reuse existing registration values. Keep worker state private to that PC. Prepared images and special capabilities must be available on each machine that advertises them.

## Add a Linux worker

This worker is experimental. Use a dedicated unprivileged Linux identity with no access to a Docker socket. Install Python 3.11+, Git, OpenSSH, systemd user services, rootless Podman with delegated cgroup v2 controllers, appropriate subordinate UID and GID ranges and slirp4netns. Check that user services persist for the intended period. For unattended operation use a user manager configured to survive logout.

1. Register the repository on the development host. Use the same project ID, repository slug, profile and memory budget everywhere. For example, `local-check register sample owner/repository npm 3072` registers an npm project.
2. Give the worker its own verified OpenSSH alias and key for that development account. Confirm that `ssh example-dev ~/.local/bin/local-check workers` works without an interactive prompt, including from the user service environment. The worker needs no Claude login. Use a separate key per machine. Only grant access to trusted machines because this login has account-level permissions.
3. On the worker, from this repository, run

```sh
python3 Linux-Worker/install.py example-dev sample owner/repository npm --mib 3072
systemctl --user status claude-check-worker.service
```

Repeat the installer to add a project or host. The Linux service uses one slot. Use `systemctl --user restart claude-check-worker.service` after upgrading its code when idle. Image setup for ordinary npm and pnpm checks can require network access. Test execution runs offline. Prepared [runtime profiles](RUNTIMES.md) can run other languages. Docker fixture tests, Windows preview profiles, browser layout runs and the full-stack database suite remain on configured Windows workers.

## Inspect and recover

Use `local-check workers` on the queue host to see the machine ID, state, occupied slots, estimated spare capacity and last contact. `local-check status JOBID` includes the assigned worker or compatible candidates. A worker silent for more than two minutes appears offline. Remaining capacity is an estimate and depends on other workloads.

- The coordinator renews each pool claim for five minutes. An expired claim can be taken by another eligible machine. Lease checks prevent late reports from overwriting a newer result. A connection partition can still cause repeated execution, so use checks without external side effects.
- The worker saves results before transmission and retries pending reports on later polls. A matching saved receipt can be replayed on the same machine. Automatic test placement on the development host uses its own separate resource checks.
- To retire a machine, drain its work, stop its service, revoke its individual SSH key on the queue host and remove its local registration. Windows uses `Worker.ps1 Stop`. Linux uses `systemctl --user disable --now claude-check-worker.service`. Do not copy a worker's state directory to another machine.

## Future hardening

Single-use enrollment invitations, per-worker SSH command restrictions and repository-specific transport credentials need separate implementation. Worker IDs identify a listener for scheduling. SSH keys establish trust. Validate a new Linux environment with a small job before adding a large project.

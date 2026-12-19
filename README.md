# Claude Code Dev VPS

Develop over VS Code Remote SSH on a small Linux server. Send expensive tests and builds to a Windows PC or a trusted Linux worker. Keep the commit, progress and result available to the Claude Code session that requested the work.

This is an independent project. The scripts provision a development account and run checks. They do not deploy application code.

## Try it

Follow the [setup guide](START-HERE.md) to prepare Docker Desktop, provision a development account and register a repository. In a clean checkout on that host, try the following commands.

```sh
local-check workers
local-check test
local-check status
```

The worker pulls committed source over SSH. Your branch can stay local to the development VPS. A job receipt identifies the commit and suite. Claude can keep editing while the check runs.

| Need | Command in the remote checkout |
| --- | --- |
| Prioritize an independent result | `local-check build --wake` |
| Inspect a failure | `local-check logs JOBID` |
| Review missed results | `local-check inbox` |
| Mark a reviewed result as read | `local-check ack JOBID` |
| Take over a known job in the same repository | `local-check follow JOBID` |
| Run a Docker integration test | `local-check docker path/to/service.docker.test.ts` |
| List prepared language runtimes | `local-check run` |

The inbox, acknowledgement and follow commands use the active Claude Code session ID. In a regular SSH terminal use `local-check status JOBID`. The [worker guide](Windows-Worker/README.md) explains how the queue handles retries, limits and test selection.

## Components

- [VPS provisioning](VPS-Setup/README.md) creates a dedicated development account, sets resource limits and installs the queue, hooks and shared instructions.
- [Worker pool](mesh.md) connects Windows and Linux machines through outbound SSH. A worker can serve more than one development host. Extra workers are optional.
- [Prepared runtimes](RUNTIMES.md) run project-specific commands from an existing Linux container image, including toolchains beyond JavaScript and Python.
- [Browser helper](SSH-Browser-Sign-In/SETUP.md) supports interactive sign-in from a Remote SSH workspace.
- [Project previews](Windows-Worker/project-previews/README.md) run approved previews on Windows.
- [Roadmap](ROADMAP.md) tracks experiments for reconnecting the official editor panel to a live background conversation. Closing the editor can interrupt that conversation today. Already submitted jobs have an independent lifetime.

## Trust and limits

Use only trusted repositories, operators and SSH accounts. Workers execute source from the registered host. A commit ID identifies the requested revision and cannot establish that an untrusted host supplied safe code. Workers sharing an SSH login share its account permissions. Keep keys, service credentials and local worker state out of Git.

The worker uses disposable Linux containers. Prepared runtimes run offline. Standard package installation and explicitly approved fixture networks can have network access. A privileged Docker socket is never required inside a job. The standalone Linux worker is experimental and requires rootless Podman and cgroup v2. Test it on a development machine before relying on it.

## Development

With Python 3.11 or newer and Node.js 22 or newer, run the offline suites from the repository root.

```sh
python VPS-Setup/test_worker.py
python VPS-Setup/test_relay.py
python VPS-Setup/test_guard.py
python VPS-Setup/test_policy.py
python VPS-Setup/test_format.py
python Windows-Worker/project-previews/test_stage.py
node --test SSH-Browser-Sign-In/source/test/session.test.js
```

[MIT license](LICENSE). The included extension retains its own [MIT notice](SSH-Browser-Sign-In/source/LICENSE).

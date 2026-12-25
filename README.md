# Claude Code for VS Code on a VPS

Open a project on a Linux VPS with **VS Code Remote SSH** and use the **Claude Code extension** in that window. Claude edits the remote checkout. A Windows, Linux or macOS worker can run its tests and builds, then send the results back to the conversation that requested them.

The [VPS installer](VPS-Setup/README.md) creates a dedicated development account and sets editor limits and Claude instructions. The queue keeps running if the editor closes. Keeping the Claude conversation itself running is [future work](ROADMAP.md).

This is an independent project. The scripts provision a development account and run checks. They do not deploy application code.

## What happens automatically

**First Remote SSH connection.** The VPS waits for VS Code Server, then uses its extension CLI to install [Claude Code by Anthropic](https://marketplace.visualstudio.com/items?itemName=anthropic.claude-code) and the bundled [SSH Browser Sign-In helper](SSH-Browser-Sign-In/SETUP.md) for that Linux user. Allow a minute for detection and time for the download. If the window opened before installation completed, reload it once. Other SSH hosts keep their settings. Use `-SkipClaudeCode` on either VPS installer to skip both remote extensions.

**Every trusted Remote SSH window.** The helper checks the remote user's [Claude login status](https://code.claude.com/docs/en/cli-reference). If the default account is signed out, it opens the integrated browser through the remote connection. Confirm the host and complete authorization yourself. The helper skips existing logins, alternative providers and uncertain status. Set `"sshBrowserSignin.autoLogin": false` in remote settings to use the manual command instead.

**[ClaudeWake](VPS-Setup/ClaudeWake/README.md)** is on by default and can resume paused sessions after a usage limit resets. This can use credits.

### Usage pacing

**Enabled by default on the VPS.** Run `claude-usage` in the remote terminal to see the five-hour and weekly balances, UTC reset times and suggested pace. Claude uses the tighter of the two budgets and shares it across active sessions on that machine. Live busy sessions count throughout a stall. Quiet sessions keep their share for 30 minutes after a message, or longer while waiting on a queued or running check. A passive GitHub watcher does not extend that period. Use `claude-usage --activity` to see which sessions count and why. These estimates guide Claude's work without enforcing a quota.

Run `claude-usage --disable-pacing` to stop the checks and guidance for your VPS login. Run `claude-usage --enable-pacing` to turn them back on. The setting survives upgrades and leaves ClaudeWake and resource safeguards unchanged. See [how usage is measured](VPS-Setup/README.md#claude-plan-usage).

## Try it

Choose the [Windows setup](Windows-Worker/README.md) or [Linux and macOS setup](mesh.md), then follow the [setup guide](START-HERE.md) to provision a development account and register a repository. On Linux or macOS, use `Setup-Unix.sh` for the worker and PowerShell 7 (`pwsh`) for VPS provisioning.

Windows users can [place worker state, temporary files and build caches on a separate drive](Windows-Worker/README.md#separate-build-storage-on-windows) while keeping repositories in place.

In the VS Code terminal of the remote checkout, try the following commands.

```sh
local-check workers
local-check test
local-check status
```

The worker pulls committed source over SSH. Your branch can stay local to the development VPS. For new projects the [automatic runtime](RUNTIMES.md) recognizes Node.js, Python, Go and Rust conventions. The first job prepares dependencies. Source-only changes can reuse the cached image. Claude can keep editing while the check runs.

| Need | Command in the remote checkout |
| --- | --- |
| Give a [memory hint](Windows-Worker/README.md#how-the-queue-learns-memory-use) for a focused test or heavy build | `local-check test --size small` or `local-check build --size large` |
| Set [queue priority](Windows-Worker/README.md#direct-test-order-across-sessions) from 0 to 100 (default 50, higher first) | `local-check test --priority 90` |
| View and reorder waiting jobs across sessions | `local-check queue` then `local-check priority JOBID 80` |
| Receive an independent result as soon as it finishes | `local-check build --wake` |
| Stop a new run on its first recognized test failure | `local-check test --fail-fast` or `local-check check --fail-fast` |
| Inspect a failure | `local-check logs JOBID` |
| Review missed results | `local-check inbox` |
| Mark a reviewed result as read | `local-check ack JOBID` |
| Take over a known job in the same repository | `local-check follow JOBID` |
| Run a Docker integration test | `local-check docker path/to/service.docker.test.ts` |
| List prepared language runtimes | `local-check run` |

The inbox, acknowledgement and follow commands use the active Claude Code session ID. In a regular SSH terminal use `local-check status JOBID`. The [worker guide](Windows-Worker/README.md) explains how the queue handles retries, limits and test selection.

## Components

- [VPS provisioning](VPS-Setup/README.md) creates a dedicated development account, sets resource limits and installs the queue, hooks and shared instructions.
- [Worker pool](mesh.md) connects Windows, Linux and macOS machines over outbound SSH. A worker can serve several development hosts.
- [GitHub watcher limits](VPS-Setup/README.md#github-watcher-limits) keep background monitoring within the VPS budget while allowing one-shot issue, PR and CI queries.
- [Runtimes](RUNTIMES.md) handle first-run setup and support operator-defined images for other toolchains.
- [Browser helper](SSH-Browser-Sign-In/SETUP.md) supports interactive sign-in from a Remote SSH workspace.
- [Project previews](Windows-Worker/project-previews/README.md) run approved previews on Windows.
- [Roadmap](ROADMAP.md) tracks experiments for reconnecting the official editor panel to a live background conversation. Closing the editor can interrupt that conversation today. Already submitted jobs have an independent lifetime.

## Trust and limits

Use only trusted repositories, operators and SSH accounts. Workers execute source from the registered host. A commit ID identifies the requested revision and cannot establish that an untrusted host supplied safe code. Workers sharing an SSH login share its account permissions. Keep keys, service credentials and local worker state out of Git.

The worker runs checks in disposable Linux containers. Preparing dependencies and explicitly approved fixture networks can require network access. Automatic test containers run offline without the host Docker socket. Linux and macOS workers are experimental. Test them on a development machine before relying on them.

## Development

With Python 3.11 or newer and Node.js 22 or newer, run the offline suites from the repository root.

```sh
python VPS-Setup/test_worker.py
python VPS-Setup/test_auto.py
python VPS-Setup/test_onboarding.py
python VPS-Setup/test_relay.py
python VPS-Setup/test_guard.py
python -m unittest discover -s VPS-Setup -p "test_usage.py"
python VPS-Setup/test_policy.py
python VPS-Setup/test_format.py
python Windows-Worker/project-previews/test_stage.py
node --test SSH-Browser-Sign-In/source/test/session.test.js SSH-Browser-Sign-In/source/test/auth.test.js
```

[MIT license](LICENSE). The included extension retains its own [MIT notice](SSH-Browser-Sign-In/source/LICENSE).

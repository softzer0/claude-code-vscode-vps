# Claude Code for VS Code on a VPS

Use the [official Claude Code extension](https://marketplace.visualstudio.com/items?itemName=anthropic.claude-code) in a VS Code Remote SSH window. Claude edits the checkout on your Linux VPS. A separate worker can run tests and builds on a more powerful machine and return results to the requesting session.

**[Start here](START-HERE.md)** to provision a dedicated development account, connect VS Code and run your first check. The branch can stay on the VPS without a push.

## What happens automatically

- **[Browser sign-in](SSH-Browser-Sign-In/SETUP.md)** opens in the trusted Remote SSH window when the remote account needs authorization.
- **[Usage pacing](VPS-Setup/README.md#claude-plan-usage)** is on by default and suggests how active sessions can share the five-hour and weekly budgets. The guide explains how to check or disable it.
- **[ClaudeWake](VPS-Setup/ClaudeWake/README.md)** is on by default and can ask paused sessions to continue after a limit resets. This can spend credits.

Queued checks continue after you close VS Code. Closing the window can interrupt Claude itself. See the [roadmap](ROADMAP.md) for session recovery plans.

## Guides

[AntigravityWake](AntigravityWake/README.md) optionally adds quota pacing and targeted recovery to Google Antigravity in VS Code on Windows and Linux.

| Task | Documentation |
| --- | --- |
| Prepare a VPS | [Provisioning and resource limits](VPS-Setup/README.md) · [GitHub watchers](VPS-Setup/README.md#github-watcher-limits) |
| Connect a worker | [Windows](Windows-Worker/README.md) · [Linux and macOS](mesh.md#linux-and-macos-setup) · [Worker pool](mesh.md) |
| Guide a local coding assistant | [Copyable queue prompt and examples](Windows-Worker/LOCAL-ASSISTANTS.md) |
| Run checks | [Submit a job](Windows-Worker/README.md#submit-from-a-remote-terminal) · [Runtimes](RUNTIMES.md) · [Docker tests](Windows-Worker/README.md#named-docker-integration-tests) · [Project previews](Windows-Worker/project-previews/README.md) |
| Manage the queue | [Priority](Windows-Worker/README.md#direct-test-order-across-sessions) · [Memory estimates](Windows-Worker/README.md#how-the-queue-learns-memory-use) · [Notifications](Windows-Worker/README.md#session-notifications) · [Failure logs](Windows-Worker/README.md#inspect-a-failure-from-the-submitting-host) |
| Configure Windows storage | [Separate drive](Windows-Worker/README.md#separate-build-storage-on-windows) · [Docker indexing and test storage](Windows-Worker/README.md#docker-indexing-and-test-storage) · [Memory recovery](Windows-Worker/README.md#docker-memory-recovery) |

## Trust and limits

Workers execute code supplied by registered hosts. Use trusted repositories and SSH accounts, and keep credentials and local worker state out of Git. See the [worker trust model](Windows-Worker/README.md#trust) before enrolling a machine.

Linux and macOS workers are experimental. This independent project provisions development environments and runs checks. It does not deploy application code.

## Development

<details>
<summary>Run the offline test suites</summary>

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

</details>

[MIT license](LICENSE). The included extension retains its own [MIT notice](SSH-Browser-Sign-In/source/LICENSE).

# Claude Code for VS Code on a Linux VPS

## 1. Prepare SSH

Every fresh VPS gets a **new claudedev account** with a unique SSH key. The administrator is used once to create that account. Never use a production deployment login for this. Use one developer per VPS and sign in to services individually. Anyone with the same Linux login can access its saved sessions.

Use PowerShell 7, OpenSSH with a running SSH agent, VS Code 1.151 or later and Microsoft Remote - SSH. For Windows prepare the [local worker](../Windows-Worker/README.md) first. From Linux or macOS use `pwsh` for the VPS provisioning commands and [Setup-Unix.sh](../mesh.md) for the worker. No Linux desktop on the server is needed. Use a private, trusted development host with x64 or ARM64 Linux, glibc, OpenSSH, Bash, systemd with user sessions and delegated cgroup v2 CPU, memory and PID controllers. The administrator must already have SSH access as root or with noninteractive sudo. No SSH daemon or firewall changes are made.

On a minimal Ubuntu 24.04 server, install missing prerequisites once in the administrator terminal before continuing. Review package changes first.

```bash
apt-get update
apt-get install git curl ca-certificates python3 tar xz-utils gpgv passwd openssh-client dbus-user-session libpam-systemd podman catatonit uidmap slirp4netns fuse-overlayfs tmux
```

Add two entries in your local ~/.ssh/config. Use a new pair of aliases for each host. The developer key filename must match its alias followed by -ed25519. Leave that key absent so the installer can generate it. Replace the example host and admin key.

```sshconfig
Host example-admin
    HostName your-server.example
    User root
    IdentityFile ~/.ssh/existing-admin-key
    IdentitiesOnly yes
    ForwardAgent no

Host example-dev
    HostName your-server.example
    User claudedev
    IdentityFile ~/.ssh/example-dev-ed25519
    IdentitiesOnly yes
    ForwardAgent no
```

Use [rootless Podman](https://docs.podman.io/en/latest/markdown/podman.1.html) with subordinate user and group IDs for VPS jobs. If it is missing or fails, processing falls back to Windows. No access to a Docker daemon is needed on the VPS.

## 2. Create the account and install the guard, tools and queue

Verify the host fingerprint with your provider on the first connection. Review the setup scripts. Register only servers you trust to provide executable code for the Windows Docker worker.

```powershell
Set-Location .\VPS-Setup
$target = 'example-dev'
ssh example-admin 'whoami && uname -m && git --version'
.\New-DevVps.ps1 -AdminAlias example-admin -SshAlias $target
```

Choose a passphrase for the new key and load it when prompted. Only the public key goes to the VPS. The installer refuses existing accounts, groups, homes and key files. It creates a private home and gives claudedev no other groups. The Base step checks identity, sudo and Docker access, verifies the resource guard, installs Node 22.24.0, npm, pnpm 10.29.1 and GitHub CLI if missing, then adds local-check and Claude instructions. Windows also registers the SSH alias with the worker. On Linux and macOS, return to the repository root and run `sh Setup-Unix.sh --register example-dev sample owner/repository` with the actual project details.

If setup stops after account creation, keep the administrator session open. Check `ssh example-dev id` and ensure only claudedev appears. Load the new key with `ssh-add "$HOME\.ssh\example-dev-ed25519"` if needed. After resolving the error, resume with `.\Setup-Vps.ps1 -SshAlias $target -Step Base` and `..\Windows-Worker\Worker.ps1 Register -SshAlias $target`. Never grant sudo or Docker access to resolve a guard failure.

### Claude Code queue permissions

For a trusted development account, add `-AllowWorkerCommands` to `New-DevVps.ps1` or to `Setup-Vps.ps1` with the Relay, Base or All step. This lets Claude use the installed `local-check`, `local-stage` and `local-format` across projects. This includes submitting and cancelling jobs, changing priorities, registering projects, starting and stopping previews and writing formatted files. Internal worker messages stay private. The [Unix worker opt-in](../mesh.md#claude-code-queue-permissions) is separate.

Use standalone commands such as `local-check queue` or `local-check check --priority 80 --size large`. Shell chains and unrelated commands retain their normal checks. On a provisioned account run `python3 -I -B -S ~/.local/share/claude-checks/queue_permissions.py enable` or substitute `disable` to withdraw the permission. An upgrade preserves your choice.

### CPU allocation while you work

Guard enables `claude-cpu.service` under the SSH login. Every four seconds it samples spare CPU, available memory, CPU use by other processes in the account, and Linux pressure counters for CPU, memory and I/O. Three consecutive healthy samples allow Claude to use up to 90% of the account CPU budget. Moderate load returns it to 65%. Under pressure it drops to three quarters of that baseline on the next sample. The outer account limit, memory limits and task count stay fixed.

Check `systemctl --user status claude-cpu.service` and `systemctl --user show claudedev.slice -p CPUQuotaPerSecUSec`. Run `systemctl --user disable --now claude-cpu.service` to restore the fixed baseline. Running Guard again re-enables it.

### Claude plan usage

After signing in to Claude Code in VS Code, run `claude-usage` in the remote terminal to see the shared five-hour and weekly balances, UTC resets and suggested pace. The Guard step installs this command and the global instructions. Rerun Guard to update an existing dedicated account. SessionStart reads only the local cache and asks Claude to check when needed.

The command uses the official remote extension's bundled binary and its experimental `get_usage` request. It sends no chat prompt. A private cache is shared for up to five minutes per Linux login and expires at reset. Unsupported logins, insufficient memory or an incompatible extension can leave limits unknown. Compare with `/usage` in VS Code. No timer runs and no wake schedule changes.

Pacing is enabled by default. Run `claude-usage --disable-pacing` to stop automatic checks and recommendations for this Linux login. Run `claude-usage --enable-pacing` to restore them. Both work without a network request. The preference survives reinstallation. It leaves ClaudeWake and the resource guard unchanged.

The helper divides each remaining window equally among active interactive sessions on this machine. It counts the calling session, live parents marked busy and live parents with messages in the last 30 minutes, including their subagents. The grace period covers temporary stalls and can count recently idle tabs. Only queued or running checks extend an idle session's share beyond the grace period. A GitHub watcher can keep listening indefinitely. Its session counts again when Claude resumes work. Run `claude-usage --activity` to see a short session hash and the reason for each share without querying the account. It checks process start times and recent transcript tails locally. It never stores messages. A parent and its agents take one share together. Other machines sharing the same login are outside the count.

The guard rejects common expensive Bash searches, unrestricted directory walks, excessive parallelism and broad Grep or Glob requests. Prefer `git grep -F` with scoped paths or query selected fields directly. These checks are best effort. Keep the systemd account limits enabled.

Conserve when either per-session share is at most 20 percentage points or the remaining account percentage falls below 65% of the remaining time percentage. At five points or less per session, checkpoint before optional work. These are advisory defaults.

On Windows, run `python -I .\VPS-Setup\claude-usage.py` from the checkout with the official VS Code extension installed. This is an on-demand command with no scheduler. With a custom gateway, `--subscription` explicitly inspects the separate saved Claude.ai login. Its balance does not determine the gateway's budget.

### GitHub for private repositories

Run this once per Linux login if needed. This uses [GitHub CLI sign-in](https://cli.github.com/manual/gh_auth_login) and [configures Git over HTTPS](https://cli.github.com/manual/gh_auth_setup-git). An existing active account is reused. Confirm the printed identity. No test commits or pushes are required.

```powershell
.\Setup-Vps.ps1 -SshAlias $target -Step GitHubLogin
```

If you prefer a personal token, use an interactive SSH Bash terminal with shell tracing off. Use the least access needed. Avoid pasting a token in chat, a command argument, a tracked file or an environment file. Use one sign-in method. GitHub CLI can store the token in plain text when no credential store is available. The file must stay private to the user.

```bash
set +x
umask 077
read -rs -p 'GitHub token (hidden) ' token
printf '\n'
printf '%s' "$token" | gh auth login --hostname github.com --git-protocol https --with-token
unset token
if test -f ~/.config/gh/hosts.yml; then chmod 600 ~/.config/gh/hosts.yml; fi
gh auth setup-git --hostname github.com
gh api user --jq .login
gh api repos/OWNER/REPOSITORY --jq .permissions.push
```

Replace the last repository with your own. A false value means read-only access for that account. The installer preserves existing hooks, adds ~/.local/bin to ~/.bashrc and adds a Claude [SessionStart hook](https://code.claude.com/docs/en/hooks) for noninteractive shells. In a fresh session check `command -v gh node pnpm local-check local-format`. No alias or separate token file is needed. Existing Claude and VS Code settings are backed up beside the files before changes. Review any custom wrapper or JSON with comments manually if setup stops.

### Optional repository webhook access

Base installs `gh` if missing. The forwarding extension is separate. Reuse the existing GitHub login when it can manage repository webhooks. Git push access and listing hooks alone do not establish that permission.

- The [GitHub account](https://docs.github.com/en/webhooks/using-webhooks/creating-webhooks#creating-a-repository-webhook) needs permission to manage webhooks, normally repository owner or admin access.
- For a [fine-grained token](https://docs.github.com/en/rest/repos/webhooks#create-a-repository-webhook), select only the repositories to monitor and set **Repository permissions > Webhooks > Read and write**. This covers creating the forwarder and removing its own hook.
- For a [classic token or OAuth login](https://docs.github.com/en/apps/oauth-apps/building-oauth-apps/scopes-for-oauth-apps), existing `repo` access covers repository hooks, as does `public_repo` for public repositories. The narrower `admin:repo_hook` scope covers the full hook lifecycle. No organization webhook scope is needed for a repository.

If access is unavailable, keep bounded polling or use one-shot reads. Setup never expands token permissions or creates GitHub hooks.

## 3. Prepare a checkout

In the remote terminal, use a new directory such as ~/development/project. Clone your own repository. Do not copy credentials from another server. The optional Development.code-workspace template expects a project directory named project next to it. Change that relative folder name if needed. Its browser preferences apply only to this workspace.

Register the repository in [the Windows worker](../Windows-Worker/README.md) using the owner and repository name. If the PC has no checkout, omit the local path. To use a large VPS independently, you can register the same mapping locally on the VPS with `local-check register project owner/repository npm 3072`. Register on Windows too for overflow. In the remote checkout, use `local-check capacity` to inspect live headroom. The installer never enrolls a second machine without your action.

## 4. Open the workspace and sign in

Connect through VS Code Remote SSH using the development alias. Base and All enable two independent features on this user account.

- **Claude Code.** After the first connection installs stable VS Code Server, a user timer runs the server's [extension CLI](https://code.visualstudio.com/docs/configure/command-line) to install `anthropic.claude-code` from the Marketplace and the checksum-verified [SSH Browser Sign-In helper](../SSH-Browser-Sign-In/SETUP.md). It preserves existing browser choices, defaults to remote proxying and workspace storage, and stops the timer after verification. Allow a minute for detection plus download time. Reload the first window once if necessary. Each trusted window checks the default remote account and opens an integrated login tab only if signed out. Finish authorization in that tab. Disable automatic login with `"sshBrowserSignin.autoLogin": false` in remote settings.
- **[ClaudeWake](ClaudeWake/README.md).** A per-user timer checks for recorded usage resets every minute. It needs no login at installation. Eligible paused sessions can receive a continuation request and use credits after a verified reset. Existing timers are retained.

Use `-SkipClaudeCode` or `-SkipClaudeWake` with New-DevVps.ps1 or Setup-Vps.ps1 to skip that feature. These switches leave existing installations alone. To install either separately use `./Setup-Vps.ps1 -SshAlias $target -Step ClaudeCode` or `-Step ClaudeWake`. Local workers have their own watcher. To skip it, pass `--skip-claudewake` to Setup-Unix.sh or `-SkipClaudeWake` to Setup-Windows.ps1.

The extension installer requires the default stable VS Code Server location and Marketplace access from the VPS. It stops retrying after three unsuccessful attempts. Inspect `journalctl --user -u claude-editor-install.service -n 30`, resolve connectivity or policy issues and rerun the ClaudeCode step. If needed follow the manual installation instructions in the helper guide. Review preferences.example.json before merging preferences into ~/.claude/settings.json. Keep existing hooks and account credentials intact.

## 5. Optional plugins

From PowerShell in VPS-Setup, `./Setup-Vps.ps1 -SshAlias $target -Step Plugins` installs six user plugins from their marketplaces. Review install-plugins.sh first. The list includes Figma, Frontend Design, SEOcc, Unslop Anything, Humanizer and Modern Web Guidance. Each service requires its own authorization. Use the Verify step to check the installed plugins and login state. The All step includes the plugins. Base works without them.

### Optional shared MCP runtime

Guard installs `~/.local/bin/claude-mcp-pool` and its Node host. Only opt in a trusted Node server that can create a **new independent server for every connection**. Most stdio commands cannot do this. Leave them unchanged. Use Node 22.15+ with `module.registerHooks` support.

A compatible ES module exports an async factory that takes `{ stdin, stdout, env, cwd, version }` and returns a handle with `close()`. It must use the supplied streams, keep all dialogs, approvals and client state on the instance, and never depend on Claude's session ID or messaging socket. Audit the module and its dependencies for shared mutable state, process-wide handlers and writes to global environment variables. Keep the module and its locked dependencies in a trusted, versioned directory outside the checkout.

For a reviewed server whose usual command is `node /absolute/server.mjs`, set its MCP configuration as follows. Substitute the actual login path, version, factory and the digest from `sha256sum /absolute/server.mjs`.

```json
{
  "command": "/home/claudedev/.local/bin/claude-mcp-pool",
  "args": ["--sha256", "<64 lowercase hex digits>", "--version", "1.0.0",
           "--factory", "startStdioServer", "--", "node", "/absolute/server.mjs"]
}
```

For an audited bundled CLI with a private factory, `--footer` before `--` accepts the exact final line that starts its CLI. The host replaces only that line in memory with a factory export. Supply the original command and arguments after `--`. A changed entry digest stops startup until reviewed. Recheck the configuration after plugin upgrades.

For repeated installs keep an optional, private `VPS-Setup/mcp-profiles.local.json` next to the setup script on your provisioning machine. Guard and Plugins apply matching entries if the plugin is already installed. The helper checks the plugin version directory, original command, arguments and entry digest before changing just that server. Unlisted plugins and missing versions are skipped. The local profile stays out of Git. An example for a plugin whose command is `node ${CLAUDE_PLUGIN_ROOT}/server.mjs mcp` follows.

```json
[
  {
    "plugin": "marketplace/plugin/1.0.0",
    "server": "example",
    "module": "server.mjs",
    "args": ["mcp"],
    "version": "1.0.0",
    "factory": "startStdioServer",
    "sha256": "<64 lowercase hex digits>"
  }
]
```

For a private factory include a `footer` string. For a later install, pipe this file into `~/.local/bin/claude-mcp-pool --configure` on the SSH host. Use `--restore` with the same file before removing the entry to switch back.

Only sessions using the same Unix login, checkout, guarded slice, command, version and matching environment share a host. Claude's session-specific messaging credentials are removed. Each client has a separate Unix socket connection, with no TCP listener. Sharing assumes a trusted account. A process crash can affect every attached client. A broken connection never replays a request. The host exits three seconds after the final client disconnects.

The launcher reuses an existing host first. For a new one, it waits up to eight seconds for a slot and connection. Imports run one at a time per login. A launch needs 320 MiB of headroom below the lower of the Claude memory limits, 512 MiB available on the host and less than 5% memory pressure over ten seconds. While starting, it stops an unattached host if headroom falls below 96 MiB or host availability drops below 384 MiB, if pressure rises, or if the launch times out. It never starts a second private server on failure. If MCP is deferred, Claude can continue without that integration. Reconnect it when there is room.

Reconnect the MCP server in each Claude session to adopt changes. Check the sockets in `/run/user/$(id -u)/claude-mcp`. To opt out restore the original MCP command and reconnect.

## 6. Check protection before resuming work

The administrator step measures the lowest available RAM over four samples in three seconds and estimates idle CPU from /proc/stat. It accounts for CPU affinity and existing parent CPU and RAM limits. It sizes the dedicated [systemd user slice](https://man7.org/linux/man-pages/man5/user@.service.5.html) **once during provisioning**. Every SSH window, VS Code Server process, terminal, extension and Claude session under that user shares one budget. Multiple windows do not multiply it.

| Limit | Provisioning policy |
| --- | --- |
| RAM | Lower of 50% of total and 65% of available memory, rounded down to 64 MiB |
| CPU | Lower of 50% of available CPU capacity and 65% of measured idle CPU. 100% represents one core |
| Memory pressure | Starts at 80% of the hard cap. Swap for this group is disabled |
| Tasks | One per 4 MiB of the budget, bounded to 384 through 1536 |
| Minimum | Stop before creating the account when the budget is below 1280 MiB or 35% of one CPU |

These are conservative defaults. A 4 GiB host with 3 GiB available and two idle cores gets 1984 MiB and one core for the account. Persistent settings live under /etc/systemd/system/user-UID.slice.d/90-claude-dev.conf. The user setup verifies actual [cgroup resource controls](https://man7.org/linux/man-pages/man5/systemd.resource-control.5.html) before installing the tools. It stops if delegation is missing or the limits disagree. Running out of memory can terminate work in this account. Services outside this slice and future changes to server load remain independent.

Save and reload the SSH window. Start a new Claude session. For the Claude GUI process tree, claudedev.slice further limits RAM to 60% of that account budget up to 4 GiB, CPU to a 65% baseline within that CPU budget and tasks to half the limit up to 512. In a remote terminal check `cat /proc/self/cgroup` and `systemctl show "user-$(id -u).slice" -p MemoryMax -p MemoryHigh -p CPUQuotaPerSecUSec -p TasksMax`. Standalone CLI users can run `~/.local/bin/claude-limited claude` when installed.

The guard adds instructions in ~/.claude/CLAUDE.md and a PreToolUse Bash hook in ~/.claude/settings.json. The hook recognizes common heavy commands and skips ordinary search strings, quoted message bodies and simple Python fixture edits. It is a resource safeguard with limited shell parsing. Keep automatic tasks disabled. Run `python -B test_guard.py` on Windows to check the command fixtures without executing their contents. Keep credentials and deployment groups away from this user.

### GitHub watcher limits

For development, prefer [GitHub CLI webhook forwarding](https://docs.github.com/en/webhooks/testing-and-troubleshooting-webhooks/using-the-github-cli-to-forward-webhooks-for-testing) with [existing webhook access](#optional-repository-webhook-access). Check `gh webhook forward --help` and install the official extension once with `gh extension install cli/gh-webhook` if missing. Coordinate one forwarder per repository across machines and sessions.

The Guard step installs a one-shot watcher under the Linux login. Run it as a background task in Claude with Node and GitHub CLI installed. Replace the example repository and login. Use the installed path each time so project scripts with their own timers stay inactive.

```bash
node ~/.local/bin/watch-github.mjs --repo OWNER/REPO --except LOGIN
```

Guard adds [Claude Code permission rules](https://code.claude.com/docs/en/permissions) in `~/.claude/settings.json` for this command and its queued launcher. Put `--repo OWNER/REPO` first and follow it with `--except LOGIN` or `--wake-on LOGIN`. These rules apply across projects accessible to that login. They leave other scripts, raw GitHub CLI commands, the resource checks and existing permission rules alone. Organization policies, explicit ask or deny rules and `autoMode.classifyAllShell` can still require review.

Guard also adds one [Auto Mode rule](https://code.claude.com/docs/en/auto-mode-config) to `autoMode.allow` for starting or rearming this watcher. It covers its temporary signed webhook on loopback and read-only catch-up. New lists retain `$defaults`, and existing lists keep their entries. This rule cannot override a hard denial. To inspect the effective list, run `claude auto-mode config` as the remote user.

Use `--wake-on LOGIN` instead of `--except LOGIN` to follow one actor. Both skip bot logins. An optional `--title TEXT` restricts matches. On the first handoff pass `--since` with a UTC timestamp from just before the interruption. Subsequent starts reuse a private checkpoint under `~/.local/state/claude-watches/github` keyed by repository and filters.

The watcher verifies the CLI connection announcement and active webhook registration, then checks the gap once. It makes no periodic GitHub requests while connected. After a disconnect it retries forwarding with backoff up to five minutes and checks activity every five minutes until forwarding resumes. A reconnect within the same CLI process also triggers catch-up. It listens only on loopback and verifies webhook signatures. A silent network failure can take time for the CLI to detect.

A branch creation or commit push alone never wakes Claude. A PR webhook can still arrive when a branch changes. The watcher ignores that delivery. During catch-up it uses the PR's update time to find the thread, then checks its timeline for reviews, review requests, readiness changes, closures and reopens. New issues, new PRs, conversation comments and inline review comments remain covered.

Polling, catch-up and live deliveries share a record of event fingerprints. Each scan checks the entire batch against that record before discarding old entries. The watcher keeps every fingerprint in the recovery window plus five minutes for delayed deliveries, even after a restart. A batch of matches wakes Claude once and reports the number of additional matches.

#### Updating an active watcher

To update only the watcher for an existing managed login, run `./Setup-Vps.ps1 -SshAlias $target -Step Watcher` from this directory in PowerShell 7. This leaves Claude sessions, settings and resource limits alone.

On an existing installation, both this step and Guard check the new script with Node and publish its SHA-256 digest in `~/.local/bin/watch-github.mjs.reload` after installation. A managed watcher that sees a matching change logs `Planned update`, closes its forwarder and reloads in the same Claude background task. It keeps the repository, filters and checkpoint, reconnects and checks the gap. No extra Claude turn or periodic update check is required. An unchanged install does nothing.

Existing watchers without reload support pick up this behavior on their next normal start. The provisioned Linux Node runtime supports in-place updates. On an older runtime without `process.execve`, the next normal start picks up the new script. An ordinary stop signal still stops the task. An update failure or unexpected exit needs investigation and stays subject to the restart limit.

#### Recovery and resource limits

A busy repository can exceed the 20-request recovery budget. If the watcher reports an incomplete check it keeps the previous checkpoint. Review activity directly from the reported time. If retries stall, confirm your own watcher and forwarder exited before restarting once.

[GitHub does not automatically redeliver failed events](https://docs.github.com/en/webhooks/testing-and-troubleshooting-webhooks/redelivering-webhooks). When a watcher deliberately exits to wake a session, start it again if monitoring is still needed. After each gap, verify the connection and check assigned issues and pull requests directly for missed activity, including older items outside the polling window.

The Guard step enables these limits on new VPSes and updates existing managed installations. Claude can keep one GitHub watcher per repository and up to three per session. Across the Linux login, the guard allows one watcher per 256 MiB of the shared memory budget and per 40 tasks, using the smaller count, between one and eight. With a 1 GiB soft limit and 160 tasks the baseline is four. Without finite cgroup limits the fallback is four.

On each start the guard can raise that baseline up to eight when live counters are available and memory stalls are below 1%. Each extra slot needs 64 MiB of estimated headroom, 64 MiB under the hard limit and 24 task slots, with 64 MiB of soft headroom, 96 MiB of hard headroom and 24 tasks left over. Concurrent reservations count toward the same ceiling. As load increases, new starts wait or are declined. Existing watchers keep running.

New starts pause under pressure, below 64 MiB of estimated headroom in the shared Claude group or with fewer than 24 task slots available. The estimate discounts inactive file cache. Against a lower soft limit, it also credits half of reclaimable kernel cache up to 48 MiB, only with at least 96 MiB free under a finite hard limit and less than 1% memory stall time over ten seconds. This leaves systemd limits unchanged. A refusal describes the Claude group, which can be full even when the host has free RAM.

The hook recognizes common direct launches of `watch-github.mjs`, `gh run watch`, `gh pr checks --watch` and `gh webhook forward`. Give an explicit `--repo OWNER/REPO` when supported. Implicit targets share one default slot in the session. The guard counts an existing watcher and its own webhook forwarder once. A reservation protects concurrent starts for up to 20 seconds. The installed helper acknowledges its unique reservation after acquiring the repository lock. The guard then counts the live process and allows an immediate restart once it exits, even after a quick wake. No background service is required.

For the literal Bash command shown above, the Claude guard runs a small launcher in the same task. When the soft budget is tight and hard-limit headroom permits, the launcher waits up to two minutes and rechecks local resource counters every two seconds before starting Node. It counts toward the watcher limit, spaces launches five seconds apart and makes no GitHub requests while waiting. A timeout ends the task with a reason. High pressure, exhausted task slots and duplicates can still prevent admission.

When several titles matter, use one repository watcher and filter the events in the session. Retire only your own obsolete tasks. Check missed activity with one-shot commands like `gh pr view` or `gh run view` while a slot is unavailable. The hook leaves existing processes running. Direct terminal launches, arbitrary scripts and approvals delayed beyond the reservation window can escape this best-effort check. The systemd limits remain in force.

For a focused test or broad build, give the worker a [memory hint](../Windows-Worker/README.md#how-the-queue-learns-memory-use) with `local-check test --size small` or `local-check build --size large`. Leave it out when uncertain.

For an explicit order, use `local-check check --priority 90`, `local-check queue` and `local-check priority JOBID 80`. Higher values from 0 to 100 go first, with 50 as the default. See [cross-session ordering](../Windows-Worker/README.md#direct-test-order-across-sessions).

Inside a clean Git checkout run `local-check test` and later `local-check status JOBID`. See the [worker reference](../Windows-Worker/README.md) for suites, results and offline behavior. If the worker is unavailable, leave the request queued.

For a development account with a memory limit below 4096 MiB, Guard selects syntax-only JavaScript and TypeScript support with a 512 MiB heap limit. The lightweight server keeps basic editing available. Project-wide suggestions, cross-file navigation and automatic imports are disabled in this mode. The queue can still run a full typecheck. Explicit settings take precedence. Larger accounts retain the editor defaults. To restore full IntelliSense after increasing the account budget, remove the remote settings for `js/ts.tsserver.useSyntaxServer`, `js/ts.tsserver.maxMemory` and their legacy `typescript.tsserver` equivalents, then reload the remote window.

Inside the account budget, the separate Claude process group starts reclaiming memory below its own hard cap. The gap is one ninth of that cap rounded up to whole MiB, with a minimum gap of 128 MiB. For example, a 1152 MiB Claude cap starts reclaiming at 1024 MiB. The account-wide limit above remains in force. The Bash guard has a 15-second deadline. The deadline allows for brief scheduling delays. Sustained stalls require checking the running processes and memory pressure.

## 7. Autonomous work and single-file formatting

The [shared Claude instructions](templates/CLAUDE.md) install into the VPS user's global `~/.claude/CLAUDE.md`. Guard and Relay refresh the checks section. Formatter refreshes the one-file instructions. Keep these rules out of individual project memories. Existing sessions can reread the global file after an update. After a fix, rerun the failed suite on the intended revision and verify the final status. For a [Docker test](../Windows-Worker/README.md#named-docker-integration-tests), Claude sends the exact file from the repository root with `local-check docker path/to/example.docker.test.ts`. Windows verifies the file in the queued commit and selects the runner. Use `local-check docker` when the file is unknown. The Relay installation includes the scanner. A new host and repository require registration once.

Base and All install the workflow directly in `~/.claude/CLAUDE.md` for every project. It works with an empty Claude memory folder. Sessions follow their assigned role and repository rules, make routine implementation decisions, commit their own changes on the assigned branch when permitted and continue independent work while checks run. They bring material unresolved product or security decisions and actions requiring your consent to you. These instructions preserve tool permissions, review gates and explicit read-only assignments.

Full checks use a clean commit. The worker archives it over SSH, so a push is unnecessary. The scheduler samples the dedicated account and host before sending a full job to its bounded local slot or the Windows worker. Leave queued jobs in place if a worker is offline.

For a single edited source file, including an uncommitted one, use the remote terminal from the checkout.

```bash
local-format --detect src/example.ts
local-format src/example.ts
local-format --write src/example.ts
git diff -- src/example.ts
```

The first command identifies the formatter and requested version. The second shows a diff and returns exit code 1 when changes are needed. The third formats just the named file. In Claude Code, simple commands like `pnpm exec biome format --write src/example.ts` and `npx prettier --write src/example.ts` use the same helper. An explicit formatter must match the project's selection. The hook preserves ordinary permission checks and blocks direct batch formatting, installs and repository checks.

For Biome 2 import-order errors, preview `local-format --organize-imports src/example.ts`. This includes formatting and the import organizer with lint fixes disabled. To apply the preview, add `--write` and review the file. Plain formatting keeps its original behavior. Prettier and older Biome versions reject this option.

All windows for this login share one formatter slot. The helper waits up to 60 seconds and reports which condition blocked it. It requires 768 MiB of available host RAM, 192 MiB of account headroom, 0.30 idle CPU cores, low memory and CPU pressure, and 128 MiB of available disk space. Each formatter is limited to 25% of one core, 128 MiB of RAM, zero swap, 24 tasks and 10 seconds. No edit is scheduled after the command exits. Uncommitted source stays on the VPS. For a clean commit with a lint script, use `local-check lint` and inspect `local-check logs JOBID` without retrying the formatter in a loop.

Use one owned, regular UTF-8 source file up to 512 KiB in a Git checkout under your home. Symlinks, hard links, directory arguments and wildcards are unsupported. The helper walks from the file up to its nearest Git checkout, including worktrees. It identifies a formatter from the nearest package's format script, configuration or direct dependencies. A script naming one formatter can disambiguate a package with both. The helper never runs the script. It resolves versions from the matching pnpm workspace importer, npm lockfile or exact package.json dependency. Ambiguous selections, missing pins and unknown versions stop the edit.

| Formatter | Settings and limits |
| --- | --- |
| Biome | Uses the repository's own Biome settings for supported file types. |
| Prettier | Uses static JSON or YAML settings in `.prettierrc`, `.prettierrc.json`, `.prettierrc.yaml`, `.prettierrc.yml` or the package.json `prettier` object. Applies overrides and EditorConfig. Honors root and config-directory `.gitignore` and `.prettierignore` files. |
| Astro | Prettier 3.10.2 with the pinned `prettier-plugin-astro` 1.1.2. The project must declare the plugin and enable it in its settings. |

For Prettier, JavaScript and TypeScript configuration, shared config references, TOML, JSON5 configuration and unapproved plugins are unsupported. Keep those cases in the normal project workflow. Configuration is read as data. The helper uses a private Prettier runtime outside the repository.

The [Biome pins](biome-pins.json) and [Prettier pins](prettier-pins.json) contain SHA-512 integrity values for setup. Setup verifies downloads from the npm registry without running project install scripts. Review new version pins against a trusted lockfile and rerun Formatter to add a new version. Formatting never downloads tools on demand. The Tools step must have installed Node before Formatter.

For an existing dedicated account managed by this kit, apply the updates from PowerShell in VPS-Setup.

```powershell
.\Setup-Vps.ps1 -SshAlias $target -Step Guard
.\Setup-Vps.ps1 -SshAlias $target -Step Formatter
.\Setup-Vps.ps1 -SshAlias $target -Step Relay
```

Ask already running sessions to re-read `~/.claude/CLAUDE.md`. For new sessions, no memory transfer is needed. Run `python -B test_guard.py`, `python -B test_policy.py`, `python -B test_format.py` and `python -B test_worker.py` on Windows to exercise the policies offline.

## Follow checks after disconnecting

Closing the Remote SSH window disconnects the editor. Queued checks stay on the VPS and the Windows worker processes them while the PC is awake, online and running Docker and the worker. Use `local-check status JOBID` to see progress or the final result. Claude can receive a compact result through [session notifications](../Windows-Worker/README.md) when the original session is active. Resume the same conversation after a disconnect. The inbox retains results until acknowledgement. A replacement conversation can recover work from the same checkout after the prior session ends. For a handoff from another worktree of the same repository use `local-check follow JOBID`. See [worker availability](../mesh.md) and [other toolchains](../RUNTIMES.md).

## Keep one conversation running

For work that needs to continue after closing VS Code, use [tmux](https://github.com/tmux/tmux/wiki/Getting-Started) in the remote terminal. Finish the current turn and close the Claude chat first. In the same remote project directory run `tmux new -As dev`. Inside tmux, run the following commands once. They use the CLI in the remote extension under the same resource limits as the editor.

```bash
bin=$(find "$HOME/.vscode-server/extensions" -path '*/anthropic.claude-code-*/resources/native-binary/claude' -type f -executable | sort -V | tail -1)
test -n "$bin" && "$HOME/.local/bin/claude-limited" "$bin" --resume
```

If no CLI is found, check that Claude Code is installed on the remote host. Select the [saved conversation](https://code.claude.com/docs/en/cli-reference), verify the directory and give it a task. Press **Ctrl+B**, release, then **D** to detach. Reconnect with `tmux attach -t dev`. Do not open the same conversation in two clients at once. To return to the editor, finish the turn, run `/exit` in Claude, then `exit` in the shell. Resume the chat from the extension history. A reboot ends tmux. A prompt for approval can pause work while detached.

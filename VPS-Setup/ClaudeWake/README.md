# ClaudeWake

ClaudeWake watches **open, uniquely named** Claude Code sessions on the machine where they run. A wake asks a session paused by a usage limit to continue its existing work with its current permissions. The Haiku sender and resumed conversations can use credits. Closing VS Code can end a session. This tool cannot reopen it.

## First sign-in and resets

1. Setup installs the watcher by default. It can start before Claude Code is installed or signed in. Once a minute it looks for live local sessions. An idle check needs no credentials, network request or model call.
2. Complete the regular Claude sign-in. Give each conversation a unique name. No status-line configuration or manual reset time is required.
3. When Claude Code records a rate-limit error, the watcher reads the reset timestamp from the latest assistant record in that session. It accepts a rejected five-hour or weekly window with a valid Unix timestamp in `quotaLimits.resetsAt` or `apiErrorParams.rate_limit_info.resetsAt`. If both appear they must agree. These fields depend on the Claude Code version. Automatic mode skips missing, conflicting or unsupported data.
4. During the first 15 minutes after a recorded reset, one sender process per reset and OS user requests one `SendMessage` for each eligible conversation. Active, resumed, closed, unnamed and ambiguously named sessions are skipped. A successful assistant response in the last three minutes counts as activity. Local and remote watchers operate independently.

The watcher reads bounded transcript tails locally. It sends only the selected session names and a fixed continuation request to the sender. An attempt marker under `~/.claude/shared/wake/attempts` prevents replay even if the sender times out. The local `wake.log` gives the reset, recipient count and sender result. A sender report cannot confirm that every recipient resumed. If delivery was uncertain, inspect the affected conversations before continuing manually.

## Installation

| Target | Scheduler | Skip during installation |
| --- | --- | --- |
| Linux VPS via New-DevVps.ps1 or Setup-Vps.ps1 (Base or All) | systemd user timer | `-SkipClaudeWake` |
| Windows via Setup-Windows.ps1 | Windows Task Scheduler | `-SkipClaudeWake` |
| Linux worker via Setup-Unix.sh | systemd user timer | `--skip-claudewake` |
| macOS worker via Setup-Unix.sh | launchd user agent | `--skip-claudewake` |

The prerequisite checks never schedule anything. Setup preserves existing schedules, including disabled ones and older fixed-time installations. A skip flag only affects the current installation. The sender needs Claude Code with cross-session messaging support under the same OS user.

## Linux VPS

Run `./Install-Linux.ps1 -SshAlias example-dev` from PowerShell 7 in this folder to install on an existing development account. Use `-FilesOnly` for files without a timer. The sender uses the VPS resource wrapper and remote extension binary or CLI. In the remote terminal these checks send no messages.

```bash
~/.claude/shared/wake/wake.sh check
~/.claude/shared/wake/wake.sh scan
~/.claude/shared/wake/wake.sh list
```

Run `~/.claude/shared/wake/wake.sh disable` to stop the timer. An explicit `~/.claude/shared/wake/wake.sh install 18:11 Europe/Belgrade` replaces its schedule with a five-hour interval starting at the chosen time. Omit the zone to use the server clock.

## Linux and macOS workers

The [Unix installer](../../mesh.md#linux-and-macos-setup) uses the local VS Code extension or Claude CLI. A worker with no local Claude session can still process jobs. Check the sender and preview eligibility without sending anything.

```sh
python3 -I -B ~/.claude/shared/wake/wake.py check --local
python3 -I -B ~/.claude/shared/wake/wake.py scan --local
```

On Linux use `systemctl --user status claude-wake.timer` to inspect the timer and `systemctl --user disable --now claude-wake.timer` to stop it. On macOS the agent runs during the logged-in desktop session. Inspect it with `launchctl print "gui/$(id -u)/dev.claude.wake"`. To disable it across logins, run `launchctl disable "gui/$(id -u)/dev.claude.wake"` and then `launchctl bootout "gui/$(id -u)/dev.claude.wake"`.

## Windows

Windows needs Python 3.11+ and pythonw.exe. From this folder run `.\wake.ps1 check`, `.\wake.ps1 scan` or `.\wake.ps1 list`. Disable with `.\wake.ps1 disable`. Use Task Scheduler to edit or re-enable an existing task. For a fixed five-hour interval, skip scheduling during setup and run `.\wake.ps1 install 18:11` in local time.

**Manual mode.** An explicit fixed schedule or `fire` can send for a recent rate-limit pause without reset metadata. Use `scan` for a read-only preview of automatic eligibility.

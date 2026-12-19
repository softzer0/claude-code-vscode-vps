# ClaudeWake · optional

ClaudeWake can ask open named Claude Code sessions to continue after a recent usage-limit pause. It never resets usage limits. The first time is chosen by you. The cadence is five elapsed hours, which can drift from a provider’s actual reset. The sender uses a Haiku request and requires cross-session messaging support. Woken sessions can resume work with their existing permissions. Enable this only where automatic continuation is appropriate.

The scan checks for a live interactive session and its latest assistant entry. It skips duplicate or missing names, sessions with a recent reply in the last three minutes and limits older than six hours. It looks at recent transcript tails locally. It does not upload transcripts to other workers. A message includes only the recipient name and a short continuation request. A local sender report cannot prove the recipient resumed work.

## Linux

From Windows PowerShell in this folder copy the helper to the SSH login with `.\Install-Linux.ps1 -SshAlias example-dev`. It uses the remote user's home and refuses to overwrite different files. It does not enable a timer. No Windows Claude credentials, logs or schedules are copied.

In that remote terminal, the following checks do not send messages.

```bash
~/.claude/shared/wake/wake.sh check
~/.claude/shared/wake/wake.sh scan
~/.claude/shared/wake/wake.sh list
```

To opt in, set your desired starting time and IANA time zone, for example `~/.claude/shared/wake/wake.sh install 18:11 Europe/Belgrade`. With no zone the server's local clock is used. A user systemd timer checks the scheduled minute every hour. The sender runs only at five-hour intervals. Missed intervals are skipped. It needs an active Linux user manager and the target sessions must still be open. Use `~/.claude/shared/wake/wake.sh disable` to stop future ticks. The helper will look for the bounded Claude wrapper and the native VS Code extension binary or a CLI on PATH.

## Windows

Requires Python 3.11+ and the Claude CLI on PATH. From this folder run `.\wake.ps1 scan` or `.\wake.ps1 check`. Schedule with `.\wake.ps1 install 18:11` using Windows local time. This creates a per-user scheduled task named ClaudeWake. An existing task is left intact. Inspect with `.\wake.ps1 list`. Disable that task with `.\wake.ps1 disable`.

On either platform **fire** immediately checks for eligible sessions and may send messages. Use **scan** for a dry run. No wake schedule is installed by the main development installer.

# AntigravityWake

This optional companion tracks account quota and can send one continuation to each eligible **Google Antigravity conversation in VS Code**. It runs under the same OS user as the local Antigravity process. It does not change Google accounts, buy credits, change models, enable overages, edit conversations on disk or type into the focused panel. A successful continuation spends quota and may run tools permitted in that session.

## Install

Use Python 3.11 or later. Install and sign into the Google Antigravity extension, then open a conversation. Use the same account for the installed `agy` CLI. Check [Google's usage command](https://antigravity.google/docs/cli/commands/usage/) if quota data is unavailable. API-key-only sessions without plan quota are unsupported.

From the repository root on **Windows** run

```powershell
python.exe -I -B -S .\AntigravityWake\wake.py install
python.exe -I -B -S "$HOME\.gemini\antigravity-wake\wake.py" status
```

On **Linux** run

```sh
python3 -I -B -S AntigravityWake/wake.py install
python3 -I -B -S ~/.gemini/antigravity-wake/wake.py status
```

To install during worker provisioning, add `-AntigravityWake` to `Setup-Windows.ps1` or `--antigravity-wake` to `Setup-Unix.sh`. To install on a provisioned Linux development account where the extension actually runs, use `./VPS-Setup/Setup-Vps.ps1 -SshAlias example-dev -Step AntigravityWake`. Install on the machine running Antigravity, which can be the client even with Remote SSH. The standalone commands require no test worker. The optional integration stays out of unattended base provisioning.

Add `--no-wake` to the standalone install for tracking and pacing only. Add `--no-pacing` to omit advisory messages. Run the standalone install again to upgrade or change options. Run the same script with `disable` to remove its hooks and stop monitoring. This keeps local receipts so reinstalling cannot replay an uncertain delivery. No scheduled task, system service, additional network listener or VS Code reload is required by the installer. Reopen the conversation if a running extension has cached its hook configuration.

## How it works

- The installer adds one named entry to `~/.gemini/config/hooks.json`, preserving unrelated [Antigravity hooks](https://antigravity.google/docs/hooks/). Setup starts a single monitor per user. Session start, model invocation and stop hooks can restart it if its heartbeat goes stale. Keep VS Code and the matching host running for recovery.
- Windows starts one monitor directly through local Windows Management Instrumentation (WMI). Linux starts it in a separate process session. It exits when disabled or when the last supported VS Code host closes. After an unexpected exit, recovery depends on the next hook or a manual start.
- Ask Antigravity to check, turn on or turn off AntigravityWake in chat. Setup adds a global rule in `~/.gemini/config/rules/antigravity-wake.md`. The rule stays available while disabled and setup preserves your edits. Changes apply to all projects for that OS user.
- If `status` reports a missing or stale heartbeat with VS Code open, rerun the install command. The monitor reads recent SQLite commits in read-only mode, including changes still in the write-ahead log. It checks the saved error against the live session before sending anything.
- The monitor caches `agy usage --json` and checks the five-hour and weekly windows independently for Gemini and the shared Claude/GPT pool. It refreshes on new failures and queries again after a reset. Reports that lack the expected windows, have ambiguous model groups or consume a model turn are rejected. All recorded times are UTC.
- A short pacing hint divides the tighter remaining percentage and sustainable hourly rate by recently working top-level chats in the same pool. It is guidance, not an enforced cap. Child agents share their parent's allowance. Stop events clear activity and stale marks expire after four minutes. Unchanged advice repeats at most every fifteen minutes.
- A ticket requires a **terminal, system-generated quota error** on the conversation's latest step. The saved summary, error ID and live step must agree. A generic 429, ordinary completion, user cancellation, pending approval, reminder text or a different chat's quota error cannot arm a wake.
- Each failed turn uses its own model's pool. For example, switching from Gemini to Opus and submitting a new request uses the Claude/GPT reset. Repeated timer failures can obscure the model, so the monitor looks back up to 256 steps within the latest turn. An exhausted account window takes precedence over a conflicting editor badge. If the account shows a partial refund, the editor must corroborate the reset time.
- Several windows may list the same conversation. Only the unique newest copy with the latest user input and the saved error can qualify. A new turn invalidates the old ticket. If that turn also hits quota just before reset, the monitor checks the new error and model independently, even when the first model call failed before a reply.
- After the reset and a short delay the monitor requires a fresh report with both windows available. It rechecks the host, ID, error and live message queue. A running main turn or pending input blocks delivery. An idle main turn can resume immediately while subagents or background watchers remain open.
- The monitor uses the CLI to check conversation metadata and the local VS Code host to send a labeled continuation directly to that conversation on the same model. It records the attempt before sending and never opens a new conversation. Timeouts and uncertain results are never automatically resent. Tickets expire twenty minutes after the reset.
- `status` shows quota, abbreviated IDs, pending resets and attempts. `submitted` means the command returned successfully. `accepted` means the tagged message was found. Only a subsequent completed planner response in that same conversation earns `verified`. Check an unverified chat manually before resending.

## Compatibility and privacy

The local VS Code integration depends on version-specific Hub discovery, metadata, error enums and SQLite schemas. Google documents the hooks and quota reporting. The Hub adapter, including its message and queue operations, is experimental. Unknown formats may prevent recovery. The monitor validates local process, parent and loopback socket ownership before using a registered Hub. It passes the local session credential only in memory to that Hub and the bundled CLI. Never share the daemon registry.

State in `~/.gemini/antigravity-wake/` includes conversation identifiers, model and quota measurements, local host identifiers, timestamps and receipts. It excludes prompt text, responses and authentication material. The event log rotates at 512 KB. Test offline with `python3 -I -B -S AntigravityWake/test_wake.py` or the Windows Python executable.

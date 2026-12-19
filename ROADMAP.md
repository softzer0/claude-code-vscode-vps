# Claude Code for VS Code on a VPS roadmap

## Next task · Recover a VS Code panel session after disconnect

Use [claude-vscode-remote](https://github.com/codeurjc/claude-vscode-remote/tree/a1adb796f854adab8209a702b5209cb80f592337) as the reference for an optional recovery command. Its handoff releases an existing process and resumes its history. Treat live panel reattachment as a separate goal. Keep the existing [tmux workflow](VPS-Setup/README.md) for sessions started in a terminal. [Claude Code Anywhere](https://github.com/ken73666/claude-code-anywhere/tree/71ce2af7af93fda47a7341e71feb338fc4b7af9d) is a useful reference for that workflow. No second session manager is needed.

1. Prototype a read-only list of sessions for the current SSH account and worktree. Show live, disconnected, busy and idle states, background commands, queued checks and available memory. Verify what the extension host can actually detect after a network drop, a window close and an editor restart.
2. Test a bounded reconnection grace period on a disposable VPS. Measure retained memory against the account limits. Leave global Remote SSH settings unchanged during provisioning. Never restart a shared VS Code Server automatically.
3. Offer recovery for an explicitly selected idle session. Recheck its owner, worktree, full session ID, process identity and active children immediately before release. Refuse busy sessions and ambiguous matches. Require confirmation before stopping a process or enabling Remote Control. Preserve the resource wrapper, ClaudeWake state and unacknowledged results. Review Apache 2.0 licensing before incorporating any upstream code.
4. Demonstrate recovery in two worktrees without duplicate agents, lost receipts or duplicate wake messages. A cancelled handoff must leave the original process running. If recovery fails, provide the saved session ID and a manual resume path.

## Future feasibility study · Keep working after VS Code closes

**Deferred.** The goal is to close the last Remote SSH window and later reconnect to the same running conversation through the official Claude Code panel. Support any project folder or worktree, including sessions started in the GUI or integrated terminal. If several sessions are running, show the last active one and let the user choose another.

In Claude Code 2.1.352, the remote extension deactivation handler calls `shutdownAll()` and closes conversation channels. The extension exposes session resume. A saved transcript alone cannot establish that execution continued. A separate SSH connection loss may leave the host process alive. Check both cases on a disposable server.

The [VPS guide](VPS-Setup/README.md) describes a manual handoff to a terminal inside tmux. [Queued checks](Windows-Worker/README.md) run independently of the editor and the worker inbox keeps their results. Preserve account budgets and never migrate an active session without permission.

### 1. Prove the GUI can reconnect

- Verify the installed [Claude Code extension](https://code.claude.com/docs/en/vs-code-guide) and [background session](https://code.claude.com/docs/en/agent-view) interfaces on a development VPS. Test both starting from the panel and attaching the panel to a session that is already running.
- Record the supported versions and show that the same session ID, worktree, pending task and check subscriptions survive. Confirm that a reply reaches the running process exactly once.
- If the official panel lacks a supported attach interface, keep native GUI reconnection marked blocked. Offer a separate **Reconnect in Terminal** action in VS Code. Explain what it opens before the first use. Never start a second agent silently.

### 2. Keep the session on the VPS

- Give the remote process a lifetime independent of the editor. Verify that it stays inside the provisioned account and Claude resource limits after SSH disconnects. Keep the existing permissions, hooks and check routing.
- Identify sessions by SSH host, remote user, canonical worktree and full session ID. Keep credentials on the VPS. Prevent simultaneous writers if two windows open the same conversation.
- Show working, awaiting approval, finished, interrupted or unreachable. Closing the editor detaches. Stopping a task is a separate explicit action. Stay paused for approvals.

### 3. Reconnect and recover

- Restore the previous conversation when the trusted workspace opens. Show only missed results and decisions that need attention. Preserve each check's [notification choice](Windows-Worker/README.md) across reconnects. Deliver failures and results that unblock work promptly, group the other successes and avoid model-driven polling.
- If the worker PC is asleep, show checks as pending. If the VPS rebooted or the process ended, offer to resume saved work and identify any interrupted operation before retrying it.

### Release test

Start two conversations in different worktrees and queue a check in each. Quit VS Code completely. Verify progress on the VPS while disconnected. Make one check fail and the other pass. Reopen both workspaces, reply through the official panel and confirm the original IDs, one failure notice, no duplicate jobs and no cross-project messages. Repeat with a dropped connection, a pending approval, an offline worker and a VPS reboot. Test interruptions on a disposable host.

## Further worker enrollment improvements

Follow the [worker enrollment plan](mesh.md) for adding trusted Windows, Linux and macOS machines to the shared queue.

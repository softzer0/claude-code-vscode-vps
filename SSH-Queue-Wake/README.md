# SSH Queue Wake

An optional local VS Code extension for Windows and Linux workers. When a new check enters the worker queue on a registered VPS, the open Remote SSH window can wake its local worker. It uses VS Code's remote filesystem events. It adds no listening ports, SSH tunnels, scheduled tasks or background polling.

## Connect an existing worker

Run the installer on the worker desktop under the same account as VS Code and the worker. Register the queue host with the worker first. Substitute its existing SSH alias for `example-dev`.

Windows PowerShell

```powershell
python.exe -I -B .\SSH-Queue-Wake\install.py example-dev
```

Linux

```sh
python3 -I -B SSH-Queue-Wake/install.py example-dev
```

The default remote home is `/home/claudedev`. Append `--home /home/example` for another login. Repeat for each alias. Use the installed worker checkout on Windows. The installer checks the bundled VSIX, installs it with the local `code` CLI and saves machine-only registrations under `~/.local/share/claude-worker/ssh-wake.json`. To revoke an alias, repeat the install command with `--remove`.

Open a trusted Remote SSH folder using that exact alias. Check **Output → SSH Queue Wake** for the watch confirmation. Reopen previously connected windows when convenient. A CLI-only SSH session, a closed editor or a VS Code window on a different computer cannot signal this worker. The watcher responds to new or updated queue entries while connected. Existing jobs stay in the VPS queue for normal polling.

## What happens on a submission

The UI extension watches only the top level of the remote account's `.local/state/claude-checks` directory. It checks small job records for a matching ID, queued state and worker route. The relay calls the shared off-host route `windows` on both platforms. The extension sends no file content, command, project name or job ID to the local launcher. Normal worker polling still checks eligibility and capacity.

- Windows checks the listener lock and uses the same detached recovery as a local submission. A deliberate `Worker.ps1 Stop` stays in effect. Docker Desktop is never started by the extension.
- Linux requests a start only for a failed, enabled `claude-check-worker.service` in the current user's systemd manager. The service handles its own normal restarts, including on headless workers. An explicit stop or disable stays in effect.

Development tests use `node --test test.js` in this folder. Package with `vsce package --no-dependencies --allow-missing-repository` and update `SHA256SUMS.txt` when the version changes.

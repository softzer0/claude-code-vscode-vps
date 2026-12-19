# Claude Code Dev VPS

Edit over VS Code Remote SSH. Run project checks on a bounded VPS worker or a [Windows or Linux worker](mesh.md) according to available resources.

1. Run `./Setup-Windows.ps1 -CheckOnly` on a new PC. [Start the Windows worker](Windows-Worker/README.md) once per Windows login. Docker Desktop must be running.
2. [Provision each new VPS](VPS-Setup/README.md) with New-DevVps.ps1. It measures memory and CPU headroom, creates **claudedev** with a fresh key and no production groups, limits the whole Remote SSH account, installs the tools and registers the SSH alias.
3. Connect VS Code to that alias. Use [SSH Browser Sign-In](SSH-Browser-Sign-In/SETUP.md) for the included extension and the sign-in instructions. GitHub login and the optional plugin installation are in the VPS guide.
4. Use `Register-Project.ps1` to register your repository. From a clean remote checkout, run `local-check test`, `local-check typecheck` or `local-check build`. Keep editing while the selected worker runs the job. Read `local-check status` for the commit and result.

If a host already has active development under another login, leave the existing session and production services alone. Create the dedicated user in parallel with a separate administrative login. When ready, finish or save changes, transfer only reviewed source through Git, open a fresh Remote SSH window as claudedev, authenticate separately and verify the commit. Do not copy credential files, private home directories or deployment keys. Keep the old checkout until the handover is complete.

The browser helper, VPS installer and Windows worker are separate components. See [ClaudeWake for Linux and Windows](VPS-Setup/ClaudeWake/README.md) for optional scheduling and the [roadmap](ROADMAP.md) for persistent Claude sessions, GUI reconnection and worker enrollment. Use [prepared runtime profiles](RUNTIMES.md) for other languages.

## Worker and editor defaults

Provisioning installs [shared check and formatting instructions](VPS-Setup/templates/CLAUDE.md) into the remote user's global Claude configuration. Development accounts below 4 GiB default to syntax-only TypeScript support. Full typechecks run through the worker.

Use `local-check lint` for lint alone. To run a [Docker test](Windows-Worker/README.md#named-docker-integration-tests), tell Claude which file to check or let it choose from the task. It sends `local-check docker path/to/example.docker.test.ts` from the clean checkout. Use `local-check docker` to find candidates. Project registration enables compatible tests on that SSH host. Windows controls the available images and permissions.

## Project previews

The [preview guide](Windows-Worker/project-previews/README.md) explains how to authorize a local revision, choose services and start a Windows preview with `local-stage` from the VPS. The portable package starts with no approved previews.

## Multiple repositories

Use one checkout per repository. In a remote terminal run `mkdir -p ~/development`, then `gh repo clone OWNER/REPO ~/development/REPO` with the real names. Repeat for each repository. Open a new local VS Code window, connect to the same SSH alias and choose the matching folder. Start a separate Claude session there. Give each a unique name for ClaudeWake. The Linux user, GitHub identity, memory budget and Claude account are shared. Use distinct Git worktrees if editing different branches of the same repository. Register new project names on Windows before requesting checks.

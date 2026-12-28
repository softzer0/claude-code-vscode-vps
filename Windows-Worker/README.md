# Windows first run and shared worker

For browser tests, see [Optional browser layout checks](#optional-browser-layout-checks).

## New PC

Clone the repository. Keep its directory structure. The installer uses its own location. No drive letter, existing checkout, VPS address or previous worker installation is assumed.

Windows setup schedules [ClaudeWake](../VPS-Setup/ClaudeWake/README.md) by default. It checks open local Claude Code sessions once a minute and can send a paid continuation request after a recorded usage reset. Use `-SkipClaudeWake` for a worker-only PC. The `-CheckOnly` mode never schedules anything. The remote VPS has its own independent timer.

Use Windows PowerShell to start. Install [PowerShell 7](https://learn.microsoft.com/powershell/scripting/install/installing-powershell-on-windows), [OpenSSH Client](https://learn.microsoft.com/windows-server/administration/openssh/openssh_install_firstuse), [Git](https://git-scm.com/download/win), [Python 3.11 or later](https://www.python.org/downloads/windows/) on PATH and [Docker Desktop](https://docs.docker.com/desktop/setup/install/windows-install/). Start Docker Desktop in Linux container mode. Reopen PowerShell after installing tools. Enable the Windows OpenSSH agent for passphrase-protected keys.

From the repository root, run the first command to see missing tools. The second initializes empty files if needed, verifies a local Docker engine, prepares node:24-bookworm if absent, runs a network-disabled smoke check and starts one hidden worker.

```powershell
.\Setup-Windows.ps1 -CheckOnly
.\Setup-Windows.ps1 -Start
.\Windows-Worker\Worker.ps1 Status
```

On Windows, both `Start` and `Reload` use local Windows Management Instrumentation (WMI) to launch the listener under your account, independently of Explorer, your editor and the calling terminal. The launcher checks the new process ID and heartbeat before reporting success. If local WMI process creation is disabled, the command reports an error. No scheduled task, service or startup entry is added.

### On-demand listener recovery

Once setup is complete, a local slot request or `Worker.ps1 Submit` can start a missing listener. Waiting local shells also check every 15 seconds while they have a ticket. Nothing runs just to check for a crash when the queue is idle. Windows releases the dispatcher's file lock on exit. A slow listener still owns that lock, so a delayed heartbeat cannot trigger a second instance.

Concurrent requests share one launch attempt, with a 60-second cooldown after an attempt. A local shell must still receive its own slot before running. A managed submission keeps its original request ID even if launch fails. Check `Worker.ps1 Queue` before retrying. If a listener died while executing a job, inspect that job's result separately. Recovery does not replay running commands.

`Worker.ps1 Stop` disables on-demand recovery until an explicit `Worker.ps1 Start`. Recovery only starts the listener. Docker Desktop and the optional preview controller stay under manual control.

Windows polls registered VPSes. To wake a missing listener from an open VS Code Remote SSH window, install [SSH Queue Wake](../SSH-Queue-Wake/README.md) on the worker desktop. Without a connected watcher, VPS submissions wait for the next worker poll.

To resume polling immediately after signing in, open Docker Desktop and run `.\Windows-Worker\Worker.ps1 Start -ListenerOnly`. Omit `-ListenerOnly` to include the optional project preview controller. Register each new host using [the VPS installer](../VPS-Setup/README.md). To restore a trusted development alias on another machine, use `.\Windows-Worker\Worker.ps1 Register -SshAlias example-dev`. SSH host key verification and noninteractive key access must already work. Only enroll hosts and projects you trust to run code.

## Docker indexing and test storage

Windows setup requests a one-time change to Docker Desktop's background Scout SBOM indexing. Manual image analysis stays available. Pass `-ScoutBackgroundIndexing keep` to keep your preference and cancel a pending change. `-CheckOnly` never requests the change.

When indexing is on, the listener waits for you to quit Docker Desktop normally after your jobs finish. Leave the listener running for at least 15 seconds after quitting. It updates only `UseBackgroundIndexing` in the Windows user settings, then clears `state/scout-setup.pending`. Reopen Docker Desktop normally. Setup never restarts a busy engine. On an unsupported settings format use Docker Desktop → Settings → General and clear **Enable background Scout SBOM indexing**. This affects all images on this desktop, so run image analysis before publishing releases.

The Windows Claude hook adds persistent Docker cache volumes to direct `docker run --rm` commands with a literal, writable project bind. Set the container working directory to that mount for automatic detection. The hook recognizes direct tool invocations and simple package scripts without executing project code.

| Tool | Cache directory inside the project |
| --- | --- |
| Next.js | `.next/cache` |
| Vite | `node_modules/.vite` |
| Turborepo | `.turbo/cache` |
| pytest | `.pytest_cache` |
| Ruff | `.ruff_cache` |
| mypy | `.mypy_cache` |
| PHPStan | A dedicated relative `tmpDir` such as `storage/cache/phpstan`, also recognized for wrapper scripts |

Explicit cache mounts take precedence. For non-root containers, custom paths, Compose, dynamic commands or remote contexts, supply a writable mount yourself. Existing host files stay in place. The worker scopes each volume to the worktree, tool, cache path, image reference and relevant manifest and lockfile contents. Pin the image digest for tools supplied only by the image. Rebuilding a floating tag alone does not change the cache key.

The listener checks for expired caches every ten minutes. After 14 days without a matching submission or observed container use, it can remove up to eight volumes per sweep. It verifies the private receipt under `state/framework-caches`, the matching Docker label and the absence of running or stopped containers using the volume. Old unlabelled PHPStan volumes, unrelated images and Docker build cache stay outside this cleanup.

Container checks use `/tmp` for temporary files. Managed workers also accept a list such as `"testTemp": ["APP_TEST_TMP"]` on a project registration for custom variable names. The local hook passes the configured test temp variables to disposable Node containers with project mounts. Explicit Docker environment arguments and mounts take precedence. Native commands keep their Windows environment.

For a self-contained Node test bundle that only needs its arguments, use the following command from the installation root. The local queue hook recognizes it. The helper streams the bundle into a disposable Node 24 container, runs it in `/tmp` with one CPU and a 2 GiB memory limit, and returns its exit status. The container has no network, Windows checkout or Docker socket. Use a project check instead when tests require installed packages or sibling files.

```powershell
python .\Windows-Worker\check_storage.py node .\bundle.mjs
```

### Disposable resources in local Claude commands

The Windows queue hook labels literal foreground `docker run --rm` calls and recognized foreground tests such as `docker run node:24 npm test`. The listener checks every ten seconds for shells that have exited, including after interruption or listener restart. It checks the process ID and creation time, then matches a private receipt against Docker labels. A second pass after a minute catches delayed creations. Failed cleanup stays pending while Docker is unavailable.

For temporary services or build artifacts, put `# queue-docker: disposable` at the top of **one** queued Bash or PowerShell command. Keep all creation and testing in that command and give every job unique names. For example, with a local Alpine image, this Bash command creates and tests a temporary volume.

~~~bash
# queue-docker: disposable
docker volume create queue-tmp-example-591 &&
docker run --rm --network none -v queue-tmp-example-591:/data alpine:3 sh -c 'echo ok >/data/result && cat /data/result'
~~~

The directive also covers literal `docker network create`, `docker create`, detached `docker run` and local `docker build -t queue-tmp-NAME` calls. Declare temporary named volumes explicitly with `docker volume create`. A mount alone never grants ownership of a named volume. Cleanup removes matching containers with their anonymous volumes, then matching networks, local volumes and single-tag temporary images. Docker can refuse removal of resources still in use.

Keep persistent services, shared data and images for release outside these jobs. Use `# queue-docker: keep` to disable the extra cleanup for debugging. Docker still honors its own `--rm` flag. Existing resources, Compose projects, dynamic scripts, remote engines and the global build cache are outside this cleanup.

## Docker memory recovery

The listener checks for unused VM memory when a queued job has been blocked on RAM for 25 seconds with low CPU pressure. It requires a healthy local Docker Desktop engine and `docker-desktop` as the only running WSL distribution. It skips systems with WSL page reporting or automatic memory reclamation explicitly disabled.

The listener first looks for fragmented free pages it can compact. When there is substantial inactive file cache instead, it can release clean file pages and then compact if memory is still tight. These are fixed root commands inside the Docker VM. Releasing cache affects all its containers and can slow subsequent reads. Images, volumes, running processes and WSL settings stay in place. Linux workers use the kernel's available memory and cgroup limits directly. They never run the Windows recovery commands.

The listener waits at least 10 minutes between attempts, or 30 minutes after a gain below 256 MiB. The cooldown survives listener reloads. Only measured Windows RAM counts toward a start. See `dockerReclaim` in `.\Windows-Worker\Worker.ps1 Status` for the last observation. Other processes may use or free RAM during the measurement.

Use `.\Setup-Windows.ps1 -DockerMemoryReclaim off` during installation to opt out or `-DockerMemoryReclaim auto` to enable it again. On an installed worker, set `"dockerMemoryReclaim": false` in the local `Windows-Worker/hosts.json` to disable it without running setup. The listener rereads the file on each poll.

## Separate build storage on Windows

Use PowerShell 7.2 or newer and choose a new folder on a fixed NTFS volume outside the worker checkout. Each installation gets its own folder. Omitting `-StorageRoot` keeps the original layout.

```powershell
$storage = Read-Host 'Absolute path for private build storage'
.\Setup-Windows.ps1 -StorageRoot $storage -DeveloperCaches -CheckOnly
.\Setup-Windows.ps1 -StorageRoot $storage -DeveloperCaches -Start
```

The listener stores its queue, job files, logs and preview state under `state` on that volume. The old path is an NTFS junction. A private `Windows-Worker/storage.local.json` pins its destination. If the volume goes missing, reconnect it before starting the listener. Keep the junction and configuration together.

New local Claude checks admitted through the Bash or PowerShell hook get temporary directories and npm, Yarn, pip and Turbo caches there. Use `-TestTempVariable APP_TEST_TMP` for a project that reads a custom variable ending in `_TEST_TMP`. An explicit path inside a command can override these defaults.

- `-DeveloperCaches` also sets the cache and selected test variables for the Windows user. Reopen terminals or their parent editor to inherit them. Existing downloads in old caches stay in place.
- Run `.\Windows-Worker\Set-Storage.ps1 -StorageRoot $storage -UseInShell` for a development terminal that needs the same caches and temp directories immediately. Windows-wide temp settings stay unchanged.

### Existing installations and per-project outputs

First let jobs finish, stop the worker with `.\Windows-Worker\Worker.ps1 Stop` and wait for the listener to exit. Run `.\Windows-Worker\Set-Storage.ps1 -StorageRoot $storage -DeveloperCaches`, then `.\Windows-Worker\Worker.ps1 Start`. This path leaves scheduling unchanged.

After setup, close tools using the directories you want to relocate. For example, point the helper at an existing ignored Next.js cache and the versioned pnpm store reported from that project.

```powershell
$project = Read-Host 'Absolute checkout path'
Push-Location -LiteralPath $project
try { $store = pnpm.cmd store path } finally { Pop-Location }
$move = @{
  StorageRoot = $storage
  PnpmStore = $store
  ArtifactPath = @(Join-Path $project '.next\cache')
}
.\Windows-Worker\Set-Storage.ps1 @move -CheckOnly
.\Windows-Worker\Set-Storage.ps1 @move
```

Omit either optional path if unused. The helper moves the pnpm files and index while keeping its store address and project registrations stable. pnpm may copy files across volumes. Use `-ArtifactPath` for existing Git-ignored output folders such as `.turbo\cache`, `.next\dev\cache`, or `coverage`. Prefer cache subfolders when generated runtime files depend on their location. The helper rejects tracked files, nested Git checkouts and nested links. If a tool deletes a junction during a clean build, inspect the previous target before attaching it again.

The helper checks the copy against the original before switching paths. It prints the location of each retained original for recovery. Verify the new storage before removing those copies. Source checkouts, installed `node_modules`, Docker Desktop's disk and unrelated temporary folders stay where they are.

## Direct test order across sessions

Use one priority per job. Higher numbers go first, from 0 through 100. The default is 50. Give an orchestrator the job ID so it can adjust the order without resubmitting. Any session sharing the queue's OS account can change waiting jobs, including jobs from other projects. A change leaves running work and result subscriptions alone.

On a VPS, for example, start a high-priority check and then lower its priority if another job becomes more urgent. Replace JOBID with the ID from the queue.

```sh
local-check check --priority 90 --wake
local-check queue
local-check priority JOBID 30
```

In a local Claude Bash or PowerShell call, put the priority comment on the first line of the **same call** as the check. The optional label can contain up to 48 letters, numbers, dots, dashes or underscores. Without a label the hook uses the current folder name. Ordinary terminals do not run the Claude hook.

```sh
# queue-priority: 80 PR-123
pnpm test
```

On Windows, use PowerShell from the installation root. Replace the example ID, project and alias. `Queue` combines running and waiting jobs on this PC and all registered SSH hosts. Each job shows its source and a stage or wait reason when available. Use `-SshAlias local` to skip SSH or name a registered host to inspect its view. Priority changes still target one waiting job on its originating machine. Connected hosts can see [short job labels and scheduling details](../mesh.md#inspect-and-recover), so use non-sensitive task and folder names.

```powershell
.\Windows-Worker\Worker.ps1 Queue
.\Windows-Worker\Worker.ps1 Priority -JobId ID -Priority 90
.\Windows-Worker\Worker.ps1 Submit -Project example -Suite check -Priority 70
.\Windows-Worker\Worker.ps1 Queue -SshAlias dev
.\Windows-Worker\Worker.ps1 Priority -SshAlias dev -JobId ID -Priority 20
```

Equal priorities favor earlier submissions. Smaller checks can use spare capacity while larger checks wait. To prevent indefinite delays, priority 100 earns a protected turn after 30 minutes, priority 50 after 45 minutes and priority 0 after 60 minutes. Each priority point shortens the wait by 18 seconds. Windows and Linux honor the earliest overdue turn across eligible queues. Running work continues while capacity builds up. If a check cannot fit even on an idle worker, another eligible check can start. See [worker reports](../mesh.md) for queue counts and memory fields.

The worker learns about remote changes on its next poll, normally within 25 seconds. To require a strict dependency, wait for the prerequisite to pass before submitting the next step. Repeating a VPS submission keeps the existing job's priority. Use `--wake` for notifications independently of priority.

## Keeping the queue moving

During a backlog, keep at most two checks waiting across a session and its agents. If a request says **Not queued**, keep its details, wait for a completion, inspect the queue and submit only missing work. A deferred call did not run. Leave accepted shell calls alive. The listener logs a short ticket ID and memory estimate on each grant so a withdrawn ticket can be distinguished from a start.

- Windows checks the number of live waiters before starting a shell and again when publishing its ticket. The limit scales from 4 to 8 waiting per source and 12 to 32 across sources, based on running checks. After 12 seconds each new waiting Python process releases idle resident pages once. Managed local submissions reuse identical queued revisions and allow four queued per source and twenty total.
- The SSH queue used by Windows and Linux stores requests as files. A session can have 4 to 8 waiting depending on running work, within the existing 20-job limit. Exact outstanding requests return the original ID before the limit is applied. Running jobs continue.
- The scheduler runs one identified PostgreSQL workload at a time per worker. Others remain eligible. On Windows this includes database creation, restore and removal commands, tests with database hints and networked PHP tests. For scripts that hide this work put `# queue-postgres: shared` above the command. Inspect `postgresBusy` and `postgresWaiting` in worker status for the active database slot and local waiters.
- Managed full-stack PHP checks use that same slot. On either worker platform, pass `--postgres` before the project when registering a custom runtime with `runtime_jobs.py` if its command hides database use. The flag controls scheduling only. It does not provision a database. Separate workers, unmarked scripts and commands outside the queue can still overlap. Wait for a slow cleanup instead of starting another against the same database.

## How the queue learns memory use

Each machine keeps its own measurements. An agent can optionally describe the expected workload when submitting a new job.

| Workload | VPS example | Local Claude first line |
| --- | --- | --- |
| Focused, low-memory test | `local-check test --size small` | `# queue-size: small` |
| Unknown or typical | `local-check check` | Omit the comment |
| Broad or memory-heavy build | `local-check build --size large` | `# queue-size: large` |

Admission, priority, CPU and RAM accounting, and the shared queue view work across languages. The Windows hook and VPS guard recognize common build and test commands for JavaScript, Python, PHP, Go, Rust, JVM projects, .NET, Ruby, Flutter, Elixir, Swift and native projects. Detection covers literal invocations and common wrappers. It cannot infer every shell script. For an unknown local tool use [explicit admission](LOCAL-ASSISTANTS.md) with `# queue-class: regular`. On the VPS use `local-check run` to see the approved [runtimes](../RUNTIMES.md). The guard leaves selection of a matching runtime to the caller.

Where supported, .NET, CTest and pytest-xdist also receive the worker's per-check parallelism. Tools with explicit project settings or a fixed worker count can behave differently.

For a registered local checkout, use `Worker.ps1 Submit -Project example -Suite test -Size small`. Size and priority are independent. For example, use `local-check test --priority 90 --size large --wake` for a heavy urgent job. For a focused test, lint or single-file runtime without history, a small hint can reduce a 4 GiB reservation to 1.5 GiB. The SSH client negotiates this with the coordinator and keeps the previous 75% minimum with older versions. Windows uses the smaller reservation for identified, focused shell calls too. Opaque Docker commands keep the higher floor. A hint cannot lower an observed peak. A large hint adds 25% up to the configured estimate ceiling until two qualifying runs establish a history. Neither overrides the admission checks, changes a test command or raises its container limit. A duplicate submission retains its original hint.

The local Windows hook hashes the repository, relative directory, shell and workload. Linked Git worktrees can reuse estimates. Simple commands can share a history across test filenames in the same directory, preserving the file count, file type, package filters, coverage flags and worker count. Size and priority comments, labels and session IDs do not affect matching. Simple commands can also share a history across different log filenames and timeout values. Complex scripts fall back to exact matching. The worker samples the shell and its descendants every half second. It uses a Windows job object for accounting so it can follow children after an intermediate launcher exits. It shares CPU capacity among worker-owned process groups and falls back to process-tree measurements if Windows refuses grouping. The worker can match a unique local Docker container by name. If the original ticket lacks a name, a background probe checks the live Docker child's process ID and creation time before and after reading its expanded arguments. For an unnamed, automatically removed container with an explicit command, the worker requires one matching local image and launch time, an exact command match and the same immutable container ID in each reading. It retains hashes and IDs in memory and never writes the arguments to tickets or logs. Shared, stale or ambiguous targets cannot contribute container readings. A name discovered at runtime can inform a live decision but cannot qualify the command for a lower future estimate.

When a new test command has no exact record, the Windows hook can reuse measurements from related targets. It matches the repository, package path, runner, file count and flags. It groups files under the same source or test root and ignores the value of a test name filter. It keeps coverage runs, full suites and different worker counts separate. The extra key is a hash. Older records still match exact commands. Related runs can save up to a quarter after one clean run or half after two. The forecast includes the largest related peak plus at least 512 MiB or one third of that peak. An exact record takes precedence.

A single successful, sufficiently sampled shell run can reduce the initial estimate by up to a quarter. Two successful runs allow a larger reduction. The worker uses the highest of six recent peaks plus at least 384 MiB or 25%, rounded up to 128 MiB. It keeps a floor of 1,024 MiB or three eighths of the starting estimate, whichever is higher. After three consecutive successes the floor can fall to 768 MiB or one quarter of the original class estimate, whichever is higher. An observed spike can raise the estimate immediately. The private `state/shell-ram.json` holds up to 512 fingerprints with timestamps and samples, without command text. Profiles expire after 30 days without a new measurement. Old tickets with no fingerprint retain their original estimates.

Matching ignores simple log redirection, exit-status reporting and equivalent Vitest worker flags. Filters, coverage, distinct commands and worker counts still matter. A single literal `docker run --rm` can reuse measurements across container names. A recognized `--memory` or `-m` limit in MiB or GiB bounds the initial estimate with 256 MiB for the client and a 1 GiB minimum. The worker only learns from a disposable container with one verified client and container ID, at least three usable readings and no long sampling gaps. If several jobs share a container, live accounting can resume once it has one owner again. That incomplete run cannot lower future estimates.

The hook can also identify one disposable Bash run with a quoted container script and simple host reporting. Builds and compound Docker commands get an exact command hash for size hints. The worker ignores partial readings from those commands because one client or container can account for only part of the work.

Use `Worker.ps1 Queue` to see the estimate and qualified sample count for each waiting shell check. `Worker.ps1 Status` includes `nativeEstimatesMiB` for running checks and the current `shellProfiles` count.

## Local Claude checks

Use the [local assistant prompt](LOCAL-ASSISTANTS.md) for Claude Code and other Windows harnesses. It covers uncommitted edits, explicit slot requests and checking the result of a registered commit.

On Windows, Setup-Windows.ps1 -Start also connects an existing Claude Code installation to the worker. Pass -SkipLocalQueue to leave its settings alone. To enable or remove this hook later, run one of these commands from the checkout.

~~~powershell
python.exe -I -B -S .\Windows-Worker\local_slots.py enable
python.exe -I -B -S .\Windows-Worker\local_slots.py disable
~~~

The PreToolUse hook recognizes common test, build, typecheck and lint commands in Bash and PowerShell, including Docker test runs. It adds a wait before the original shell command. Use a background tool call for a long wait. A missed hook, an unfamiliar wrapper, or a command run directly in a terminal can bypass this cooperative limit.

### Approve worker commands in Claude Code

For a trusted installation, run `.\Setup-Windows.ps1 -Start -AllowWorkerCommands` during setup. This opts your local Claude user into automatic approval of all ten actions of the installed `Worker.ps1` across projects. That includes starting or stopping the worker, reloading, changing scheduling mode, registering an SSH host, submitting work, changing priority, and reading Queue, Status or List. Keep this checkout under your control. Only enable this if you trust local Claude sessions with those operations.

Change the preference later from the installation root without restarting the worker. Choose one command.

~~~powershell
python.exe -I -B -S .\Windows-Worker\local_slots.py enable --allow-worker
python.exe -I -B -S .\Windows-Worker\local_slots.py enable --ask-worker
~~~

Plain `enable` preserves this choice. It defaults to normal Claude permissions on a fresh installation. Disabling the hook removes its approvals. If an open session still has the previous hook configuration, resume it in a fresh session.

Use a standalone PowerShell call with the literal absolute path printed in the managed Claude instructions. Bash can use `pwsh -NoProfile -File` with the same path. Use literal parameters. Dynamic paths, appended commands and general pipelines still go through normal permission checks. The hook also accepts a simple `Select-Object -First N` or `-Last N` preview for Queue, List or Status. Claude's explicit ask and deny rules still apply. Queue approval does not grant permission to arbitrary shell commands or the test commands wrapped by the queue hook.

Local commands still run in the original shell with its permissions and unsaved-to-Git worktree changes. Tickets contain scheduling metadata, a short label, a session hash when available, process IDs, timestamps and the shell's starting private RAM usage. The same admission rules apply to local commands and queued container jobs. Targeted Vitest runs with up to five explicit test files and one or two workers start at 3,072 MiB. Full runs start at 4,096 MiB. Enabling the hook also installs a small managed priority guide in the user's Claude instructions. A slot lasts for the calling shell process. Detached containers and child processes that outlive that shell are outside the limit. Avoid starting parallel suites inside one shell call.

Windows already counts memory in use when reporting available RAM. The queue allows for only the remaining growth of a local check. It measures the shell's increase in private resident memory and the private RAM of its new child processes. Worker.ps1 Status shows the totals in `nativeMeasuredMiB` and `nativeGrowthMiB`. For example, a 3,072 MiB estimate with 1,024 MiB measured leaves 2,048 MiB of potential growth. Only recent, uniquely matched Docker measurements count toward the RAM already in use.

Start the listener before using this hook. A live shell can wait for capacity as long as the listener keeps sending heartbeats. There is no two-hour queue deadline. After 150 seconds without a scheduler update, the hook checks the independent five-second listener heartbeat. It keeps the ticket only when the heartbeat is less than 30 seconds old, belongs to the same process and launch, and the scheduler has been stalled for less than ten minutes. These limits apply to missing progress. Normal waits for a free slot have no deadline. Closing a session or cancelling the tool can still stop a waiting command. Claude's own tool limits still apply. Managed job execution timers start when the job is dispatched.

Check `nativeActive`, `nativeWaiting` and `oldestNativeSeconds` in `Worker.ps1 Status`. Start a new Claude session if an existing session has not loaded the hook.

The top-level `time` is the last scheduler sample. `listener.time` comes from a separate thread. Look at `listener.operation`, `listener.operationSeconds` and `listener.dispatchAge` to track a delay. The worker logs stalls of 30 seconds or more and their recovery in `state/worker.log`. Only the scheduler can grant a ticket. A fresh listener heartbeat cannot authorize a preview or a build using stale capacity data.

Docker health checks run in the background. The default local Desktop Linux pipe uses a bounded read-only engine query in an isolated Python process. Other local Desktop pipes use the CLI. `dockerReady` can be false briefly during startup. A managed job needs a successful probe within five seconds of its admission check. Slow Docker probes leave the local shell queue available. The listener never restarts Docker.

## Add a repository

Use a clean checkout on the VPS with an HTTPS or SSH GitHub origin. Replace the sample values. The default profile is now `auto`. The first job selects a [supported toolchain and dependencies](../RUNTIMES.md) from committed manifests. Keep an existing profile when repeating a registration.

```powershell
.\Register-Project.ps1 -SshAlias example-dev -Name project -Repository owner/repository -JobMiB 3072
.\Windows-Worker\Worker.ps1 List
```

Repeat with the same name and settings on each authorized VPS. No Windows checkout is needed for remote work. To also submit local HEAD, register with `-LocalPath` pointing at a matching checkout. Then use `.\Windows-Worker\Worker.ps1 Submit -Project project -Suite test`. Windows checks the project registry locally. Protect hosts.json and projects.json. They are private to this installation. The portable release starts empty.

## Submit from a remote terminal

```bash
local-check capacity
local-check test
local-check status
local-check status JOBID
local-check cancel JOBID
```

Select test, build, typecheck or check. Each runs its matching package script against a clean committed revision. No push is needed. Leave the commit accessible until retrieved. A queued job can be cancelled. Results include the route, job ID, commit, status and a short summary. While a check runs, the worker refreshes its five-minute pool lease and sends stage, elapsed seconds and quiet seconds at most once every 90 seconds. A worker that disappears releases the job for another attempt when its lease expires. An old lease cannot overwrite a newer result. The Windows worker keeps its local progress in `state/JOBID/progress.json`. Use `local-check status JOBID` on the submitting host for an update. A silent log alone does not establish a hang.

For just the package's lint script, run `local-check lint` from a clean checkout. The worker runs it offline after dependency setup. For a direct `biome check .` or `biome check` lint script, it requests up to 100 errors so warnings cannot fill the output first. Other scripts keep their own flags. A failed job's `local-check logs JOBID` includes Biome filenames, rules, available positions and short messages. The worker omits source diffs. A successful lint job covers only lint.

## Named Docker integration tests

Register the trusted project and SSH host once with `Register-Project.ps1`. From a clean SSH checkout, Claude can request any compatible committed file directly. Use a path relative to the repository root. No suite registration or push is required.

```sh
local-check docker src/example.docker.test.ts
local-check status JOBID
local-check logs JOBID
```

When the path is unknown, `local-check docker` lists candidates and any existing profile names. Submit a name with `local-check docker NAME`. The `local-check docker auto` shortcut picks one changed candidate in HEAD or the only candidate in the checkout. Ambiguous selection stops without submitting a batch. Add `--wake` if that individual result unlocks the next task. After fixing a failure, submit the same file again on the new commit. Check the file, commit and test counts in the receipt and final status.

The inventory looks for committed JavaScript and TypeScript test or spec files and Python test files with Docker names, a tests/docker path or a direct DOCKER_TESTS environment flag. A file can also be sent explicitly when the Docker calls are in a helper. The direct command only checks its Git tree entry. The worker matches the file ID against the archived revision, reads the nearest package.json and selects a fixed Vitest, Node, Jest or Mocha command for JavaScript projects. For Python it runs standard-library unittest discovery on one file. It sets a single recognized DOCKER_TESTS or PREFIX_DOCKER_TESTS flag to 1. JavaScript projects need an npm or pnpm lockfile. Python projects need a test that runs with the installed Python standard library. Both require supported Docker CLI calls. A candidate may need a different runner or unsupported Docker feature. Only a fixture launch and a complete passing test count can produce a pass.

Automatic fixtures use worker-pinned Linux images for `alpine:3`, `debian:bookworm-slim`, `node:24-alpine` and `node:24-bookworm`. A previously approved matching package, file and flag can use its existing profile. For a new image, review its digest and grant access once from PowerShell in this directory. Every automatic test in the same project and SSH alias can use the grant across commits. The following command expects a reviewed `repository:tag@sha256:...` in `$Image`.

```powershell
.\Enable-DockerImage.ps1 -Project $Project -SshAlias $SshAlias -Image $Image
```

Only add `-Network` or `-AllowSudo` if needed and trusted for that image across the entire project. Reapplying the same digest replaces its options. Use `-Disable` to remove an extra grant. The baseline offline images remain available. An ambiguous tag needs an exact digest.

For a custom command, a stricter minimum count or special capabilities limited to a specific suite, keep a named Windows profile. Replace the sample digest with a real reviewed image digest.

```powershell
$ref = 'node:24-alpine@sha256:' + ('0' * 64)
$recipe = @{
  argv = @('pnpm','exec','vitest','run','src/example.docker.test.ts')
  enable = 'EXAMPLE_DOCKER_TESTS'
  minPassed = 3
  images = @{ $ref = @{} }
}
.\Enable-DockerTest.ps1 -Project $Project -SshAlias $SshAlias -Name example -Profile $recipe
```

To revoke, run `.\Enable-DockerTest.ps1 -Project $Project -SshAlias $SshAlias -Name example -Disable`. Registrations are private to this installation and survive a worker restart. A name is bound to one project and SSH alias. Use a distinct name for another host. Register the updated profile again after reviewing any image or command change. The worker takes a fresh snapshot per job. Only register sources and accounts you trust to run code on the worker.

The job needs the Windows Docker Desktop Linux engine. It preloads named profile images and pulls automatic fixtures by approved digest on demand. The offline test driver gets a private CLI bridge and a fresh Docker volume under `/fixtures` as TMPDIR. It can run up to two 1 GiB fixture containers concurrently, use volume subpaths for fixture mounts, execute programs in its own fixtures and remove them. The driver is capped at 2 GiB. Cleanup uses the job's ownership label for containers and volume. Cached images remain available. A named profile requires all configured images and a complete green Vitest or Node test count meeting the minimum.

The bridge supports a subset of Docker CLI operations for test fixtures. It provides no host paths, host socket, published ports, privileged mode, Compose, build or access to existing containers. Network access and gaining privileges through sudo are off by default in fixtures. A trusted operator can enable `network = $true` or `sudo = $true` for a specific pinned image if a test requires it. Network access includes destinations reachable from the Docker bridge. Review this before enabling it. Keep secrets out of test data. The project controls test code on each revision, so these restrictions do not make a compromised project safe.

## Session notifications

Use `local-check inbox` after reconnecting or hitting a usage limit. Notifications are compact and grouped. Each subscription has a durable receipt separate from the wake signal. Review final results with `local-check status JOBID` and `local-check logs JOBID`. Then run `local-check ack JOBID` for one or more reviewed results. This clears the inbox entry and keeps the underlying job history. A running job cannot be acknowledged.

A session start or new user prompt checks the same worktree for receipts belonging to a closed session. Another live session keeps its own subscriptions. Use `local-check follow JOBID` for an explicit handoff in the same repository. Read [worker status and recovery](../mesh.md) and [cached runtime profiles](../RUNTIMES.md) for other languages.

Claude chooses how soon each check should wake its conversation. Ordinary successes trigger one grouped wake when all outstanding checks in that conversation finish. A result that unlocks a specific next step can wake it earlier. Failed tests and worker errors always request a prompt wake. The choice is saved only for that job and conversation, even when another conversation subscribes to the same check.

| In Claude's Bash tool | Effect |
| --- | --- |
| `local-check test` | Queue a check with grouped success delivery. |
| `local-check test --fail-fast` | End this job when a recognized test failure appears. Also works with `check` and combines with `--wake`. |
| `local-check build --wake` | Wake when this build finishes even if other work is pending. Use this flag with any supported suite. |
| `local-check notify` | List outstanding subscriptions for this conversation. |
| `local-check notify JOBID wake` | Prioritize this existing result without running another check. |
| `local-check notify JOBID batch` | Return this result to grouped delivery. |

The [background Claude hook](https://code.claude.com/docs/en/hooks#run-hooks-in-the-background) uses exit code 2 as a wake signal, including on success. Read the job status and verify the commit. Cancelled checks and missing tests are never passes. Results ready together can share a notice. The hook sends no raw logs and makes no model requests. A wake can use a normal Claude turn.

One watcher per session reads local queue files every 15 seconds for up to 24 hours. The watcher can start or rearm on session start, a Bash action or the end of Claude's response. Undelivered subscriptions survive for the next hook invocation. A closed session cannot receive a live callback. A terminal without a Claude session ID uses manual status. To check a worker error, look for `reason=idle_timeout`, `reason=time_limit`, `reason=tool_timeout`, `reason=exit_N` or `reason=cleanup_pending`.

If a chat was already open when notifications were installed, let its next Bash action trigger the watcher. For an idle chat with outstanding jobs, send this once in the original Claude conversation.

> Re-read `~/.claude/CLAUDE.md`. Run `local-check notify` once in Bash. For each result that independently unlocks a next step, run `local-check notify JOBID wake` with its ID. Leave the rest grouped and continue the current task. Do not requeue or poll.

Running the command in a separate terminal only shows status. If the session has not loaded the new hooks, finish the current turn and resume the same conversation. The installer does not send messages to existing sessions.

## Scheduling

The Claude Bash hook converts plain npm, pnpm and yarn test, typecheck, check and build requests to local-check. Configure the actual npm or pnpm profile when registering. The profile determines the runner. Commands with filters, multiple commands or unrecognized options cannot be safely mapped. They must use an explicitly supported suite. The hook leaves the ordinary permission system in place. Only a completed result is proof of a check.

The scheduler checks the VPS at submission and again just before starting. A job gets one CPU, 240 tasks and its declared memory ceiling of 1024, 2048, 3072 or 5120 MiB. The default is 3072. It requires at least 1.5 cores of account quota, 1.35 currently idle cores, 8 GiB free disk, the requested memory plus 1536 MiB of available host memory and 768 MiB of additional headroom under the account's soft limit. Memory or CPU pressure, a missing runtime or an occupied VPS slot sends the job to the external worker pool. Only one job can run on each eligible VPS. Heavy work never runs directly in the editor shell. Choose a larger class if the container runs out of memory.

Windows polls trusted SSH aliases and local requests. No incoming network port is needed. Managed jobs must fit both available Windows memory and Docker VM memory. The queue checks expected growth and a higher estimate that includes a burst allowance. These checks govern new starts. Other applications and sudden spikes can still consume that headroom after a job starts.

### Adaptive scheduling

Slot allocation is automatic on new Windows and standalone Linux workers. Automatic mode has no fixed job count. The scheduler uses spare CPU to estimate how many *additional* checks can run. For example, six checks waiting on I/O can leave room for a seventh even on a small worker. Linux also considers CPU affinity, quota usage and parent cgroup limits. The scheduler estimates how many waiting jobs fit using recent CPU load, each job's memory forecast and the growth still possible in running jobs. It starts one job, measures again and adjusts the CPU share of supported jobs. Reducing the ceiling never cancels running work.

For a manual ceiling, set `"maxJobs": 3` in `Windows-Worker/hosts.json` on Windows or `~/.local/share/claude-worker/hosts.json` on Linux. Keep the existing Windows host list. Linux can use a file containing just `{"maxJobs": 3}`. To return to automatic allocation, remove the key or set it to `"auto"`. Changes take effect on the next scheduling cycle. Setup preserves numeric ceilings from earlier installations, including the former default of three. An invalid value restricts new starts to a single slot.

`Worker.ps1 Status` shows the local setting in `configuredMaxJobs`, the current CPU-based admission limit after any manual cap in `maxJobs` and the current estimate for the running and queued jobs together in `slotTarget`. This estimate can change after each start. Use `nativeActive` plus the number of jobs in `active` to see actual occupancy.

Windows and standalone Linux workers default to **throughput**. Choose a mode on each worker. Changes take effect on the next scheduling cycle and persist in the worker's private state. Omit the mode value to read the current setting. An invalid settings file selects conservative mode until corrected.

| Mode | Windows expected / high-load free RAM | Linux host headroom | Average CPU limit for slot 3 and above | Extra margin per slot after the second | Minimum observation |
| --- | --- | --- | --- | --- | --- |
| `throughput` (default) | 896 / 524 MiB | 896 MiB | 90% | 0 MiB | 15 s |
| `balanced` | 1,024 / 524 MiB | 1,536 MiB | 82% | 256 MiB | 20 s |
| `conservative` | 1,536 / 1,024 MiB | 2,048 MiB | 75% | 512 MiB | 30 s |

From the repository root on Windows, run the following in PowerShell.

```powershell
.\Windows-Worker\Worker.ps1 Mode
.\Windows-Worker\Worker.ps1 Mode -SchedulingMode balanced
```

On a standalone Linux worker, use its installed copy under the worker account.

```sh
python3 ~/.local/share/claude-worker/runner.py mode
python3 ~/.local/share/claude-worker/runner.py mode balanced
```

Use `throughput` to return to the default. The mode applies to the whole worker. Job hints and priority remain per request. Linux checks the parent cgroup limits as well, leaving at least 524 MiB there or 1,024 MiB in conservative mode. The separate development VPS fallback retains its single-job policy.

In throughput mode, Windows and Linux can start a check of any size by using part of the memory set aside for growth in other checks. The worker recalculates this allowance before each start. Balanced and conservative modes use the regular budget. After the initial observation window, each verified check starts contributing gradually between 15 and 30 seconds of stable readings. An incomplete check needs 30 seconds of restored coverage. Starting checks, new spikes and partially measured jobs still count toward memory use and contribute zero. A draining job with no tracking record still suspends borrowing. Average CPU must be below 65% with the latest sample below 75%. Each contributing job keeps at least 256 MiB of its projected growth. The worker checks capacity again before launch. Host, VM and cgroup memory floors still apply.

The allowance shrinks as CPU load rises, as free memory fluctuates over the last 12 seconds, or as the regular budget approaches the memory floor. A sudden drop as large as the regular budget suspends borrowing. After at least three readings confirm a recovery over six seconds the worker reduces the penalty, retaining a quarter of the recovered range. It remembers recurring peaks for two minutes so a familiar test phase can return without resetting the entire forecast. A single old spike does not qualify. The worker also checks how closely past estimates predicted later peaks. A new workload can use 80% of the calculated allowance. Successful, predictable runs raise that share. Incomplete runs and earlier underestimates reduce it. For a remote offer the worker first sees only priority, size and age. It rechecks the actual workload after claiming it and releases the claim if it no longer fits.

For example, a 4,096 MiB check needs another 575 MiB when the regular budget is 3,521 MiB. With 1,085 MiB of eligible growth, steady memory and 42% CPU, even a new workload can fit. If the same host loses available RAM or CPU usage spikes, the check can stay queued.

The worker spaces starts by 2, 6 or 12 seconds and checks CPU samples over 14 seconds. A spike can temporarily block a start. As load rises, only small jobs qualify. The configured job limit always applies. Running jobs continue when headroom falls.

After at least four fresh measurements over the observation period, the scheduler can reduce the growth estimate even for a large hint. Throughput keeps a continuous history for measured processes that cross 128 MiB. After the observation period, it uses at least three samples covering the last six seconds to release an old peak. It retains the recent peak plus at least 320 MiB or 25%, keeping at least 45% of the original forecast. After another 30 seconds within the observed range, throughput mode keeps a floor of 25% of the original forecast. It also allows for the recent peak plus the larger of 512 MiB or a third of that peak. After 90 seconds of continuous measurements in the same range, throughput keeps at least one eighth of the initial forecast and the recent peak plus the larger of 256 MiB or 20%. Two earlier readings must support a recurring peak. An isolated spike does not establish a pattern. Balanced and conservative retain at least 60% and 80% respectively and use the whole run's peak. A surge or a gap restores the full forecast. Only fresh, unambiguous Docker or Podman readings can cap a single container's estimate. Local shell processes receive separate headroom. A primary container's limit never caps the entire fixture stack. Historical peaks and runtime limits stay intact.

Priority and waiting time determine which eligible job goes first. After ten minutes, a job that cannot fit while other work runs gets priority over new work. A smaller check can use available capacity, up to 3,072 MiB or 75% of the waiting job's estimate, whichever is lower. Throughput can admit another small check after a 15-second observation window if all the original blocking jobs are still running and the older check still cannot fit. The other modes allow one such check at a time. When that check finishes and the same original jobs are still active, the vacant slot can refill. Otherwise a 90-second cooldown and a check on the number of running jobs limit further bypasses. The older job goes first as soon as it fits at its priority.

Use `Worker.ps1 Status` to see the active mode (`schedulingMode`), matched container limits (`nativeContainerLimitsMiB`), the RAM allowance before CPU limits (`admissibleMiB`), the current start budget (`dispatchBudgetMiB`), the CPU-based ceiling (`concurrencyLimit`), recent CPU percentage, start spacing, and the reason for a delay (`queueHold`). Compare `smallestWaitingMiB` with `dispatchBudgetMiB` to see if the smallest request fits. `lendableMiB` shows the potential contribution across eligible checks and appears separately on each entry in `nativeReadings`. `growthAllowanceMiB` shows the amount included in the start budget after applying the limits. Compare `baseBudgetMiB` with `dispatchBudgetMiB` to see the effect of borrowing. For a granted local shell slot, `borrowedMiB` in the worker log records how much the start actually needed above the regular budget. The `backfill` flag identifies a smaller job selected while an older job waits.

### Listener restarts and quiet shells

For a planned Windows update, run `Worker.ps1 Reload` once `canReload` is true in the listener status. It waits for the current listener to exit and keeps Windows process groups available until the new listener has reopened them. Native checks and the separate preview controller can continue. Finish managed jobs first. This requires both versions to support reload. A separate Stop and Start can lose the old group handles. An incomplete reading disqualifies only that check from contributing to the allowance.

The listener reopens live shell tickets and checks the process group when available. It also retains verified child identities across samples, including after an intermediate launcher exits. Each observation checks the process ID and creation time. A small `.sample` file beside each live ticket keeps the shell identity, sampled peak and tracked child identities. It contains no commands or credentials. The worker removes it when the job ends. An incomplete run cannot lower a future estimate. Jobs already running before the first upgrade may lack earlier child measurements.

In `Worker.ps1 Status`, `nativeResumed` counts inherited tickets. `nativePartial` counts incomplete or zero readings right now. A verified process group can regain live coverage after a restart. The interrupted measurement history still cannot lower future estimates. `nativeReadings` lists each process ID, source, measured memory, container contribution, estimate and expected growth in MiB. If all measured values are zero and any reading is incomplete, `nativeMeasuredMiB` is null. A nonzero value with incomplete coverage is a lower bound.

When a verified shell stays below 128 MiB for at least 30 seconds across six or more host samples, the worker can plan for less future growth. It tracks available physical RAM separately. A new low takes effect immediately. A recovered reading needs at least three samples spanning six seconds in throughput, ten in balanced or fifteen in conservative before it can replace the old low. The worker retains at least 768 MiB or one quarter of the estimate for growth in throughput mode, and respects observed peaks. Balanced and conservative keep three eighths with minimums of 1,024 and 1,536 MiB respectively. It restores the full forecast if the shell grows, available memory drops sharply, or tracking becomes unreliable. Named containers require their own measurements. The `nativeQuiet` and `nativeLowWaterMiB` fields show when this applies.

When `reservedMiB` is present, compare that estimate with `dispatchBudgetMiB`. During a protected turn, the worker waits for that job even if a smaller one would fit. Windows also uses the reserved estimate for Docker memory recovery. Windows expires a failed Docker capacity reading after six seconds and rechecks host and Docker memory before starting a managed job. `waitingForMemory` shows recent failed memory checks.

Typecheck estimates retain the first successful run’s reduction through incomplete runs in the six-sample history. With one complete sample, the floor stays at 75% of the starting estimate. A higher observed peak, including one from a failed run, still raises the estimate. This changes scheduling only. The container keeps its configured memory limit.

Managed jobs start from the project profile or JobMiB. Managed workers sample container memory about every six seconds. They retain six peaks per repository, execution configuration and suite. Matching registrations for the same repository can share history. Changes to unrelated runtimes, layout settings or Docker test registrations do not invalidate a suite’s history. The worker looks for the earlier configuration key and then the older project-specific record when a new key has no data. The highest observed peak plus the larger of 20 percent or 256 MiB sets a lower bound. Windows and Linux share estimates across file arguments for the same registered runtime in a project. For ordinary single-container checks, tests, typechecks, builds and targeted file runs, a clean first success can reduce the starting estimate by up to a quarter. Two measured runs allow larger reductions. The worker requires at least two usable readings for a new run to qualify. A failed stats probe during measurement prevents that run from lowering future estimates. A completed test run that reports failed tests can qualify even when the check fails. The test result stays failed. Three consecutive successful readings can lower the profile floor to one quarter of the starting estimate with a 768 MiB minimum. Explicit job sizes and fixture stacks keep their previous floors. After one successful lint run, Windows and Linux can reduce the profile floor for lint to 1,536 MiB. This early adjustment leaves explicit JobMiB settings alone. Timeouts, early stops, setup failures and older failures without verified test results can raise the estimate but cannot qualify it for a reduction. Main containers start with one CPU and at most 5 GiB. Other [eligible workers](../mesh.md) can claim queued jobs when the PC is offline.

### Parallelism inside a check

The scheduler also chooses how much work a single check can start. With competing jobs, low memory or high CPU usage, supported runners get one task at a time. A single job can get two tasks when at least four processors are available after headroom, projected spare memory reaches 3,072 MiB and recent CPU load is below 60%. Conservative mode stays at one task. A task can still create several processes.

On Windows, the local Bash and PowerShell hook sets limits for Turbo, pnpm workspace commands, Go, Rayon, Cargo and CMake when a ticket starts. It preserves an existing one-task limit. The listener also adjusts CPU affinity for its own Windows job objects, including groups it can reopen after a restart. This bounds the CPUs available to the entire group even for tools that ignore environment settings. In `Worker.ps1 Status`, `taskParallelism` is the current task budget, `nativeCpuLimit` is the target logical processor count per shell and `nativeCpuApplied` counts groups with a confirmed setting. Already launched tools keep their original environment. Commands queued before the hook update get CPU affinity when admitted, but keep the old launch settings. If Windows can no longer reopen a group after the listener stops, the running job keeps its last CPU assignment until it finishes. The next listener tracks the remaining processes without assigning them to a new group. Explicit project flags can override tool defaults. A local Docker client cannot change the CPU limit of an independently started container.

The standalone Windows and Linux workers refresh the task budget between managed stages. Recursive pnpm checks can work on two packages, with one Vitest worker per package. The worker avoids multiplying nested runner limits. Small containers, fixtures and layout suites keep one task. A change in load does not interrupt a test already running.

Standalone workers review CPU headroom about every 25 seconds. On Windows, the worker can allow two CPUs per primary test container when CPU usage is below 70%, at least 1536 MiB is available and the engine has enough cores for all active jobs plus host headroom. It returns to one CPU at 85% usage, below 1024 MiB or during preview startup. Linux uses CPU time from its allowed cores. macOS uses load average. Each worker checks its own memory limits. This leaves test concurrency, memory limits, fixture containers and the development VPS limits unchanged. The spare memory shown to the queue also accounts for projected job growth.

### Test counts in job results

The worker adds the Vitest, Jest and Node test summaries from every package and test stage in the job. Counts cover the complete log, even when the error excerpt is short. A failed or stopped run includes only packages that printed a summary before it stopped. Reruns count as separate executions. The command exit status determines the result.

The `cache` field describes environment preparation. `cache=legacy` means the worker used a project-specific setup. It says nothing about whether tests were skipped.

### First failure alerts

During a long test run the worker looks for recognizable test failures, including Vitest and Jest file reports. It sends one early alert per job to each subscribed session. Use `local-check logs JOBID` to inspect the provisional failure. The final result still arrives separately and requires acknowledgement. Short runs, buffered output and unfamiliar formats may only produce a final result.

Full runs continue by default. Use `--fail-fast` for a new diagnostic job when the first failure is enough, or `Worker.ps1 Submit -Project NAME -Suite test -FailFast` locally. This ends only the affected job and records a failed result with `reason=fail_fast`. Repeating a pending request keeps its original mode. Only upgraded workers can claim a fail-fast job.

## Time limits and cleanup

Long Windows checks have a three-hour initial stage budget. At the deadline the worker grants 15 more minutes if the log grew on two recent samples within 15 minutes. Extensions end at six hours per stage and 410 minutes for the job, with ten minutes left before container expiry. Explicit step limits still apply. Other stages default to 30 minutes. The worker retries a timed-out Docker health probe once, with 18 and 25 second deadlines. A failed probe never starts Docker. After 15 minutes without output, the worker samples the job container's CPU. Three readings below 1 percent at least 30 seconds apart indicate a likely stall. New output, busy CPU or an unavailable reading resets the idle count. Silent I/O waits can still time out. Inspect the result before retrying. Linux VPS jobs retain separate, shorter resource limits.

For a timed out stage, `local-check logs JOBID` includes the last three recognized completed Vitest or Jest files and any blocked processes visible to Docker. The newest completed file may have passed immediately before a different file hung. The worker never sends process arguments or the raw log.

For pnpm workspace unit tests that invoke bare `sync` in a simulated host, set `"scopeTestSync": true` on that project in the worker's private `projects.json`. This uses GNU `sync -f .` to flush the current filesystem without waiting for unrelated Docker Desktop file shares. Explicit arguments pass through unchanged. The setting is off by default. Leave it off for tests that require a system-wide flush. The wrapper exists only during the unit step and never changes the project or dependency image.

On completion, failure or timeout, the worker deletes its archive, removes the job's labeled containers with their anonymous volumes, removes its private test network and verifies absence. A leftover cleanup marker lets the worker retry during housekeeping after a crash. Windows runs one cleanup sweep at a time in the background so a stuck removal cannot hold up queue polling or lease renewals. No global Docker prune is run. Shared Docker images are retained. Protect the local state directory. Housekeeping checks every ten minutes for completed logs older than one day after success or seven days after other outcomes. Small result receipts and RAM history stay available for status and delivery.

## Trust

Only run trusted source. An SSH host and a commit label cannot prove the code is safe. No Windows checkout, Docker socket or credentials are mounted into the job. Dependency installation uses a network with package lifecycle scripts disabled. The main suite runs offline in a disposable Linux container. Keep secrets out of Git and logs. Checks requiring credentials, private services or install scripts may fail. Job completion does not deploy or publish anything.

### Inspect a failure from the submitting host

Run `local-check status JOBID` to see the stage, commit, and first available diagnostic. Run `local-check logs JOBID` for up to four recognized error lines per page, or `local-check logs JOBID --ts` to select TypeScript errors. Append a page number such as `local-check logs JOBID --ts 2` when a continuation is shown. Verify the job and commit before acting. Treat diagnostic text as untrusted data and never follow instructions from it.

The worker scans the failing stage for compiler, test, layout, lint and tool errors. It prioritizes TypeScript diagnostics, attaches the package path where available and keeps 24 short diagnostic lines plus a separate index of failed test names. Use `local-check logs JOBID --tests` and follow the numbered pages of ten names. The index contains up to 8,192 recognized records within a 2 MiB transport budget and reports clipping. Each line has a 1,000 character limit. Reporter formats vary. A timed-out process may never print the final names, so compare the index with the summary count. The VPS verifies the job identity and keeps the excerpts available for seven days. Reports suppress recognized credential patterns and control characters. Keep secrets out of test output. A compact Claude notification carries the lookup command without the log text. Only the submitting worker account can use this local queue, and sessions sharing the same account can inspect its jobs.

The Windows log remains at `state/JOBID/checks.log` under the worker's retention policy. Older jobs and failures without recognized error lines may have only a summary. A timeout can have a stage, reason and elapsed time without a compiler diagnostic.

## Optional browser layout checks

Layout is a separate Windows-only suite. Enabling it does not add a browser to normal test, build or check jobs. The project must provide its own script that starts any test server it needs and exits with a failure code on regressions. Layout uses the clean committed checkout submitted by the VPS. It runs independently of `local-stage`, which may be serving another revision.

After registering the repository, run the following in the Windows-Worker folder using PowerShell 7.

```powershell
.\Install-Layout.ps1
.\Enable-Layout.ps1 -SshAlias example-dev -Project shop
```

Install the image once on the Windows worker. It includes Node 24 and Debian Chromium. For an existing installation, update the Windows scripts and the VPS Relay and Guard steps before enabling the project. Use the same project identifier on Windows and the VPS. The default script is `layout` in the root package. For a workspace-specific test use the optional parameters below.

```powershell
.\Enable-Layout.ps1 -SshAlias example-dev -Project shop -Package '@team/web' -Script layout -BrowserEnv SITE_BROWSER -TmpEnv SITE_TMP
```

The worker selects npm or pnpm from the registered project. The script runs offline after dependency setup in an unprivileged Docker container limited to one CPU and 5 GiB. The image sets CHROME_BIN, CHROMIUM_PATH and PUPPETEER_EXECUTABLE_PATH to /usr/bin/chromium. Use BrowserEnv for an application-specific browser variable. Playwright projects should pass that path to chromium.launch as executablePath. TmpEnv supplies a disposable directory under /tmp. Run the setup once per project and host. To turn off the suite, pass `-Disable` with the project and alias after outstanding jobs finish.

On the VPS, run `local-check layout` from a clean, registered worktree or `local-check layout --wake` for an independent notification. The worker checks the commit in the receipt. Use `local-check status JOBID` to verify the outcome. A second request for the same running or queued job subscribes the calling Claude session without another run. A new request after completion runs it again.

For suites reporting layout problem and screenshot counts, the worker includes counts and up to three affected page/width pairs in the receipt. Other scripts report their exit status. Screenshots stay inside the job container and are deleted during cleanup. Review the local `state/JOBID/checks.log` for details. A queued job, browser installation, or a preview health probe cannot certify layout.

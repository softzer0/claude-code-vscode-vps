# Shared queue instructions for local assistants

Use this prompt with Claude Code, Codex or another assistant running **on the Windows worker PC**. Supply the absolute path to the installed `Windows-Worker` folder once. A second clone of this repository can have a different, empty queue.

## Prompt to paste

~~~text
Use the shared Windows worker for resource-intensive local tests, builds, lint,
type checks and Docker checks. The installed worker folder is <WORKER_DIR>.
Read LOCAL-ASSISTANTS.md in that folder and follow its examples.

1. Check the current worktree, Git status and intended commit. Check the
   listener, running work and queue. Reuse a matching outstanding check when
   you can verify its identity. A similar label alone is insufficient.
2. Pick one route per check. For edits on disk, use the enabled local Claude
   hook or, in other harnesses, a fresh PowerShell slot. For a registered
   committed revision, use Worker.ps1 Submit only after checking the
   registered checkout's HEAD. Never add a second queue around a queued job.
3. Use normal size and priority 50 by default. Hint small for a focused test
   and large for a full or memory-heavy build. Respect the user's or lead's
   priorities. Reprioritize a waiting ID instead of submitting it again.
4. Let the scheduler control concurrency. Keep the original tool call alive
   while waiting. Do independent work in the meantime. Don't start a second
   copy, bypass the queue, change worker settings or restart shared services
   to get a slot. If blocked, report the job ID if known and the reason.
5. During a backlog keep at most two waiting checks across this session and
   its agents. If a request says "Not queued", wait for a completion and
   inspect Queue before submitting missing work. Do not retry in a loop.
   Mark hidden PostgreSQL resets with # queue-postgres: shared above the
   command. Do not repeat a pending database cleanup.
6. Check the actual result before proceeding. Report what ran, the worktree
   or commit, job ID if available, outcome and a short actionable error.
   Queued, timed out, interrupted, skipped and no-tests are not passes.
   Keep credentials and raw logs private.
~~~

## Check the worker

Claude sessions with [worker command approval](README.md#approve-worker-commands-in-claude-code) should issue each operation as a separate PowerShell call. Use the literal absolute path in the managed instructions rather than the interactive shell variable below. Read the `running=` and `waiting=` values in the first line of Queue output. Counting lines includes worker summaries and running jobs.

Run these from PowerShell. Replace the placeholder with the installed folder. Set it again in each new shell if the harness does not preserve variables.

~~~powershell
$w = '<WORKER_DIR>'
& "$w\Worker.ps1" Status
& "$w\Worker.ps1" Queue
& "$w\Worker.ps1" List
~~~

`Queue` shows running and waiting jobs on this worker and all registered SSH hosts. Check `source`, `hold` and the job ID before submitting more work. A partial report means some jobs could be missing. Use `Queue -SshAlias local` for an offline view of this worker. `Status` provides the detailed listener heartbeat and scheduling measurements. A stale heartbeat alone should not stop you from submitting one intended local check. The slot helper and `Worker.ps1 Submit` support [on-demand recovery](README.md#on-demand-listener-recovery). Respect a deliberate stop. If recovery fails, report it and keep any saved request ID. Avoid tight polling and duplicate submissions.

## Pick one route

### A. Local Claude Code with the queue hook

Use a recognized Bash or PowerShell command in its own tool call, from the correct worktree. The first two lines are optional. Use a short, distinct label. Wait for the original tool's exit status and test summary.

~~~sh
# queue-priority: 50 search-unit
# queue-size: small
pnpm exec vitest run src/search.test.ts
~~~

The hook adds the slot wait. These comments alone do nothing in a terminal or a harness without the hook. For an unfamiliar runner or a custom wrapper, request a slot explicitly on the first run.

~~~sh
# queue-class: regular
# queue-priority: 65 focused-check
./tools/project-check tests/example
~~~

Use `light` for a small scan, `regular` for a focused check and `large` for full suites or builds. A class requests admission even when the tool is unknown and cannot lower an automatically detected class. A size hint adjusts the RAM estimate. Never submit the same work twice to verify admission.

For disposable Docker tests prefer foreground `docker run --rm`. Keep temporary fixtures and their test together in one call with `# queue-docker: disposable`. See [ownership and cleanup](README.md#disposable-resources-in-local-claude-commands) before using this with a database or image.

### B. Other local harnesses testing files on disk

Use this only without an automatic queue hook. Run one trusted check in a **fresh child PowerShell process** from the intended project directory. Replace the path and test command. The child owns the slot until it exits. Keep the wait and the check together. Running the wait alone in a persistent terminal can hold a slot indefinitely.

~~~powershell
pwsh.exe -NoProfile -NonInteractive -Command '
    $ErrorActionPreference = "Stop"
    $w = "<WORKER_DIR>"
    $width = & python.exe -I -B -S "$w\local_slots.py" wait-width large $PID
    if ($LASTEXITCODE -ne 0 -or $width -notin "1","2") { throw "Queue did not grant a slot" }
    $env:TURBO_CONCURRENCY = $width
    $env:npm_config_workspace_concurrency = $width
    & pnpm.cmd run check
    exit $LASTEXITCODE
'
~~~

The native slot classes are `light` for small lint jobs, `regular` for focused checks and `large` for full suites or builds. They differ from the size hints in routes A and C. The example uses default priority. For a labelled request replace `wait-width large $PID` with `wait-width large 50 search-check - - normal - $PID`. The dashes omit optional session, measurement and container identifiers. Use a runner's own parallelism flag where appropriate.

This route shares admission with the worker. It runs with your local permissions and has no automatic Docker labelling, cache mounts or managed result receipt. Keep disposable Docker commands in the foreground with `--rm`.

Capture the child's output and `$LASTEXITCODE` immediately. If the harness wraps the example in another one-shot PowerShell `-Command`, append `exit $LASTEXITCODE` in that outer process to preserve the exact code. In a persistent terminal, read the code without exiting. A harness timeout may leave a child alive, so check before retrying.

### C. Managed check of a registered commit

Use a name from `List`. Verify the project and revision first. This route archives the registered checkout's Git HEAD. It excludes edits on disk, staged changes, untracked files and commits present only in a different worktree. Follow the project's existing commit policy. Use route A or B for uncommitted work.

~~~powershell
$name = 'example'
$registered = (Get-Content -Raw -LiteralPath "$w\projects.json" | ConvertFrom-Json).PSObject.Properties[$name].Value.path
if (!$registered) { throw "No registered local checkout" }
$expected = git rev-parse HEAD
if ($LASTEXITCODE -ne 0) { throw "Check the current directory" }
$actual = git -C $registered rev-parse HEAD
if ($LASTEXITCODE -ne 0 -or $actual -ne $expected) { throw "Registered HEAD differs" }
& "$w\Worker.ps1" Submit -Project $name -Suite check -Size normal -Priority 50
~~~

Select a supported suite such as `test`, `lint`, `typecheck`, `build` or `check`. For an operator-registered offline runtime use `-Suite run-NAME`. Supply `-Target tests/example.rb` only when the registration requires a file. Save the returned 16-character job ID and full commit. Confirm that commit matches the intended revision. Submission is asynchronous. Check the local receipt later, using the ID returned by this submission.

~~~powershell
$id = '<JOB_ID>'
if ($id -cnotmatch '^[0-9a-f]{16}$') { throw "Expected a local managed job ID" }
$dir = Join-Path "$w\state" $id
if (Test-Path -LiteralPath "$dir\result.json") {
    Get-Content -Raw -LiteralPath "$dir\result.json" | ConvertFrom-Json |
        Select-Object id, project, suite, commit, status, summary
} else {
    & "$w\Worker.ps1" Status
}
~~~

Confirm the ID, project, suite, commit and `passed` status. For failures, inspect only the relevant lines in `checks.log` inside that job directory while it is available. Report a concise diagnosis. A missing receipt means the result is unconfirmed.

## Ordering and handoff

Use `& "$w\Worker.ps1" Priority -JobId $id -Priority 80` only for an identified waiting request when directed. Higher numbers go first within 0–100. A smaller task may start sooner if it fits. For a hard dependency, wait for the prerequisite to pass. [Queue details](README.md#direct-test-order-across-sessions) cover scheduling across machines.

For a session running on a VPS, use the [remote submission and result commands](README.md#submit-from-a-remote-terminal) from that checkout instead. Local shell calls and local managed submissions do not use the remote notification inbox.

# First-run setup and reusable images

New projects default to `auto`. Register a trusted repository once on the worker and the SSH host. In the VS Code Remote SSH terminal run `local-check test` on a clean commit. The selected worker reads that revision's manifests, pulls a missing base image, installs dependencies in a bounded container and saves a local image after successful preparation. It starts a separate offline container with the full checkout for each check. No Dockerfile or shell command from the VPS selects the build environment.

## What the worker can detect

| Project root | Dependency input | Available checks |
| --- | --- | --- |
| Node.js | `package.json` and an optional `package-lock.json` or `pnpm-lock.yaml`. The worker can generate a missing lock. Simple workspace patterns and pnpm 10 are supported. | Matching root scripts for test, build, check, lint and typecheck |
| Python | Public wheels from simple `requirements.txt`, `requirements-dev.txt`, `requirements-test.txt` and static project, test and dev dependencies in `pyproject.toml`. Standard-library tests can run without a manifest. | test and check run declared pytest or unittest discovery |
| Go | One `go.mod`, with `go.sum` for dependencies. No workspace or replacements. | test, build, lint via vet, check via vet and tests |
| Rust | One `Cargo.toml` package and a committed `Cargo.lock` with crates.io dependencies | test, build and check using locked offline Cargo |

Default images use Node 24, Python 3.12, Go 1.25 and Rust 1. Node major versions 20, 22 and 24 can be selected by a simple `.node-version` or `.nvmrc`. Python minors 3.11 through 3.14 can be selected with `.python-version`. Other version constraints, native dependencies, private registries, extra OS packages and custom package-manager settings may require an operator-defined runtime. Pin Python dependencies for repeatable results. Install scripts are disabled for Node. Automatic preparation does not run pip source builds.

If several ecosystems are present at the root, check `local-check status JOBID` and `local-check logs JOBID`. Use CI and the requested task to choose `local-check run auto-node`, `auto-python`, `auto-go` or `auto-rust` for that language's tests. These are worker capabilities, so a listing alone does not prove the repository uses every language. The worker checks the submitted revision. Other languages, nested services and special commands can use the explicit profiles below.

## Run standalone Node tests

Use `local-check run` from the clean checkout to see the available commands. When `node-test FILE` is listed, submit one of these targets with its real repository-relative path.

```sh
local-check run node-test tools/example/package.json
local-check run node-test tools/example/test/runner.test.mjs
```

The first selects the package's native suite. Its test script must be `node --test` or use a simple glob such as `node --test test/*.test.mjs`. The second runs one `.test` or `.spec` JavaScript file under its nearest package. Tests run serially in an offline container with a 1 GiB limit. The worker checks the target against the commit and invokes Node directly. A job needs at least one passing test to succeed.

Package and single-file runs share the same dependency image. Independent nested packages use their own manifests. The worker looks for `package-lock.json` or `pnpm-lock.yaml` beside the package manifest or at the root of its declared workspace. Native tests with neither dependencies nor a lockfile skip package installation.

Check the target and counts with `local-check status JOBID`. For tests needing install scripts, private packages or custom commands, use the configured project suite, such as `local-check js` where listed, or a prepared runtime. Runtime-only registrations keep their explicit allowlist. An existing custom `node-test` profile takes precedence.

## Node projects without a lockfile

Automatic root checks and `node-test` prefer a committed lockfile. If one is missing, the worker resolves public registry dependencies in a disposable container. It uses npm by default and selects pnpm 10 from `packageManager`, `pnpm-workspace.yaml` or a pnpm project profile. A fresh container installs the result with `npm ci` or `pnpm install --frozen-lockfile`. Lifecycle scripts stay disabled. The worker saves a generated lock only after successful preparation and leaves the checkout unchanged.

The VPS queue shares a generated lock across its registered workers. Each project and package or workspace has separate entries for different manifests, Node major versions and install settings. Branch names and source-only edits do not affect the selection. A single workspace lock can record multiple versions of a library. Incompatible peer requirements can still fail installation.

The first worker to finish a successful frozen install publishes its lock over the existing SSH connection. If another worker prepared different versions concurrently, it switches to the published lock before running tests. Each worker keeps its own image. An active job lease is required for the exchange. Locks stay under `~/.local/state/claude-checks/node-locks/` on new coordinators and survive worker image cleanup.

Worker polls check the shared cache hourly and on the next poll after a new lock is published. A download or checksum match refreshes the last-use time. Unused locks expire after 30 days. If the queue exceeds 128 locks or 256 MiB across all projects, it removes the least recently used entries first. Active job leases protect their selected locks, so the cache can temporarily exceed either limit. Abandoned uploads expire after 24 hours. Cleanup resumes when worker polling resumes.

Cleanup leaves committed lockfiles and worker caches alone. If a branch returns after eviction, a worker can supply its saved lock or resolve dependencies again. Commit a lockfile to preserve exact versions beyond cache retention.

`local-check status JOBID` reports `lock=generated`, `lock=shared` (downloaded from the VPS) or `lock=reused` (local copy). Compare `lockId` to check that jobs used the same lock. Update the queue and all workers together. If the queue cannot confirm the lock, the job stops before testing. A directly submitted local job uses only its worker cache.

Commit a lockfile when separate VPS queues or CI must agree. Custom overrides, private sources and install scripts may require a committed lock or an explicit runtime.

## Cache behavior

`local-check status JOBID` includes the runtime and cache result. A new automatic image shows `cache=created` and a repeat shows `cache=hit`. A failure during setup cannot count as a pass.

- The cache key includes the project, SSH alias, base image ID, preparation recipe and dependency inputs. A source-only edit reuses the image. Changing the lockfile or relevant manifests prepares another image. Concurrent jobs for the same project wait for the first preparation.
- All automatic images include `busybox sh`, including dependency-free Python jobs. Windows and Linux workers use the same digest-pinned official BusyBox image. On first use the worker upgrades older caches without reinstalling dependencies or changing lockfiles. Later runs reuse the updated image. Operator-supplied images remain unchanged.
- The worker retains up to three recent dependency tags per project and host. Each worker maintains its own local cache. Pull an updated base image on that worker to refresh the base. Cache images contain private dependency metadata and packages. Keep them local.
- Existing specialized Node registrations keep their original suite commands and can reuse dependency images for supported inputs. `cache=legacy` identifies a fallback to their existing installer. Full-stack services, Docker fixture tests and browser layout jobs retain separate setup. Explicitly registered `run` commands always use their pinned images.

## Use a custom image

Choose a trusted Linux image with the project toolchain and dependencies installed. Build or pull it once on each worker. Jobs reference the local image ID and use `--pull=never`. They do not run a Dockerfile, package installer or build step to prepare the environment. Each job gets a fresh container. Your configured command can still compile the application.

### One-time registration

Use the matching project identifier from the queue. For a repository without Node, specify `-Profile runtime` during project registration. An existing npm or pnpm registration can also have custom runtime commands.

The following example assumes that the worker already has an image named `my-rust-tests:1` with a prepared Cargo cache. From the repository root on Windows, run

```powershell
python .\Windows-Worker\runtime_jobs.py sample rust my-rust-tests:1 cargo test --offline --locked
python .\Windows-Worker\runtime_jobs.py sample one my-rust-tests:1 /opt/tools/check-one '{file}'
```

On Linux use the installed `~/.local/share/claude-worker/runtime_jobs.py` with the same arguments. The helper checks the local image and records its immutable ID and an argument list in the worker's private project configuration. The profile name starts with a lowercase letter. Use at most 24 letters, digits and hyphens. Register a profile once for a family of tests, independent of branch, commit or file. Use the same profile names and matching tools on workers serving the same repository.

A standalone `{file}` argument accepts one committed repository-relative file. The worker resolves the file against the job archive. The client selects a registered profile and a file. Only the worker operator can set the executable, options and image. Avoid putting secrets in commands or images.

### Submit from a registered Windows checkout

For a project with a local checkout path, select a registered runtime by name. The first command below runs the entire approved command. The second selects a committed regular file for a profile with a `{file}` argument. Submit only the one you need.

```powershell
.\Windows-Worker\Worker.ps1 Submit -Project sample -Suite run-rust
.\Windows-Worker\Worker.ps1 Submit -Project sample -Suite run-one -Target crates/example/tests/basic.rs
```

The worker takes the registered checkout's HEAD. A file ticket stores a hash of its path and the worker checks the exact file in that commit's archive. Fixture profiles still require their registered SSH host. A trusted Linux image with a fixed command is also the route for stacks without automatic dependency preparation, such as Rails, Spring, .NET or Flutter. Each runtime has its own memory history.

### Submit from the VPS

Allow a worker poll for the new registration to appear. Then run

```sh
local-check workers
local-check run
local-check run rust
local-check run one crates/example/tests/basic.rs --wake
```

A successful custom job means the command exited with zero. Choose a driver that fails when tests are missing or unexpectedly skipped. Count validation for the automatic Docker integrations is separate.

### Image contract

- Use a Linux image containing `sh`, `mkdir`, `tar` with GNU extraction flags, `chmod` and `sleep`. The working directory is `/tmp/project`, the home directory is `/tmp/runner` and the account is UID and GID 1000. The worker sets `CI=1`. Keep dependencies outside the checkout and configure the runtime to find them there.
- Commands run with no network or host mounts. Windows can optionally pass `--fixtures` before the project name during registration. That mode needs Node in the prepared image for the limited Docker CLI helper. It requires at least one successful approved fixture launch. It grants no raw Docker socket. See [fixture permissions](Windows-Worker/README.md#named-docker-integration-tests).
- Replacing a tag does not change a pinned profile. Re-register after upgrading the image. If the cached image is removed, restore it before retrying. Unregister by removing the profile from the local project's `runtimes` map while the worker is idle. Remove it on each worker that advertises it.

# Reuse an existing container image

Choose a trusted Linux image with the project toolchain and dependencies installed. Build or pull it once on each worker. Jobs reference the local image ID and use `--pull=never`. They do not run a Dockerfile, package installer or build step to prepare the environment. Each job gets a fresh container. Your configured command can still compile the application.

## One-time registration

Use the matching project identifier from the queue. For a repository without Node, specify `-Profile runtime` during project registration. An existing npm or pnpm registration can also have custom runtime commands.

The following example assumes that the worker already has an image named `my-rust-tests:1` with a prepared Cargo cache. From the repository root on Windows, run

```powershell
python .\Windows-Worker\runtime_jobs.py sample rust my-rust-tests:1 cargo test --offline --locked
python .\Windows-Worker\runtime_jobs.py sample one my-rust-tests:1 /opt/tools/check-one '{file}'
```

On Linux use the installed `~/.local/share/claude-worker/runtime_jobs.py` with the same arguments. The helper checks the local image and records its immutable ID and an argument list in the worker's private project configuration. The profile name starts with a lowercase letter. Use at most 24 letters, digits and hyphens. Register a profile once for a family of tests, independent of branch, commit or file. Use the same profile names and matching tools on workers serving the same repository.

A standalone `{file}` argument accepts one committed repository-relative file. The worker resolves the file against the job archive. The client selects a registered profile and a file. Only the worker operator can set the executable, options and image. Avoid putting secrets in commands or images.

## Submit from the VPS

Allow a worker poll for the new registration to appear. Then run

```sh
local-check workers
local-check run
local-check run rust
local-check run one crates/example/tests/basic.rs --wake
```

A successful custom job means the command exited with zero. Choose a driver that fails when tests are missing or unexpectedly skipped. Count validation for the automatic Docker integrations is separate.

## Image contract

- Use a Linux image containing `sh`, `mkdir`, `tar` with GNU extraction flags, `chmod` and `sleep`. The working directory is `/tmp/project`, the home directory is `/tmp/runner` and the account is UID and GID 1000. The worker sets `CI=1`. Keep dependencies outside the checkout and configure the runtime to find them there.
- Commands run with no network or host mounts. Windows can optionally pass `--fixtures` before the project name during registration. That mode needs Node in the prepared image for the limited Docker CLI helper. It requires at least one successful approved fixture launch. It grants no raw Docker socket. See [fixture permissions](Windows-Worker/README.md#named-docker-integration-tests).
- Replacing a tag does not change a pinned profile. Re-register after upgrading the image. If the cached image is removed, restore it before retrying. Unregister by removing the profile from the local project's `runtimes` map while the worker is idle. Remove it on each worker that advertises it.

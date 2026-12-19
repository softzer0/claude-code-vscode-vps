# Project previews on Windows

A VPS can request a preview for an approved Git revision. Windows reads the source from its registered local checkout, runs containers and returns a short receipt. The URL opens on the Windows PC. Keep Docker Desktop, the PC and the Windows worker running.

## Add an application

1. Follow [the worker setup](../README.md). The VPS Relay step installs `local-stage`. To upgrade an existing dedicated development account, run `.\VPS-Setup\Setup-Vps.ps1 -SshAlias example-dev -Step Relay` from the package root. Start the updated Windows worker after existing jobs finish.
2. Register the repository with a local Windows checkout. If you already registered this application, reuse that name. A checkout on the VPS needs an origin pointing to the corresponding GitHub repository.
3. In PowerShell, from the package root, replace the examples with your own values. Choose a free port. Creating a profile authorizes that host to request the selected revision.

```powershell
.\Register-Project.ps1 -SshAlias example-dev -Name shop -Repository team/shop -LocalPath D:\shop
Set-Location .\Windows-Worker\project-previews
python -B recipes.py --create shop --host example-dev --port 18801 --postgres
python -B recipes.py
```

The generator pins the current Windows HEAD. To select a different local Git commit, pass `--commit` followed by its full 40-character SHA. The default recipe expects a lockfile for npm, uses `npm ci --ignore-scripts`, builds offline if a build script exists and runs `npm start`. The server must listen on 0.0.0.0 using the PORT variable. Adapt the recipe if the project has different requirements. Never put production credentials in a profile.

For a site with committed static files use `python -B recipes.py --create shop --name shop-docs --host example-dev --port 18802 --static public`. Only the named directory is served. For a generated static site set `install` and `build` in the profile, then set `artifacts` and `static` to its output directory.

## Run it from a VPS

Run these in the remote checkout. Replace REQUEST_ID with the value from start.

```bash
local-stage list
local-stage status
local-stage start
local-stage wait REQUEST_ID
local-stage stop
```

Use `--profile shop-docs` to choose among multiple profiles attached to one repository. A wait by ID works outside the checkout. Claude Code can run one background Bash wait for up to 30 minutes. A wait timeout leaves the request active. An older ID cannot overwrite a newer request. Repeating start for an active revision reuses it without extending its expiry.

- `waiting-memory` means startup is deferred while the shared worker has insufficient capacity. Existing jobs continue. Startup runs one at a time. Healthy previews can stay up together.
- `ready-preview` means the Windows health probes passed. Check the printed revision and the checkout warning. Fixtures and test data are for rehearsal. Never enter real credentials or record a simulated result as live acceptance.
- `ready-live` requires a separate local operator configuration. It does not confirm real sign-in, billing, external callbacks or a complete user journey.
- `error` includes a short code. Inspect the profile's build.log or preview.log in `Windows-Worker/state/project-previews/profile-NAME` on Windows. Avoid sending private logs to the VPS. A stale worker timestamp indicates the last known state.
- `stopped` and `expired` release the preview. The controller removes its containers, disposable volumes and private network. It keeps cached build output locally. A live stack is stopped and retains its data. Expiry requires the controller to be running.

## Define a profile

Each file `profiles/NAME.json` is local to the operator. The portable ZIP excludes these files, credentials, state and registrations. Profiles are reloaded between launches. Before editing or removing one, stop its preview and wait for the stopped receipt. Run `python -B recipes.py` to validate the files. One port and profile name per instance allow separate projects, revisions or VPSes to coexist.

For example, this Node server uses a simulated API. Substitute a real commit and registration before saving.

```json
{
  "host": "example-dev",
  "project": "shop",
  "commit": "0123456789abcdef0123456789abcdef01234567",
  "port": 18801,
  "internalPort": 8080,
  "ttlMinutes": 120,
  "install": "npm ci --ignore-scripts --no-fund --no-audit",
  "build": ["npm run build"],
  "start": "exec node dist/server.js",
  "health": ["/health"],
  "postgres": true,
  "redis": true,
  "mocks": {
    "GET /items": {"body": [{"id": 1, "name": "Example"}]},
    "POST /checkout": {"status": 201, "body": {"ok": true}}
  },
  "env": {
    "APP_ORIGIN": "{origin}",
    "SESSION_SECRET": "{random}",
    "STORE_API": "http://fixtures:9090"
  }
}
```

| Setting | Behavior |
| --- | --- |
| project, host, commit, port | Required. Use a Windows project name, enrolled SSH alias, approved SHA and distinct Windows loopback port. |
| modules | Optional list of additional registered sources. Each entry has project, commit and path. For example `{"project":"charts","commit":"<full SHA>","path":"modules/charts"}`. |
| image | Defaults to node:24-bookworm. Choose a trusted Linux image supporting UID 1000, sh, tar, sleep and the project's tools. |
| install, build, artifacts | Only install has dependency network access. Build commands run offline. Artifacts are paths relative to the checkout. The default packages the whole committed tree plus build output and dependencies. Exclude private files. |
| start or static | Supply exactly one. Use start for a foreground HTTP service including any migrations. Use static for an output folder. The image must include needed runtime tools. |
| env | Additional test values. Each exact `{random}` gets a fresh secret. `{origin}` expands to the local URL. The app gets PORT and HOST automatically. |
| postgres, redis | Optional independent services. The application receives DATABASE_URL and REDIS_URL for enabled services. |
| mocks | Optional private JSON service reachable at MOCK_BASE_URL. Routes match HTTP method and path. Query strings are ignored. Unknown routes return 404. Configure the app to call this endpoint explicitly. |
| health, html, readyLog | HTTP paths must return 200. Default is /. Optional HTML check at / and a required startup log string. |
| buildMiB, appMiB, ttlMinutes | Defaults are 1536 MiB for building, 512 MiB for the app and 240 minutes. Additional containers have separate limits. |
| live | Optional advanced policy for separately approved integration credentials and merge requirements. Omit it for previews. The VPS cannot select live mode. |

Windows reads the approval file named by `live.file` from `%LOCALAPPDATA%\Claude-Code-VSCode-VPS\`. If you used live mode before the project rename, move your existing approval file into this folder before the next live run.

## Operating boundaries

Treat the Windows profile and its pinned sources as trusted operator inputs. The remote client only selects an enrolled profile and requests start or stop. It cannot provide Docker flags, shell commands, volume mounts, images, credentials or ports. Use a dedicated checkout with reviewed commits. The build reads Git archives, so uncommitted edits are excluded. Commit pins do not automatically follow branches.

Each preview has a private Docker network. The gateway publishes only the approved loopback port. Database and fixture services have no published ports. Real integrations require project-specific setup. An application must support configurable provider endpoints or its own test mode for simulated integrations to work. The worker does not change DNS, configure public tunnels, create real accounts or deploy production services.

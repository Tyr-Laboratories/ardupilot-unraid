# ArduPilot Firmware Webtools

Self-hosted ArduPilot custom firmware builder and SITL autotest runner on Unraid. Reachable on the LAN (`http://192.168.0.45:8000`) and over Tailscale (`http://ap-build:8000`); nothing is exposed publicly.

## Architecture

All services run inside a single Docker container (`ardupilot-bundled`) managed by supervisord. A Tailscale sidecar on the compose network puts port 8000, and nothing else, on the tailnet as `ap-build`.

```
                         ┌──────────────────────┐
     Tailnet ───────────▶│  Tailscale sidecar   │
     (ap-build:8000)     │  (own netns; serve   │
                         │  forwards 8000 only) │
                         └──────────┬───────────┘
                                    │
     LAN (:8000) ───────────────────┤
                                    │
    ┌───────────────────────────────▼───────────────────────────────┐
    │  ardupilot-bundled (supervisord)                              │
    │                                                               │
    │   ┌─────────────────────────────────────────────────────┐    │
    │   │  Caddy (reverse proxy + static files)  :8000        │    │
    │   └──────┬────────┬────────┬────────────────────────────┘    │
    │          │        │        │                                  │
    │   ┌──────▼──┐ ┌───▼────┐ ┌─▼────────┐                       │
    │   │CustomBld│ │ Admin  │ │ Autotest  │                       │
    │   │  App    │ │Service │ │ Service   │                       │
    │   │ :8080   │ │ :8090  │ │  :8091    │                       │
    │   └────┬────┘ └────────┘ └───────────┘                       │
    │        │                                                      │
    │   ┌────▼────┐    ┌─────────┐                                 │
    │   │CustomBld│    │  Redis  │                                  │
    │   │ Builder │◄──▶│  :6379  │                                  │
    │   │ (worker)│    └─────────┘                                  │
    │   └─────────┘                                                 │
    │                                                               │
    │   Volumes: /data/custombuild-base, /data/autotest-workdir,   │
    │            /data/autotest-results, /data/buildlogs           │
    └───────────────────────────────────────────────────────────────┘
```

Neither path asks for authentication. `cloudflare/worker/` holds the retired public-access Worker, which nothing deploys.

### Services (inside single container)

| Process | Port | Description |
|---------|------|-------------|
| **Caddy** | 8000 | Reverse proxy routing to all services (only exposed port) |
| **CustomBuild App** | 8080 | Web UI and REST API for custom firmware builds |
| **CustomBuild Builder** | — | Worker that compiles firmware from Redis queue |
| **Redis** | 6379 | In-memory job queue between web app and builder |
| **Admin** | 8090 | Remotes management, status dashboard, docs, results viewer |
| **Autotest** | 8091 | SITL test execution with concurrent instance pool |

The **Tailscale sidecar** (`ardupilot-tailscale`) runs as a separate container with its own network namespace on the compose network, in userspace mode. Tailscale serve forwards its port 8000 to `ardupilot:8000` (`docker/bundled/config/tailscale-serve.json`), so tailnet clients reach Caddy at `http://ap-build:8000` and nothing else: Redis, the uvicorns and Caddy's (disabled) admin API listen on the bundled container's loopback, which the sidecar cannot reach. Recreating `ardupilot` does not disturb it.

### URL Routing (Caddyfile)

All routing is internal via localhost within the bundled container:

| Path | Backend | Description |
|------|---------|-------------|
| `/` | 127.0.0.1:8080 | Build dashboard and firmware builder |
| `/add_build` | 127.0.0.1:8080 | Create new firmware build |
| `/admin` | 127.0.0.1:8090 | Remotes/branch management |
| `/autotest` | 127.0.0.1:8090 | Test submission UI |
| `/autotest/api/*` | 127.0.0.1:8091 | Test execution API |
| `/status` | 127.0.0.1:8090 | System status dashboard |
| `/docs` | 127.0.0.1:8090 | Documentation |
| `/results/` | 127.0.0.1:8090 | Test results and build logs |
| `/api/capabilities` | 127.0.0.1:8090 | Machine-readable API discovery |

## Web UI

| Page | Description |
|------|-------------|
| **Builder** (`/`) | View active/completed builds, download firmware artifacts |
| **Add Build** (`/add_build`) | Select vehicle, version, board, and toggle features |
| **Tests** (`/autotest`) | Submit SITL tests, view results, select from dropdowns |
| **Admin** (`/admin`) | Add/remove git remotes, vehicles, and release branches |
| **Results** (`/results/`) | Browse autotest output logs, dataflash files, tlog files |
| **Status** (`/status`) | Live health check for all services with response times |
| **Docs** (`/docs`) | Full documentation and API reference |

All pages include a live system metrics ticker in the navbar showing CPU%, memory%, and running test count with animated icons at high load.

## Source Repositories

| Repository | Description |
|------------|-------------|
| [Tyr-Laboratories/ardupilot-unraid](https://github.com/Tyr-Laboratories/ardupilot-unraid) | This repo — server infrastructure and deployment |
| [Tyr-Laboratories/ardupilot-starnav-extpos](https://github.com/Tyr-Laboratories/ardupilot-starnav-extpos) | Tyr Laboratories ArduPilot fork (server remote `tyr-laboratories`); reconcile the selected server remote, ref and exact commit for its build/test handoff |
| [Tyr-Laboratories/CustomBuild](https://github.com/Tyr-Laboratories/CustomBuild) | Custom firmware builder framework consumed by this repository's `custombuild` submodule |
| [ArduPilot/CustomBuild](https://github.com/ArduPilot/CustomBuild) | Upstream custom firmware builder framework |
| [ArduPilot/ardupilot](https://github.com/ArduPilot/ardupilot) | Upstream ArduPilot firmware |

`custombuild` is included as a git submodule.

The founder owns the accepted fleet pin, reviewed parameter pack and
qualification/flash boundary. Before a build or test submission, reconcile the
build server's repository, remote URL, selected ref and exact commit with the
authorized handoff. The local checkout does not set those server inputs, and the
examples below do not authorize a fleet-pin advance.

## CLI Tool (`ap-build`)

A full-featured command-line interface for builds, tests, git management, and batch operations. Every command sends HTTP requests to the remote server's REST API — it does **not** interact with your local git repo. Every action taken via CLI appears on the web dashboard.

### Installation

```bash
# Download from the server
curl -o ap-build http://ap-build:8000/cli/ap-build && chmod +x ap-build
sudo mv ap-build /usr/local/bin/

# Or use directly from this repo
./ap-build help
```

Requires `curl` and `jq`.

### Configuration

| Variable | Default | Description |
|----------|---------|-------------|
| `AP_BUILD_URL` | `http://ap-build:8000` | Server base URL (Tailscale MagicDNS); on the LAN, `http://192.168.0.45:8000` |

Neither URL requires authentication.

### Build Commands

```bash
# List available options
ap-build list vehicles                              # Vehicle types (Plane, Copter, etc.)
ap-build list versions plane                        # Versions/branches for a vehicle
ap-build list boards plane <version_id>             # Supported hardware boards
ap-build list features plane <version_id> CubeOrange # Features with defaults
ap-build list builds                                # Recent builds
ap-build list builds --state RUNNING                # Filter by state

# Submit a build
ap-build submit plane <version_id> CubeOrange
ap-build submit plane <version_id> CubeOrange --all-features
ap-build submit plane <version_id> CubeOrange --no-features
ap-build submit plane <version_id> CubeOrange --features HAL_ADSB_ENABLED,GPS

# Monitor and download
ap-build status <build_id>
ap-build logs <build_id> --follow
ap-build logs <build_id> --tail 50
ap-build download <build_id>
ap-build download <build_id> --output firmware.tar.gz
```

### Test Commands

All tests are submitted in a single batch request and run **in parallel** on the server.
The build is shared — only one compile per commit/vehicle combination, regardless of how many
tests use it.

#### Test Name Format

Tests use ArduPilot's autotest.py naming convention: `test.<Vehicle>.<TestName>`

| Format | Example | Description |
|--------|---------|-------------|
| `test.<Vehicle>.<TestName>` | `test.Plane.ThrottleFailsafe` | Run a specific subtest |
| `test.<Vehicle>` | `test.QuadPlane` | Run ALL tests for a vehicle |
| `ALL` | `ALL` | Run all tests for the specified vehicle |

#### Vehicle Parameter

The first positional argument is the vehicle type, which determines which SITL binary gets compiled:

| Vehicle | Binary Built | Test prefix |
|---------|-------------|-------------|
| `Plane` | `arduplane` | `test.Plane.*` |
| `Copter` | `arducopter` | `test.Copter.*` |
| `QuadPlane` | `arduplane` | `test.QuadPlane.*` |
| `Rover` | `ardurover` | `test.Rover.*` |
| `Sub` | `ardusub` | `test.Sub.*` |

Do **not** mix vehicles in a single batch — a batch with vehicle `Plane` only builds `arduplane`, and any `test.Copter.*` tests will fail with "Binary does not exist".

#### Remote and Ref

The `--remote` and `--ref` flags reference the **server's** git remotes, not your local repo:

- `--remote origin` = upstream ArduPilot (`https://github.com/ArduPilot/ardupilot.git`; read-only, for stock control runs)
- `--remote tyr-laboratories` = the Tyr Laboratories fork (`git@github.com:Tyr-Laboratories/ardupilot-starnav-extpos.git`; private, deploy key)

If a branch only exists on a fork, you **must** specify `--remote <fork-name>`. Using `--remote origin` (the default) for a fork branch will fail with "couldn't find remote ref".

```bash
# Submit a single test
ap-build test submit Plane test.QuadPlane.GPSDeniedQLoiterExtPos \
    --remote tyr-laboratories --ref feature/extpos-kalman-fusion

# Submit multiple tests (all run in parallel, auto-generates batch ID)
ap-build test submit Plane \
    test.QuadPlane.GPSDeniedQLoiterExtPos \
    test.QuadPlane.GPSDeniedVTOLTransitionExtPos \
    test.Plane.ExtPosGPSToExtPosTransition \
    --remote tyr-laboratories --ref feature/extpos-kalman-fusion

# Pin an exact commit SHA (requires --ref for fetching, uses --commit for checkout)
ap-build test submit Plane \
    test.QuadPlane.GPSDeniedQLoiterExtPos \
    test.QuadPlane.GPSDeniedVTOLTransitionExtPos \
    --remote tyr-laboratories --ref feature/extpos-kalman-fusion \
    --commit 423c00fc139f70eb3c7e52808f4dd3e56a1d016a

# Dynamic test list from grep (space-separated variables are auto-split)
PLANE_TESTS=$(grep -rh "def ExtPos" Tools/autotest/arduplane.py | \
    sed 's/.*def //' | sed 's/(self.*//' | sed 's/^/test.Plane./' | tr '\n' ' ')
QP_TESTS=$(grep -rh "def QPExtPos" Tools/autotest/quadplane.py | \
    sed 's/.*def //' | sed 's/(self.*//' | sed 's/^/test.QuadPlane./' | tr '\n' ' ')
ap-build test submit Plane $PLANE_TESTS $QP_TESTS \
    --remote tyr-laboratories --ref my-branch --commit $(git rev-parse HEAD)

# Extra waf flags
ap-build test submit Plane test.Plane.MainFlight \
    --waf-configure "--debug" --waf-build "-j8"

# Monitor tests
ap-build test list
ap-build test status <test_id>
ap-build test logs <test_id> --follow
ap-build test logs <test_id> --tail 20
ap-build test cancel <test_id>
```

### Batch Commands

When submitting multiple tests, a batch ID is auto-generated. The Web UI groups batch tests under a collapsible header showing pass/fail counts — click to expand individual test rows.

```bash
# Submit a batch (2+ tests auto-generates a batch ID)
ap-build test submit Plane \
    test.QuadPlane.GPSDeniedQLoiterExtPos \
    test.QuadPlane.GPSDeniedVTOLTransitionExtPos \
    test.QuadPlane.GPSDeniedExtPosDropout \
    --remote tyr-laboratories --ref feature/extpos-kalman-fusion \
    --commit 423c00fc139f
# Output:
#   Batch: batch-20260316-041500-a3f2
#   Track progress:
#     ap-build batch status batch-20260316-041500-a3f2
#     ap-build batch logs batch-20260316-041500-a3f2

# Monitor the batch
ap-build batch list                     # List all batches with pass/fail counts
ap-build batch status <batch_id>        # Detailed status of every test in batch
ap-build batch summary <batch_id>       # Compact pass/fail summary
ap-build batch logs <batch_id>          # All logs for every test in batch
ap-build batch wait <batch_id>          # Block until batch completes (default 600s timeout)
ap-build batch wait <batch_id> --timeout 1200  # Custom timeout
```

### Git Management

These commands manage the git repo **inside the server's Docker container**, not your local repo.

```bash
ap-build git remotes                            # List configured remotes
ap-build git branches --remote tyr-laboratories         # List remote branches
ap-build git tags --remote tyr-laboratories             # List tags
ap-build git add-remote myremote https://github.com/user/ardupilot.git   # until the next restart
ap-build git update --remote tyr-laboratories --ref feature/extpos-kalman-fusion
```

The server's repositories have exactly two remotes after every container
start: `origin` (upstream ArduPilot, read-only) and `tyr-laboratories` (the
fork, over SSH with the server's read-only deploy key). The entrypoint removes
any other, so a remote added with `add-remote` (or in the admin UI) lasts only
until the container restarts. Fetch before pinning a commit:

```bash
ap-build git update --remote tyr-laboratories --ref feature/extpos-kalman-fusion-4.7
```

### Example Workflow

```bash
# 1. Find the version for your branch
ap-build list versions plane | grep tyr-laboratories

# 2. Submit a custom firmware build
ap-build submit plane <version_id> CubeOrangePlus --all-features

# 3. Follow the build
ap-build logs <build_id> --follow

# 4. Download firmware
ap-build download <build_id> --output my-firmware.tar.gz

# 5. Run all ExtPos tests against a pinned commit
ap-build test submit Plane \
    test.QuadPlane.GPSDeniedQLoiterExtPos \
    test.QuadPlane.GPSDeniedVTOLTransitionExtPos \
    test.QuadPlane.GPSDeniedExtPosDropout \
    test.Plane.ExtPosGPSToExtPosTransition \
    --remote tyr-laboratories --ref feature/extpos-kalman-fusion \
    --commit 423c00fc139f

# 6. Check batch results
ap-build batch summary batch-20260316-...
```

## REST API

### Build API (`/api/v1`)

| Method | Endpoint | Description |
|--------|----------|-------------|
| `GET` | `/api/v1/vehicles` | List vehicle types |
| `GET` | `/api/v1/vehicles/{id}/versions` | List versions for vehicle |
| `GET` | `/api/v1/vehicles/{id}/versions/{vid}/boards` | List boards |
| `GET` | `/api/v1/vehicles/{id}/versions/{vid}/boards/{bid}/features` | List features |
| `POST` | `/api/v1/builds` | Submit build |
| `GET` | `/api/v1/builds` | List builds (filter: `?state=`, `?vehicle_id=`) |
| `GET` | `/api/v1/builds/{id}` | Build status |
| `GET` | `/api/v1/builds/{id}/logs` | Build logs (`?tail=N`) |
| `GET` | `/api/v1/builds/{id}/artifact` | Download firmware (.tar.gz) |

### Autotest API (`/autotest/api`)

| Method | Endpoint | Description |
|--------|----------|-------------|
| `GET` | `/autotest/api/status` | Service status (busy/idle, running count) |
| `GET` | `/autotest/api/metrics` | System metrics (CPU, memory, load, test counts) |
| `GET` | `/autotest/api/vehicles` | List testable vehicles |
| `GET` | `/autotest/api/subtests?vehicle=Plane` | List available subtests |
| `GET` | `/autotest/api/test-suites` | List top-level test suites |
| `POST` | `/autotest/api/tests` | Submit single test |
| `POST` | `/autotest/api/tests/batch` | Submit multiple tests in parallel |
| `GET` | `/autotest/api/tests` | List tests (`?batch_id=`, `?limit=`) |
| `GET` | `/autotest/api/tests/{id}` | Test details |
| `GET` | `/autotest/api/tests/{id}/logs` | Test logs (`?tail=N`) |
| `POST` | `/autotest/api/tests/{id}/cancel` | Cancel test |
| `GET` | `/autotest/api/batches` | List batches |
| `GET` | `/autotest/api/batches/{id}` | Batch details |
| `GET` | `/autotest/api/batches/{id}/logs` | All batch logs |

### Admin API (`/admin/api`)

| Method | Endpoint | Description |
|--------|----------|-------------|
| `GET` | `/admin/api/remotes` | List remotes |
| `POST` | `/admin/api/remotes` | Add remote |
| `PUT` | `/admin/api/remotes/{name}` | Update remote |
| `DELETE` | `/admin/api/remotes/{name}` | Delete remote |
| `POST` | `/admin/api/remotes/{name}/vehicles` | Add vehicle |
| `DELETE` | `/admin/api/remotes/{name}/vehicles/{vname}` | Delete vehicle |
| `POST` | `/admin/api/remotes/{name}/vehicles/{vname}/releases` | Add release |
| `DELETE` | `/admin/api/remotes/{name}/vehicles/{vname}/releases/{idx}` | Delete release |
| `POST` | `/admin/api/refresh` | Reload CustomBuild remotes |

### Git API (`/autotest/api/git`)

| Method | Endpoint | Description |
|--------|----------|-------------|
| `GET` | `/autotest/api/git/remotes` | List git remotes |
| `GET` | `/autotest/api/git/branches?remote=X` | List branches |
| `GET` | `/autotest/api/git/tags?remote=X` | List tags |
| `POST` | `/autotest/api/git/add-remote` | Add remote |
| `POST` | `/autotest/api/git/update` | Fetch and checkout |

Interactive API docs: `/autotest/api/docs` on the server, e.g. `http://ap-build:8000/autotest/api/docs` (Swagger UI)

### API Discovery

`GET /api/capabilities` returns a machine-readable JSON spec for AI agent integration.

## Autotest System

### Concurrency

- **`MAX_SITL_INSTANCES` slots (250 by default)** in an instance pool with unique port offsets; slots whose ports would collide with the container's own services are never used (`BANNED_SITL_SLOTS` in `docker/autotest/app.py`)
- Each instance gets ports at `base + instance_num * 10` to avoid collisions
- The autotest framework is patched at runtime to match the port offsets
- Tests run in lockstep (`SIM_LOCKSTEP=1`, `SIM_DETERMINISTIC=1`, `--speedup 100`), so results do not depend on CPU contention from parallel instances
- Each test runs in its own session and process group, and its processes are killed when it ends, so nothing a test kills or leaves behind reaches the service

### Caching

Three-layer shared cache eliminates redundant work across all services:

| Layer | Key | What it caches | Shared by |
|-------|-----|---------------|-----------|
| **Golden repo** | Single clone | Full ArduPilot git repo | custombuild + autotest |
| **Source template** | Commit SHA | Git worktree + submodules | All builds for same commit |
| **Build template** | Commit + vehicle + waf args | Compiled binary | All tests/builds for same config |

For a batch of 87 tests against the same branch: 1 fetch, 1 build, then 87 instant copies.
Both custombuild and autotest share the golden repo at `/data/shared-ardupilot`, avoiding duplicate GitHub clones.

### Test Lifecycle

```
PENDING → UPDATING → BUILDING → QUEUED → TESTING → SUCCESS/FAILURE/ERROR
                                                  → CANCELLED (if cancelled)
```

### Artifact Collection

After each test, logs are collected to `/results/{test_id}/`:
- `test.log` — full autotest output
- `meta.json` — test metadata and state
- `index.html` — autotest summary page
- `autotest-badge.svg` — pass/fail badge
- `dataflash/` — BIN flight logs
- `*.tlog` — MAVLink telemetry logs

## Access Control

The server has no public ingress. It is reachable two ways, neither of which
asks for authentication:

- **LAN**: `http://192.168.0.45:8000` (the published port 8000)
- **Tailscale**: `http://ap-build:8000`, through the `ardupilot-tailscale` sidecar once it is authenticated

## Deployment

### Bundled Container (Recommended)

The bundled deployment runs all services in a single container managed by
supervisord (`docker/bundled/`). Compose project `ap-build`, image
`ap-build-bundled:latest`, container `ardupilot-bundled`; the Tailscale sidecar
is `ardupilot-tailscale`. Always name the service in `docker-compose` commands:
a bare `up -d` would also start the sidecar.

The image is pinned: the base `ardupilot/ardupilot-dev-chibios:v0.1.5` by
digest, and every pip package under `/usr/local` in
`docker/bundled/requirements.txt`. It gives the autotest service what the local
replica (`docker/local/`) gives it: the same pip versions, root's
`/etc/ardupilot/gitconfig` (RT-150's URL rewrites, checked at every start), the
clean environment for the repository's code, overlay mounts and a fixed
`/etc/machine-id`. At build time it writes `/etc/ardupilot/image-manifest.txt`
(dpkg and pip versions, toolchain sha256s).

#### Prerequisites

- Docker host with `docker-compose`
- 24+ CPU cores recommended (SITL tests are CPU-intensive)
- 16GB+ RAM minimum
- The read-only deploy key for `Tyr-Laboratories/ardupilot-starnav-extpos`

#### Directory Structure on Server

```
/mnt/user/appdata/ardupilot/
├── servers-repo/                     # This repo (git clone)
│   ├── docker/bundled/               # Bundled deployment
│   │   ├── Dockerfile
│   │   ├── docker-compose.yml
│   │   ├── requirements.txt          # pip pins
│   │   ├── .env                      # CBS_REMOTES_RELOAD_TOKEN etc. (never committed)
│   │   └── config/
│   │       ├── supervisord.conf
│   │       ├── Caddyfile
│   │       ├── remotes.json          # CustomBuild's first remotes.json
│   │       └── entrypoint.sh
│   ├── docker/admin/                 # Admin service source
│   ├── docker/autotest/              # Autotest service source
│   ├── docker/templates/             # Custom HTML templates
│   └── custombuild/                  # CustomBuild submodule
├── secrets/ssh/                      # Deploy key: id_ed25519, id_ed25519.pub, known_hosts
│                                     # (owner 999:999, dir 0700, key 0600)
└── buildlogs/                        # Shared build/test logs (bind mount)
```

Everything else lives in Docker volumes (`ap-build_shared-ardupilot`,
`ap-build_autotest-workdir`, `ap-build_custombuild-base`, ...).

#### Initial Setup

```bash
# 1. Clone this repo with submodules
ssh root@192.168.0.45
cd /mnt/user/appdata/ardupilot
git clone --recurse-submodules https://github.com/Tyr-Laboratories/ardupilot-unraid.git servers-repo

# 2. Deploy key and log directory
mkdir -p /mnt/user/appdata/ardupilot/secrets/ssh /mnt/user/appdata/ardupilot/buildlogs
# copy id_ed25519 and id_ed25519.pub (the read-only deploy key) into secrets/ssh.
# known_hosts: GitHub's SSH host keys, from its API over HTTPS; check the
# fingerprints against https://docs.github.com/en/authentication/keeping-your-account-and-data-secure/githubs-ssh-key-fingerprints
curl -fsS https://api.github.com/meta | python3 -c 'import json,sys; [print("github.com", k) for k in json.load(sys.stdin)["ssh_keys"]]' \
    > /mnt/user/appdata/ardupilot/secrets/ssh/known_hosts
ssh-keygen -lf /mnt/user/appdata/ardupilot/secrets/ssh/known_hosts
chown -R 999:999 /mnt/user/appdata/ardupilot/secrets/ssh
chmod 0700 /mnt/user/appdata/ardupilot/secrets/ssh
chmod 0600 /mnt/user/appdata/ardupilot/secrets/ssh/id_ed25519

# 3. Configure environment
cd servers-repo/docker/bundled
cp .env.example .env
# set CBS_REMOTES_RELOAD_TOKEN to a random value: openssl rand -hex 32

# 4. Build and start the server (named service only)
docker-compose up -d --build ardupilot
docker logs -f ardupilot-bundled      # first start seeds the repositories (several minutes)

# 5. Verify
curl http://localhost:8000/autotest/api/status   # repo_exists: true

# 6. Tailscale: log the node in once (below), then start the sidecar by name
docker-compose up -d --no-deps tailscale
```

#### Tailscale login

The sidecar must find a logged-in node in its `ap-build_tailscale-state`
volume (or a `TS_AUTHKEY` in `.env`): its containerboot allows an interactive
login only 60 seconds, then exits, and every restart asks for a new login, so a
login URL from its logs can expire before anyone uses it. Log in once with a
one-off container on the same volume instead, while the sidecar is stopped:

```bash
TS_IMAGE=tailscale/tailscale:v1.104.7@sha256:72c1e19e0aedca96b8533bbb0b4368564410ff20b17e53b804eb6c1f04a31be4
docker run -d --name ap-build-ts-login -v ap-build_tailscale-state:/var/lib/tailscale \
    --entrypoint tailscaled "$TS_IMAGE" --tun=userspace-networking --statedir=/var/lib/tailscale
docker exec -it ap-build-ts-login tailscale up --hostname=ap-build --timeout=0   # open the URL it prints
docker rm -f ap-build-ts-login
docker-compose up -d --no-deps tailscale
```

The node's identity then lives in the volume and survives recreating the
sidecar; never remove that volume. Alternatively set `TS_AUTHKEY` in `.env`
(a key from the Tailscale admin console, never committed) before the first
start: with `TS_AUTH_ONCE=true` it is used only while the volume holds no login.

On first start the entrypoint seeds, from GitHub, the golden repo
(`/data/shared-ardupilot`, shared by the autotest service and CustomBuild's
builder), CustomBuild's repository and its `remotes.json`. It first checks that
the fork can be listed with the deploy key, and refuses to start (saying why)
if not; a start cut short resumes where it stopped instead of downloading
again. The golden repo is checked out at the fork's default branch with its
submodules. On every start it leaves both repositories with exactly two
remotes, and `remotes.json` with exactly those two entries: `origin` (upstream
ArduPilot) and `tyr-laboratories` (the fork, over SSH with the deploy key).
Pushes to GitHub go to a dead path; the server only fetches.

The deploy key is readable by the `apgit` user alone: the entrypoint copies it
from the read-only `/data/ssh` mount to a tmpfs (`/run/ap-git-key`, mode 0700)
and masks `/data/ssh` with an empty tmpfs. git fetches with it only through
`/usr/local/sbin/ap-git-ssh`, which `core.sshCommand` runs through sudo as
`apgit` and which refuses anything but a fetch from a Tyr-Laboratories
repository. So the services, and the tests and builds they run as the service
user, can fetch with the key but never read it. It connects to GitHub's SSH
endpoint on port 443 (`ssh.github.com`, checked against github.com's host
keys): from the server, port 22 to github.com is dropped intermittently.
RT-150: the two submodules the fork's `.gitmodules` still points at the
jack7169 account (mavlink, DroneCAN/DSDL) resolve to `Tyr-Laboratories/mavlink`
and `Tyr-Laboratories/DSDL`, and every other jack7169 URL goes to a dead path.

#### Environment Variables (`.env`)

| Variable | Required | Default | Description |
|----------|----------|---------|-------------|
| `CBS_REMOTES_RELOAD_TOKEN` | Yes | — | Random bearer token the admin UI uses to make CustomBuild reload `remotes.json` |
| `CBS_LOG_LEVEL` | No | `INFO` | Log level |
| `CBS_BUILD_TIMEOUT_SEC` | No | `900` | Build timeout in seconds |
| `BUILDLOGS_DIR` | No | `/mnt/user/appdata/ardupilot/buildlogs` | Build logs host path |
| `SECRETS_DIR` | No | `/mnt/user/appdata/ardupilot/secrets` | Holds `ssh/`, the deploy key, mounted read-only at `/data/ssh` |
| `MAX_SITL_INSTANCES` | No | `250` | SITL slots, before the banned ones are taken out |

#### Updating

```bash
ssh root@192.168.0.45
cd /mnt/user/appdata/ardupilot/servers-repo

# Pull latest code
git pull
git submodule update --init

# Rebuild and restart the server (named service only)
cd docker/bundled
docker-compose up -d --build ardupilot
```

Image identity (the image ID and the manifest's sha256):

```bash
docker inspect -f '{{.Image}}' ardupilot-bundled
docker exec ardupilot-bundled sha256sum /etc/ardupilot/image-manifest.txt
```

#### Recovery After Backup Restore

When Docker volumes are lost (server restore, volume wipe, etc.), the container starts fresh:

1. **Docker image** must be rebuilt (`docker-compose up -d --build ardupilot`)
2. **Repositories and remotes** are re-seeded by the entrypoint on first start (several minutes) — wait for `repo_exists: true` in `/autotest/api/status`. `origin` and `tyr-laboratories` come back by themselves
3. **Deploy key** must be in `SECRETS_DIR/ssh` (on the array, not in a volume); without it the entrypoint refuses to seed
4. **Build caches** are empty — first build per vehicle takes ~30s
5. **Buildlogs** on bind mount (`/mnt/user/appdata/ardupilot/buildlogs`) survive if the array was backed up
6. **Tailscale** state is in the `ap-build_tailscale-state` volume; if it is lost, authenticate the sidecar again

Post-restore smoke test:
```bash
# 1. Verify API is up
curl http://192.168.0.45:8000/autotest/api/status
# Wait until repo_exists: true

# 2. Fetch the fork, then run a smoke test pinned to an authorized commit
ap-build git update --remote tyr-laboratories --ref <authorized-ref>
ap-build test submit Plane test.Plane.ThrottleFailsafe \
    --remote tyr-laboratories --ref <authorized-ref> --commit <authorized-full-sha>
```

#### Monitoring

```bash
# All process logs (via supervisord)
docker logs -f ardupilot-bundled

# Individual service logs
docker exec ardupilot-bundled cat /var/log/supervisor/admin.log
docker exec ardupilot-bundled cat /var/log/supervisor/autotest.log
docker exec ardupilot-bundled cat /var/log/supervisor/custombuild-app.log
docker exec ardupilot-bundled cat /var/log/supervisor/custombuild-builder.log

# System metrics
curl http://localhost:8000/autotest/api/metrics

# Service health
curl http://localhost:8000/status/api
```

#### Disk Management

The autotest service auto-cleans worktrees after tests and evicts old templates via LRU caching, but if space gets low:

```bash
# Check disk usage
docker exec ardupilot-bundled df -h /data

# Manual cleanup of worktrees
docker exec ardupilot-bundled rm -rf /data/autotest-workdir/worktrees/*

# Remove a superseded ap-build image, by its ID only: the host runs other
# projects, so never prune host-wide
docker images ap-build-bundled
docker rmi <image-id>
```

### Legacy Multi-Container Deployment

The original 7-container docker-compose stack is still at `docker/docker-compose.yml`, for reference only: it predates the hardened autotest service (whose root-owned git config its autotest image lacks) and the image pins, and it no longer defines a tunnel. See git history for setup instructions.

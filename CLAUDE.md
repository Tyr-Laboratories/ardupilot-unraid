# CLAUDE.md

## Project Overview

Self-hosted ArduPilot custom firmware builder and SITL autotest runner. All services run inside a Docker container (`ardupilot-bundled`) on an Unraid server, reachable on the LAN and over Tailscale only; nothing is exposed publicly.

## Critical: `ap-build` is a REST API Client

**`ap-build` is a CLI that sends HTTP requests to the remote server.** It is NOT a local tool. Every command hits `$AP_BUILD_URL` (default: `http://ap-build:8000`, the Tailscale MagicDNS name; on the LAN, `http://192.168.0.45:8000`). The server has its own ArduPilot git repo inside the Docker container with its own remotes — completely separate from any local git state.

- `ap-build git remotes` queries the **server's** git repo, not local
- `ap-build git add-remote` adds a remote to the **server's** git repo, until the container restarts (see below)
- `ap-build test submit` sends a POST to the **server's** autotest API
- The local repo checkout, branches, and remotes are irrelevant to the server

## Test Submission

### Test Name Format

Tests passed to `autotest.py` must use the format expected by ArduPilot's autotest framework:

| Format | When to Use | Example |
|--------|-------------|---------|
| `test.<Vehicle>.<TestName>` | Running a specific subtest | `test.Plane.ThrottleFailsafe` |
| `test.<Vehicle>` | Running ALL tests for a vehicle | `test.QuadPlane` |
| `<TestName>` (bare name) | Also works — matched via fnmatch against step list | `ThrottleFailsafe` |

The `test.<Vehicle>.<TestName>` format is most reliable. When using `ap-build test submit`, provide names as positional args:

```bash
ap-build test submit QuadPlane \
    test.QuadPlane.GPSDeniedQLoiterExtPos \
    test.QuadPlane.GPSDeniedVTOLTransitionExtPos \
    --remote tyr-laboratories --ref feature/my-branch
```

### Vehicle Parameter

The `vehicle` argument (first positional arg to `ap-build test submit`, or `vehicle` field in the batch API JSON) controls which SITL binary gets compiled via `waf <vehicle>`. It must match the binary needed by the test:

| Vehicle | Builds | Tests that need it |
|---------|--------|--------------------|
| `Plane` | `arduplane` | `test.Plane.*` |
| `Copter` | `arducopter` | `test.Copter.*` |
| `QuadPlane` | `arduplane` | `test.QuadPlane.*` |
| `Rover` | `ardurover` | `test.Rover.*` |
| `Sub` | `ardusub` | `test.Sub.*` |

Do NOT mix vehicles in a single batch — a batch with `vehicle: "Plane"` will only build `arduplane`, and any `test.Copter.*` tests in that batch will fail with "Binary does not exist".

### Remote and Ref

The `--remote` and `--ref` flags tell the server which git remote and branch/tag to fetch and build from **in the server's git repo**:

- `--remote origin` = upstream ArduPilot (`https://github.com/ArduPilot/ardupilot.git`; read-only, for stock control runs)
- `--remote tyr-laboratories` = the Tyr Laboratories fork (`git@github.com:Tyr-Laboratories/ardupilot-starnav-extpos.git`; private, fetched with the server's deploy key)
- `--ref master` = the master branch on the specified remote
- `--ref feature/vtol-yaw-alignment` = a feature branch (must exist on the specified remote)

If a branch only exists on `tyr-laboratories`, you MUST use `--remote tyr-laboratories`. Using `--remote origin` will fail with "couldn't find remote ref".

For the Tyr Laboratories firmware, use the `tyr-laboratories` remote
([`Tyr-Laboratories/ardupilot-starnav-extpos`](https://github.com/Tyr-Laboratories/ardupilot-starnav-extpos)).
Before submission, read the server's remote URL, selected ref and exact commit
and reconcile them with the authorized handoff. Use `--commit` to pin that commit.
The founder retains the fleet pin, parameter-pack and qualification/flash
boundary.

## Git Remote Management (Server)

The server's repositories have exactly two remotes after every container start:
the entrypoint (`docker/bundled/config/entrypoint.sh`) sets their URLs and
removes any other remote, from the golden repo, CustomBuild's repository and
`remotes.json` alike. A remote added through the API or the admin UI therefore
lasts only until the next restart.

- `origin`: upstream ArduPilot, read-only (pushes go to a dead path)
- `tyr-laboratories`: `git@github.com:Tyr-Laboratories/ardupilot-starnav-extpos.git`, over SSH with the server's read-only deploy key

The deploy key is readable only by the image's `apgit` user (the entrypoint
copies it to a tmpfs and masks `/data/ssh`); git fetches with it through
`ap-git-ssh`, so tests and builds can fetch but never read the key. Fetch before
pinning a commit; the API field is `remote_name` (a `remote` field is ignored):

```bash
# Check current server remotes
ap-build git remotes

# Fetch the fork's branch
curl -s -X POST http://ap-build:8000/autotest/api/git/update \
  -H 'Content-Type: application/json' \
  -d '{"remote_name":"tyr-laboratories","ref":"feature/extpos-kalman-fusion-4.7"}'

# Verify branches are available
ap-build git branches --remote tyr-laboratories
```

RT-150: nothing is fetched from the jack7169 account. The two submodules the
fork's `.gitmodules` still points there (mavlink, DroneCAN/DSDL) resolve to
`Tyr-Laboratories/mavlink` and `Tyr-Laboratories/DSDL` (root-owned
`/etc/ardupilot/gitconfig` in the image); every other jack7169 URL goes to a
dead path.

### After Server Restore / Rebuild

When Docker volumes are wiped (server restore, rebuild, etc.), the server starts fresh:
- On first start the entrypoint seeds the repositories from GitHub (a few minutes) before any service starts
- `origin` and `tyr-laboratories` come back by themselves; the deploy key must be in `/mnt/user/appdata/ardupilot/secrets/ssh` or the entrypoint refuses to seed
- Build caches are empty — first build per vehicle will be slow (~30s compile)
- Test results from before the wipe are gone (except buildlogs on bind mount)

Standard post-restore checklist:
1. Wait for container startup: `curl http://ap-build:8000/autotest/api/status` until `repo_exists: true`
2. Read server remotes with `ap-build git remotes`: `origin` and `tyr-laboratories` only.
3. Fetch and confirm that remote's URL, selected ref and exact commit against the authorized handoff before submitting.
4. Submit the smoke test with explicit source selection: `ap-build test submit Plane test.Plane.ThrottleFailsafe --remote <verified-server-remote> --ref <authorized-ref> --commit <authorized-full-sha>`.

## Server Access

| Method | URL |
|--------|-----|
| Tailscale | `http://ap-build:8000` (MagicDNS, through the `ardupilot-tailscale` sidecar once it is authenticated; Tailscale serve forwards port 8000 only) |
| LAN | `http://192.168.0.45:8000` |

There is no public URL. SSH: `ssh root@192.168.0.45` (LAN).

## Server Paths (on Unraid host)

| Path | Purpose |
|------|---------|
| `/mnt/user/appdata/ardupilot/servers-repo/` | This repo |
| `/mnt/user/appdata/ardupilot/servers-repo/docker/bundled/` | Compose file + Dockerfile |
| `/mnt/user/appdata/ardupilot/servers-repo/docker/bundled/.env` | `CBS_REMOTES_RELOAD_TOKEN` etc. (never committed) |
| `/mnt/user/appdata/ardupilot/secrets/ssh/` | Deploy key for `tyr-laboratories`, mounted read-only at `/data/ssh` |
| `/mnt/user/appdata/ardupilot/buildlogs/` | Build/test logs (bind mount) |

## Batch API (Direct curl)

When using the API directly (without `ap-build`), the batch endpoint is:

```bash
# Submit tests
curl -X POST http://ap-build:8000/autotest/api/tests/batch \
  -H "Content-Type: application/json" \
  -d '{
    "vehicle": "QuadPlane",
    "tests": ["test.QuadPlane.ThrottleFailsafe", "test.QuadPlane.AHRSTrim"],
    "remote": "tyr-laboratories",
    "ref": "feature/my-branch"
  }'

# Check status
curl http://ap-build:8000/autotest/api/tests/<test_id>

# Check batch
curl http://ap-build:8000/autotest/api/batches/<batch_id>
```

## Build and Deploy

Compose project `ap-build`; always name the service (a bare `up -d` would also
start the Tailscale sidecar). Never run host-wide cleanup on the server (`docker
image/system/volume/builder prune`, wildcard removals): it hosts other projects;
remove only this project's objects, by exact name or ID.

```bash
ssh root@192.168.0.45
cd /mnt/user/appdata/ardupilot/servers-repo
git pull
git submodule update --init
cd docker/bundled && docker-compose up -d --build ardupilot
```

Image identity: `docker inspect -f '{{.Image}}' ardupilot-bundled` and
`docker exec ardupilot-bundled sha256sum /etc/ardupilot/image-manifest.txt`.

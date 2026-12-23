# Local replica (single developer machine)

Runs the bundled server's SITL **autotest service** in Docker, from a pinned
linux/arm64-only image (Apple Silicon). Same API as the server, at
`http://127.0.0.1:8000` (bound to the local machine only), so the `ap-build`
CLI works with `export AP_BUILD_URL=http://127.0.0.1:8000`.

```bash
EXTPOS_REPO=/path/to/ardupilot-starnav-extpos \
  docker compose -f docker/local/docker-compose.yml up -d --build
docker logs -f ap-build-local        # first start seeds the repo (offline)
```

## How it differs from `docker/bundled`

| | bundled (server) | local replica |
|---|---|---|
| Base image | `ardupilot/ardupilot-dev-chibios:v0.1.5` by digest (x86-64 only), every pip package pinned | `ubuntu:22.04` by digest, linux/arm64 only, every apt and pip package pinned (same gcc 11.4 / Python 3.10 / glibc 2.35) |
| Services | Caddy, CustomBuild + Redis, admin UI, autotest, Tailscale sidecar | autotest only, on port 8000 |
| Fork access | `tyr-laboratories` over SSH with the server's deploy key | `tyr-laboratories` = the local checkout, mounted read-only at `/host/extpos` |
| Repo seed | entrypoint: upstream from GitHub, plus the fork over SSH, checked out at its default branch | offline clone of the local checkout; `origin` still = upstream ArduPilot |
| Submodules | GitHub; the two jack7169 ones from the Tyr Laboratories forks | the local checkout's module stores first, GitHub for the rest |
| SITL slots | `MAX_SITL_INSTANCES=250` | `MAX_SITL_INSTANCES=19` (override in the environment): 16 usable, as `BANNED_SITL_SLOTS` in `docker/autotest/app.py` bans slots 0, 8 and 9 |
| Board ID | fixed `/etc/machine-id` (the same) | fixed `/etc/machine-id` |

RT-150: the image maps the two submodule URLs that old fork commits still point
at the jack7169 account (mavlink, DroneCAN/DSDL) to the local module stores, and
sends every other jack7169 URL to a dead path, so nothing is fetched from it.

The service runs the repository's code for itself (to make a commit's
templates: git's checkouts, waf's configure and build, bytecode compilation;
and to list the test suites) in a fixed environment, `_clean_env` in
`docker/autotest/app.py`. It is the default for every process the service
starts: a call keeps the service's own environment only when it says why (git
on the shared repo itself, sudo mount and umount, and a test's own process,
whose `autotest.py` re-executes in the harness's environment). The service's
own git and sudo keep it with the image's own PATH,
`/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin`, so neither
resolves through the shared repo's `Tools/autotest`, first on the service's
PATH; the entrypoint sets the same PATH for itself. The clean environment's
`HOME` is `/data/autotest-workdir/clean-home`, an empty directory that only the
service can write (mode 0500), with `PYTHONNOUSERSITE=1`, and nothing comes
from the service's own environment. So no file in the service user's home, such
as a `~/.pymavlink/mavextra.py` (which pymavlink loads), and no user
site-packages reach a build. Git there reads the RT-150 mappings from the
image's `/etc/ardupilot/gitconfig`, which the service user's global config
includes too. Git on the shared repo, and every git the entrypoint runs (as the
service user, never as root), reads that file as its system config as well
(`GIT_CONFIG_SYSTEM`; the image has no `/etc/gitconfig`). Every git they start
inherits it, submodule recursion included, as git-submodule clears only git's
local-env-vars, so for them the mappings do not hang on the service user's
`~/.gitconfig`. Nothing starts in the clean environment, and no git runs on the
shared repo, unless that file is a regular file of root's, not a link, that
only root can write and the service user can read, in a directory of root's
that only root can write: git would run as if a missing one were empty, or skip
it as a missing include or an unreadable file, and lose the mappings without a
word. Such a refusal, like a clean home that is not empty, is an infrastructure
ERROR, and the entrypoint (`gitconfig-check.sh`) refuses to start the container
the same way, before any git. When the service starts, it drops each build
template whose configure ran in another environment (waf's lock file records
it); the template is rebuilt when next used.

Each test runs in a private user and mount namespace in which its copy is also
mounted at its build template's path (`_copy_at_template` in
`docker/autotest/app.py`). Waf's lock file and `build/c4che` record the
template's paths, so a waf build in the copy (Plane.Replay builds
`tool/Replay`) works as it would in the template, and what it writes lands in
the test's own copy. The test runs as the service's user, in its copy's own
directory; files of other owners (root's) show as owned by nobody. The
namespace needs the `SYS_ADMIN` capability the overlay mounts already use:
without it no test starts, and each is an ERROR.

Floating-point results on arm64 differ from the old x86-64 server's, so results
from that server are not numerically comparable with results from this replica.

## Usual flow

```bash
# fetch the latest local commits into the replica, then pin the full SHA
curl -s -X POST http://127.0.0.1:8000/autotest/api/git/update \
  -H 'Content-Type: application/json' -d '{"remote_name":"tyr-laboratories"}'
curl -s -X POST http://127.0.0.1:8000/autotest/api/tests/batch \
  -H 'Content-Type: application/json' \
  -d '{"vehicle":"Plane","tests":["test.Plane.ThrottleFailsafe"],
       "remote":"tyr-laboratories","ref":"<branch>","commit":"<full sha>"}'
```

Evidence: `docker exec ap-build-local tar -C /data -cf - <paths> | tar -xf -`.

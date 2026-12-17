# Determinism dev loop

Host-side tools for the determinism fix (FC-PM plan of 2026-12-16). They build
and test the fork's worktree inside the replica image, and drive the local
replica service `ap-build-local` (see `../README.md`), the only test service.
Verdict-bearing SITL runs go through `replica.py`; every compile, gtest, pytest
and flake8 run goes through `devbox.sh`.

| Variable | Default |
|---|---|
| `DETFIX_WORKTREE` | `/Users/jforbes/Documents/Development.nosync/ardupilot-starnav-extpos/.claude/worktrees/determinism-fix` |
| `DETFIX_BUILD_VOLUME` | `detfix-build`, for the default `DETFIX_WORKTREE` only (see devbox.sh) |
| `DETFIX_RUNS` | `/Users/jforbes/Documents/Development.nosync/detfix-proof` |
| `DETFIX_DESK` | `/Users/jforbes/Desktop/determinism-fix` |

Long commands (image builds, full builds, `gtests.sh`, `replica.py check` and
`run --wait`) can outlast a 600 s foreground shell: run them in the background,
wait for them to exit, and never start a second copy meanwhile.

## submodules.sh

```sh
submodules.sh <checkout> [<store .git dir>]
```

Initialises the checkout's submodules, nested ones included, offline (RT-150).
The store defaults to the checkout's common git dir, which for a worktree is
the main checkout's `.git`. Each module store under `<store>/modules` is
offered for the URL it was cloned from and for its submodule's URLs in
`.gitmodules` and git config. Every other `https://`, `http://`, `ssh://`,
`git://` or `git@` URL goes to a dead path, so a submodule with no local store
fails instead of being fetched; a `.gitmodules` or config URL with no store
exits 1. It ends with `git submodule status --recursive`.

## devbox.sh

```sh
devbox.sh [--network] <cmd...>
```

Runs the command with `bash -lc`, as user `ardupilot` (uid 999), in a throwaway
container from `ap-build-local:latest`, with the worktree read-write at `/src`
(the working directory), its common git dir read-only at its host path, the
named volume `$DETFIX_BUILD_VOLUME` at `/src/build` (by default `detfix-build`;
see "Build volume" below), and no network unless `--network` is given.
`PYTHONDONTWRITEBYTECODE=1` and `PYTEST_ADDOPTS="-p no:cacheprovider"` keep
bytecode and pytest caches out of the worktree. The exit status is the
command's.

```sh
$DET/devbox.sh ./waf configure --board sitl --no-submodule-update
$DET/devbox.sh ./waf plane
$DET/devbox.sh ./waf tests
$DET/devbox.sh build/sitl/tests/<test_binary>
$DET/devbox.sh python3 -m pytest -q Tools/autotest/unittest/<file>.py
```

- **Build volume (RT-180).** Set `DETFIX_BUILD_VOLUME` to give each worktree its
  own build volume (`detfix-build-<unit>`), so parallel builds never share
  `build/`; `gtests.sh` passes it through because it execs `devbox.sh`.
  devbox exits 2, before starting anything, on a name that does not match
  `^[A-Za-z0-9][A-Za-z0-9_.-]*$` (a path would be bind-mounted), and on a
  `DETFIX_WORKTREE` other than the default while `DETFIX_BUILD_VOLUME` is
  unset or empty, so two worktrees never share `detfix-build`.
- **Quoting (H8).** devbox joins its arguments with spaces and `bash -lc`
  parses the result again. Pass one quoted command string whenever an argument
  contains spaces: `$DET/devbox.sh 'python3 -m pytest -q -k "not panic" <file>'`.
- **Git (B5).** Only the superproject works inside devbox: the submodules'
  `.git` files hold relative paths that do not resolve under `/src`. Run
  submodule git commands on the host, and configure with
  `--no-submodule-update`.
- **pytest (B4).** `Tools/autotest/unittest/conftest.py` puts `Tools/autotest`
  and then `Tools/scripts` on `sys.path`. Name test files `test_*.py`, always
  name the files on the command line, and never add an `__init__.py` to that
  directory: it would shadow the standard library's `unittest`.
- **flake8.** `$DET/devbox.sh 'cd Tools/autotest && python3 -m flake8 <files>'`
  uses the fork's `.flake8`. AP_FLAKE8_CLEAN files must report nothing.
- **astyle (B2).** New C++ files only:
  `$DET/devbox.sh astyle --options=Tools/CodeStyle/astylerc --dry-run <new files>`
  must print only `Unchanged` lines. Modified existing files follow their
  surrounding style; never reformat existing code.
- **autotest.py in devbox (B7).** The options the service cannot pass
  (`--sim-budget`, `--sitl-wrapper`) are checked by running `autotest.py` in
  devbox with `BUILDLOGS=/tmp/bl`, after `$DET/devbox.sh ./waf plane`. These
  runs are checks of the options, not verdicts; verdicts come from the replica.
- **`logs/` (H6).** Remove a real `logs/` directory from the worktree before an
  autotest run there (start the devbox command with `rm -rf logs;`). SITL
  started by hand in the worktree, for example with `sim_vehicle.py`, leaves
  one, and the harness symlinks `logs` into its run directory.

## gtests.sh

```sh
gtests.sh
```

Builds and runs every `build/sitl/tests/test_*` binary in devbox under a
`--debug` configure, then always restores
`./waf configure --board sitl --no-submodule-update` (H3: four upstream death
tests pass only in the debug build, and `test_baro_atmosphere` differs on
arm64 without it). Each binary runs in its own directory, as `./waf check`
runs them, so files a test writes (`test_notchfilter`'s CSVs) stay in `build/`,
out of the worktree. It prints `FAILED <name>` for each failing binary and, as
the last line, `gtests: <n> ran, <f> failed`. It exits 0 only if nothing failed
and both configures succeeded. Rerun a failing binary on its own with
`$DET/devbox.sh 'cd build/sitl/tests && ./<name>'` to see its output.

## replica.py

```sh
replica.py [--api URL] [--container NAME] COMMAND ...
```

Drives the replica's REST API (default `http://127.0.0.1:8000/autotest/api/`,
container `ap-build-local`). Every command that calls the API first waits up
to 120 s for `GET status` to answer `"repo_exists": true`, so no step races a
container that `docker compose up -d` has just (re)started. If it never does,
the command exits 1 with `replica.py: service not ready`.

- `update [--ref BRANCH]`: `git/update` of BRANCH (default
  `fcpm/determinism-fix-20261216`) from the `tyr-laboratories` remote. Prints
  the service's output.
- `run --vehicle V --tests test.F.T,... --ref REF --commit SHA [--batch-id ID] [--wait]`:
  submits one batch of full test names at a full 40-hex SHA (`--ref` is passed
  through unchecked). Prints `replica.py: batch <id> submitted (<n> tests)` on
  stderr and, without `--wait`, the batch id. With `--wait` it prints
  `<test>\t<STATE>` per test, sorted, once every test has finished and its
  worktree is gone in the container, which is when its artifacts are
  collected.
- `fetch BATCH --dest DIR`: copies
  `DIR/<Family>.<Test>/{test.log,meta.json,*.txt,dataflash/*}` out with
  `docker exec <container> tar`, 25 tests per exec, and writes
  `DIR/verdicts.tsv` (`test`, `STATE`, `test_id`; sorted).
- `desktop FETCH_DIR DEST --lane TEXT`: delivers a fetched batch for review
  (RT-37). `DEST/GREEN/` (SUCCESS) and `DEST/RED/` (anything else) get
  `<Family>.<Test>.BIN`, the test's largest dataflash BIN, and
  `<Family>.<Test>.txt`, its `test.log`. It appends `## <basename DEST>`, the
  lane text and `GREEN <g>, RED <r>` to `dirname(DEST)/README.md`.
- `check --tests test.F.T,... --lane TEXT [--vehicle Plane] [--ref BRANCH] [--commit SHA]`:
  the replica check of every task. It runs `update`, then `run --wait` as
  batch `chk-<sha10>-<k>` at SHA (default: the worktree's HEAD), `fetch` to
  `$DETFIX_RUNS/<batch>` and `desktop` to `$DETFIX_DESK/<batch>`. `k` is one
  more than the largest already used by a local `chk-<sha10>-*` directory or a
  service batch id, so a check killed after it submitted never reuses its id.
  It prints the verdict lines, then `delivered: <dest>`.

Exit status: 0 ok; 1 for a non-SUCCESS test, an update line ending `FAILED`, a
missing `test.log`, a service that is not ready, or any other failure; 2 for a
usage error.

## flight-identity.sh

```sh
docker run --rm --entrypoint /bin/bash -v "$MAIN:/host/extpos:ro" -v "$DET:/det:ro" \
    ap-build-local:latest /det/flight-identity.sh <base-sha> <head-sha>
```

`$MAIN` is the main extpos checkout,
`/Users/jforbes/Documents/Development.nosync/ardupilot-starnav-extpos`, and
`$DET` is this directory. `$MAIN` cannot be a worktree: a worktree's `.git` is
a file that points into the main checkout's `.git`, outside the mount, and the
module stores that `submodules.sh` and the image's gitconfig use are in the
main checkout's `.git/modules`. If `/host/extpos/.git` is not a directory, the
script exits 2 and says so.

The flight-build identity check (T26; B11, G11): the determinism work must not
change what flies. It builds CubeOrangePlus `arduplane` from `<base-sha>` twice,
as `control-a` in `/w/a/ardupilot` and `control-b` in
`/w/b/deeper/path/ardupilot`, and once from `<head-sha>`, as `head` in
`/w/c/ardupilot`. Both SHAs are full 40-hex SHAs. It holds when:

- `build/CubeOrangePlus/bin/arduplane.bin` is byte-identical in all three;
- `arduplane.apj` is byte-identical between the two base builds, and head's
  JSON equals `control-a`'s once `git_identity` is removed from both;
- each clone's `HEAD` is the SHA it was asked for;
- each build's `git_identity` equals its own `git rev-parse --short=8 HEAD`
  (`chibios.py` takes it from git; no environment variable overrides it).

The evidence covers `arduplane.bin` and `arduplane.apj` only: the image has no
`intelhex` module (configure prints `Checking for intelhex module: disabled`),
so the build makes no `.hex` or `_with_bl.hex`.

It runs in its own throwaway container, not devbox, because it starts as root:
it downloads the aarch64 `gcc-arm-none-eabi-10-2020-q4-major` toolchain from
`firmware.ardupilot.org` (so the container needs the network), requires its
sha256 and `10.2.1 20201103 (release)`, and installs it in `/opt`. The root
stage then starts the `ardupilot` stage, which builds and compares. Started any
other way (for example with `docker run --user ardupilot`), the script exits 2
with `must be started as root, in a throwaway ap-build-local container`.
`ardupilot`'s global gitconfig resolves the fork's mavlink and DSDL submodule
URLs into the checkout mounted read-only at `/host/extpos`; root's git refuses
these clones. Each build is a `git clone --shared` of `/host/extpos` checked
out at the SHA, `submodules.sh` against `/host/extpos/.git`,
`./waf configure --board CubeOrangePlus --no-submodule-update`, and
`./waf plane` with `GIT_VERSION=00000000`,
`GIT_VERSION_EXTENDED=0000000000000000`, `GIT_VERSION_INT=0`,
`AP_BUILD_ROOT=/build` and `CCACHE_DISABLE=1` (exported before the stages
split). Never add `--consistent-builds`: it changes the flags and squashes
`__AP_LINE__`.

Stdout holds only results; download, git and build output goes to stderr. It
prints `<label> <bin sha256> <apj sha256>` for `control-a`, `control-b` and
`head`, then `IDENTICAL`, and exits 0. Otherwise it prints one line per
difference, then `DIFFERENT`, and exits 1:

- `DIFF control-a <b> arduplane.bin`, then, for that pair:
  - `DIFF control-a <b> <file>` for each generated file under
    `build/CubeOrangePlus/` that differs (`ap_version.h`, `hwdef.h`, `hw.dat`,
    `ap_romfs_embedded.h`, `ldscript.ld`), or
    `DIFF control-a <b> <file> missing` if a build lacks it;
  - `DIFF control-a <b> section <name>` for each ELF section of
    `bin/arduplane` whose `objcopy -O binary --only-section` output differs,
    and `DIFF control-a <b> section <name> only in <label>` for a section that
    only one build has. That output holds loadable contents only, so the debug
    sections, which hold the build path, never show.
- `DIFF control-a control-b arduplane.apj`, and
  `DIFF control-a <b> apj-key <key>` for each `.apj` key whose value differs
  (`git_identity` left out for `head`). Values compare as canonical JSON
  text, so `0`, `false` and `0.0` all differ.
- `DIFF <label> checkout <clone HEAD> <requested sha>`.
- `DIFF <label> git_identity <apj value> <rev-parse value>`.

Exit 2 is a usage error: not two full SHAs, a missing mount, a worktree
mounted at `/host/extpos`, or not started as root. Exit 3 is any other
failure, and stdout then has neither `IDENTICAL` nor `DIFFERENT`. It covers:

- the toolchain download, its checksum or its install;
- preparing `/w`;
- the compiler check;
- a clone, a checkout (for example a SHA the checkout lacks), `submodules.sh`,
  configure or a build;
- a missing `.bin` or `.apj`;
- `git rev-parse`;
- a failing triage step (`objdump`, `objcopy` or its temporary directory);
- a malformed `.apj`;
- writing to stdout.

The triage and `.apj` failures can come after some `DIFF` lines. A run takes a
few minutes: run it in the background. To keep the builds for a triage,
replace `--rm` with `--name flight-identity`, `docker cp` what you need out of
the stopped container (for example
`flight-identity:/w/c/ardupilot/build/CubeOrangePlus/bin/arduplane`), then
`docker rm flight-identity`.

The control is base against base: `51a967c59be0c79f84ffec4d3e5bd2ba8641116a`
as both arguments prints three lines ending
`d046078a3a3d0792e9df0a70fe503ce82a5b5fba32ab5fa4faa7fe9514b0e717 fe6fbed997ff7f9dc1682a348ee0e0e2fb7779e01053822285c598590c30768a`,
then `IDENTICAL`. A difference there is a fault in the script or the build
environment, not in the head. The check itself runs the base against the
branch head and saves stdout to
`$MAIN/.claude/fc-pm-artifacts/determinism-fix/flight-identity-<head12>.txt`,
whose last line must be `IDENTICAL`.

## Tests (B8)

On the host, with the standard library only, against a fake API on 127.0.0.1
and a fake `docker` (they never touch the replica):

```sh
python3 -m unittest discover -s docker/local/determinism/tests -t docker/local/determinism
```

The Python here is checked with flake8 in a throwaway replica container:

```sh
docker run --rm --network none --entrypoint python3 -v "$DET:/det:ro" \
    ap-build-local:latest -m flake8 --max-line-length 127 /det
```

## Image pins (B10)

The replica image (`../Dockerfile`) is linux/arm64 only and pinned throughout:

- the base, `ubuntu:22.04` by digest;
- every apt package, as `pkg=version` in `../apt-pins.txt`: the reference
  image's `dpkg-query -W`, plus `qemu-user` (`qemu-aarch64` 6.2.0, for
  `-cpu max` runs) and its `liburing2`, installed with
  `--no-install-recommends`;
- every pip package under `/usr/local`, in `../requirements.txt`, installed
  with `--no-deps` and then checked with `pip check`. pip, setuptools, wheel
  and supervisor come from apt, so their apt pins cover them.

At build time `../image-manifest.sh` writes `/etc/ardupilot/image-manifest.txt`:
`dpkg-query -W`, `pip freeze --all`, and under `# sha256` the sha256 of
cc1plus, as, ld, libc.so.6, libm.so.6, libstdc++.so.6 and libgcc_s.so.1. A
run's image identity is the container's image ID together with that file's
sha256 (H40):

```sh
docker inspect -f '{{.Image}}' ap-build-local
docker exec ap-build-local sha256sum /etc/ardupilot/image-manifest.txt
```

To compare another image (an older ID, say) with the running one:

```sh
diff <(docker run --rm -i --entrypoint sh <image> -s < docker/local/image-manifest.sh) \
     <(docker exec ap-build-local cat /etc/ardupilot/image-manifest.txt)
```

Re-pinning. The built image and its manifest are the reference.

- The Ubuntu archive indexes only the newest version in each pocket, so an
  exact rebuild can hit a superseded version. Fetch that exact `.deb` from
  Launchpad's librarian,
  `https://launchpad.net/ubuntu/+archive/primary/+files/<pkg>_<version without epoch>_<arch>.deb`,
  into a local file repo.
- Otherwise re-pin deliberately and run the gate (design §10). The pin files
  come from an image that holds the new versions:

  ```sh
  docker exec ap-build-local dpkg-query -W -f='${binary:Package}=${Version}\n' \
      | LC_ALL=C sort > docker/local/apt-pins.txt
  docker exec ap-build-local python3 -m pip freeze --all \
      --path /usr/local/lib/python3.10/dist-packages > docker/local/requirements.txt
  ```

- Rebuild with `docker compose ... up -d --build` while no test runs, never
  `down -v`.
- If a `# sha256` line changed, clear `/data/autotest-workdir/build_templates`
  in the container while no test runs. The build cache key (`build_cache_key`
  in `docker/autotest/app.py`) does not include the image, so the service
  would otherwise reuse SITL builds made with the old toolchain.

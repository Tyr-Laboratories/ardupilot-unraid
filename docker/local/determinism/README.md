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
| `DETFIX_DESK` | `/Users/jforbes/Documents/Development.nosync/ardupilot-starnav-extpos/.claude/fc-pm-artifacts/determinism-fix/deliveries` (the repo folder, never the Desktop: RT-191) |

A git the tools run on the host never uses another repository than the one it is
given: `replica.py`, `proof.py tests`, `devbox.sh` and `submodules.sh` drop
`GIT_DIR` and the other variables `git rev-parse --local-env-vars` prints, which
a git hook or `git rebase -x` passes down. The unit tests' own git goes through
`tests/gitenv.py` for the same reason. Never run the suite under `git rebase -x`
or a hook that does not clear them first.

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
- **`logs` symlink (T17b).** Run `rm logs` in a worktree before starting SITL
  by hand there: autotest runs leave `logs` as a symlink into their last run
  directory (`detrun/<test>-*/logs`), where that SITL's logs would otherwise
  land.

## gtests.sh

```sh
gtests.sh
```

Removes the `build/sitl/tests/test_*` files an earlier build left, so that only
the tests this build makes run, then builds and runs every `test_*` binary in
devbox under a `--debug` configure, and always restores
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

On the host, with the standard library only. Most run against a fake API on
127.0.0.1 and a fake `docker`. Six image tests in `tests/test_local_image.py`
need the real docker and `ap-build-local:latest`: they run in throwaway
containers (`--pull never`, no network, a timeout) as the image runs its
entrypoint, its checks, its git or its pymavlink. They are
`test_entrypoint_git_rewrites_nested_submodules`, `test_checks_agree_in_image`,
`test_entrypoint_path`, `test_in_image_never_pulls`, `test_pins_pymavlink` and
`test_pymavlink_reads_the_trees`. The last reads the trees' MAVLink XML with
host git from the extpos checkout's mavlink module store (`EXTPOS_REPO`, as for
the replica). No test touches the replicas or their volumes:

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
  and supervisor come from apt, so their apt pins cover them. pymavlink is
  2.4.50, not the bundled server's 2.4.49: 2.4.49's mavgen exits on the
  `<superseded>` elements of the trees' `common.xml`, and its dialects (the
  autotest connects with `all`) have no NAMED_VALUE_STRING (11060). 2.4.50 is
  the first release that holds the trees' own pymavlink commit (T28). MAVProxy
  stays at 1.8.74, which asks for pymavlink>=2.4.14.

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

## Determinism proof and gate

The proof (design §8.8) runs Plane and QuadPlane test sets on the replica under
several host-load profiles and requires identical verdicts and byte-identical
DataFlash BINs across them. The gate reruns a fixed sample under the two
harshest profiles. Their unit tests run with the rest (see Tests, above).

### Run directory

`proof.py run` writes one directory per run, in the layout `compare.py` reads
(H39):

| Path | Holds |
|---|---|
| `run.json` | `label`, `profile`, `commit`, `ref`, `api`, `container`, `image_id`, `manifest_sha256`, `aslr`, `warmup`, `concurrency`, `stress`, `cpus`, `load_problems`, `started_utc`, `finished_utc`, `tests`, `windows`; the hostile profile adds `plant_sentinel` and `plant_violations`, and each window's `plants` |
| `verdicts.tsv` | `test`, `state`, `batch`, `test_id`, `wall_s`: one row per test |
| `tests/<Family>.<Test>/` | the row's test: `test.log` and `dataflash/*.BIN` (othercpu adds `rc`, `native-sitl.txt` and `wrapped-sitl.txt`) |
| `raw/<batch>/` | each batch as fetched; its test moves to `tests/`, except the warm-up's |
| `plant-markers.txt` | hostile: every plant marker line read from the hostile replica, merged across invocations |

- `image_id` is the image the tests ran in, and `manifest_sha256` the sha256 of
  its `/etc/ardupilot/image-manifest.txt`. Two runs compare only when both
  match (H40).
- `aslr` is `kernel.randomize_va_space`, always 2: address randomisation stays
  on (H41).
- `warmup` is the `batch` and `state` of the run's unloaded
  `test.Plane.GetCapabilities`, which built the commit before any load (H12).
  It is delivered, but never a row.
- `load_problems` lists what the end checks of every invocation that ran rows
  found wrong with its load (a stress that was not running, a quota that was
  not in place at the end or is left after it), and the unverified load of an
  interrupted window, merged across invocations, never replaced.
- `windows` holds each invocation that got past the replica checks, recorded
  before its warm-up (a new run's once the warm-up has a verdict): its
  `stamp`, its `rows` (the tests whose batches it started, each recorded
  before its batch starts), and its `end_check`, null until its end check has
  run, then `done` with the `load_problems` it found (none count unless it
  started a batch). An end check is never repeated. A window whose
  invocation died before its end check is marked `unverified` by the next
  invocation, and the load of its rows that are verdicts is a load problem.
  `--resume` refuses (exit 2) a malformed record: each window needs exactly
  these keys (hostile: and `plants`), distinct `rows` that are the run's
  tests, a known `end_check`, and `load_problems` of strings.
- `finished_utc` is set once the end checks ran; until then the run is
  unfinished.
- `plant_violations` (hostile) is every marker the plant check found,
  whatever wrote it (an empty or unreadable marker included), merged with
  the run's earlier readings: the markers sit on a tmpfs that a stop or
  restart empties, so they are read whenever a window ends, stopped early
  included. A reading that fails, by a non-zero exit or an error, is a
  violation.
- `plant_sentinel` (hostile) names the run's sentinel,
  `/tmp/hostile-plant-run.<plant_sentinel>` on the hostile replica, written
  before each invocation's warm-up. A window's `plants` is null until a
  reading stored its markers (its warm-up's and its tests'), then `read`. A
  reading that covers such a window needs the sentinel to be there still: if
  it is gone, `/tmp` was emptied or cleared since, the window's `plants` is
  `lost`, and `plant evidence lost` is a violation.
- A row's `state` is SUCCESS, FAILURE or ERROR, or LOST when the test has no
  verdict: no `test.log`, a build error (a wall-clock build timeout is never a
  verdict), an ERROR that is not autotest's infrastructure exit, or a test that
  was cancelled or never finished.

### proof.py

```sh
proof.py tests --commit SHA --out FILE
proof.py run --profile P --commit SHA --ref REF --out DIR [--tests-from FILE] [--resume]
proof.py restore
proof.py desktop RUN_DIR DEST --lane TEXT
```

- `tests` writes the sorted `test.<Suite>.<name>` of the Plane and QuadPlane
  suites at SHA, each suite's `tests()` minus its `disabled_tests()`. It runs
  `enum/list_tests.py` in a throwaway container on a `git archive` of SHA's
  `Tools/` from `$DETFIX_WORKTREE`.
- `run` first requires the profile's replica to be ready, idle
  (`running_count` 0), without a CPU quota (`NanoCpus` 0) and without the
  stress running, with `kernel.randomize_va_space` 2; otherwise it exits 2
  without a row. The container reports the stress state in a word, so a
  docker failure (exit 1, nothing printed) never reads as "no stress": a
  check that gives no word refuses the run, and at the end of a run it is a
  load problem. It then builds the commit with the unloaded warm-up; a
  16-at-a-time profile also needs the warm-up's log to report 16 usable SITL
  slots. It applies the profile's load and checks that it is there (one stress
  worker per CPU; cpu.max `200000 100000`), else removes it and exits 2. Then
  it runs each test as its own batch, at most the profile's concurrency at a
  time, fetching each into `DIR`.
  - The exit is what `run.json` records, for every invocation: 0 when every
    row is a verdict, the run finished, it recorded no load problem and (for
    hostile) its plant check found no violation; 1 otherwise. 2: a
    precondition failed. 3: the run stopped early (fix the cause, then
    `--resume`).
  - `--resume` continues `DIR` on the same image: only the tests with no row
    or a LOST row run, never a verdict. With none left it finishes a run that
    never finished, once the replica is idle (else exit 2): it removes the
    load a window that died left and, for hostile, reads the plant markers
    that window never stored. A resume clears `finished_utc` in the write
    that records its window, so a run is never finished while that window
    is pending; one that ends before its first batch, its window no longer
    pending, leaves the run as finished as it found it. `finished_utc` is
    set only when no window is pending: while a window's plant reading keeps
    failing the run stays unfinished, and a resume with no rows left reads
    it again (and notes an interrupted window), then finishes.
  - Deliver every run that exits 0 or 1, since a LOST row is evidence too (J8):
    `...; r=$?; [ $r -le 1 ] && python3 $DET/proof.py desktop ...`.
- `restore` stops the stress and removes a CPU quota left on `ap-build-local`
  (recreating its container), after an interrupted run.
- `desktop` delivers a finished run: `DEST/GREEN|RED/<Family>.<Test>.{BIN,txt}`,
  the warm-up in `DEST/WARMUP/`, and the lane appended to
  `dirname(DEST)/README.md`, with the run's load problems and plant violations
  when it recorded any. It refuses (exit 2, one line, nothing written) a run
  that has not finished, a window still pending included (its end check or,
  for hostile, its plant reading not yet recorded), or whose `run.json`,
  windows record or verdicts cannot be read.

| Profile | Runs on | At a time | What changes |
|---|---|---|---|
| quiet | ap-build-local | 4 | nothing |
| saturated | ap-build-local | 16 | one busy loop per CPU inside the container (`detfix-stress`), stopped afterwards |
| throttled | ap-build-local | 16 | `docker update --cpus 2`; afterwards the container is recreated (`--cpus 0` keeps the quota), and `NanoCpus` 0 and cpu.max `max 100000` are checked |
| hostile | ap-build-hostile (port 8001) | 16 | the hostile replica, below |
| othercpu | throwaway containers | 4 | `SMOKE_SUBSET` by default, with SITL under `qemu-aarch64 -cpu max` on the template the warm-up built (its checkout also mounted at the template's path, so a waf build in it works, as on the replica); a row is LOST unless the watcher saw SITL under the wrapper and never saw it running natively, and every row is LOST when the template was not configured with `--no-submodule-update`, as the service configures them |

### SITL slots

`MAX_SITL_INSTANCES=19`, in `../docker-compose.yml` and the hostile replica,
leaves 16 usable slots because `BANNED_SITL_SLOTS` bans 0, 8 and 9. The
16-slot profiles run all 16 at once.

### compare.py

`compare.py [--subset] RUN_A RUN_B` exits 0 if every test is SAME; 1 for any
VERDICT, BINSET, BIN or MISSING row; 2 when the runs cannot be compared (another
image or manifest, an IDENTITY or NOBIN row, an empty or unreadable run, or a run
compared with itself). Nothing is masked, skipped or tolerated (design §5): a
difference is fixed at its source, never filtered out of the comparison.

### classify.py

`classify.py run --det DIR [--det-rerun DIR] --control DIR DIR --stock DIR [DIR ...] --stock-universe FILE --out TSV`
classifies each RED of `--det`. The first class that applies wins: DET-UNSTABLE,
INFRA, INTENTIONAL, a root-caused verdict (`KNOWN`), UNEXPLAINED (no usable
comparison), LAYER-DEFECT, UNEXPLAINED, FORK-DEFECT; then, for a stock test,
UNEXPLAINED, FORK-BEHAVIOR, STOCK-ALSO-FAILS or UNEXPLAINED; otherwise
FORK-ONLY-FAILS. The script's docstring defines each. D2 fails on any
LAYER-DEFECT; D3 on any DET-UNSTABLE, INFRA or UNEXPLAINED. Free-running control
and stock verdicts count only with a root cause (RT-182), so a `KNOWN` entry
gives a RED its recorded class even when a control run passes, but only while
the RED's normalized signature matches the entry's pattern and, for an entry
with an anchor, its log holds the root cause's own text; a RED that fails
another way falls through to the later rules. There is no ENV class: the replica
is where verdicts come from (RT-166), so a RED caused by its environment is a
defect to fix, never a label (RT-161/162). A RED whose log shows a known defect
of that environment (`REPLICA_DEFECTS`: waf refused in a test's copy, the
image's pymavlink rejecting the mavlink XML, terrain that never finishes
loading) is INFRA, whatever the control and stock runs show, so D3 fails until
it is fixed. A deterministic RED of a test in `NO_CREDIT` is UNEXPLAINED, so D3
fails, whatever the control and stock runs show; a GREEN of it is unaffected.
Its only entry is Plane.Replay: the free-running control and stock panic at
`--speedup 100` ('Failed to log replay block') on this host, so no comparison is
usable. It exits 0 only when both pass, 1 when either fails, and 2 when it
cannot classify: an unreadable run or a `--det` with no rows, a stock universe
that is empty or holds a name that is not a full Plane or QuadPlane test, a
directory given twice, a control run not at 331c156c7c or a stock run not at
74c45fc973 (each run's `run.json` `commit`), a control or stock run on another
image than `--det`'s, or a `--det-rerun` at another commit than `--det` (one
whose `run.json` cannot be read is not refused: its REDs are DET-UNSTABLE). A
log with no failure message matches no other.
`classify.py signatures DIR` lists each RED's failure signature.

D2's control is the free-running base: the local branch
`fcpm/detfix-base-freerun` at 331c156c7c (51a967c59b with the old layer's
switch reads renamed), never pushed (I5). A control run is
`proof.py run --commit 331c156c7c5a26aa52507e91ec34b019ac169999 --ref fcpm/detfix-base-freerun ...`.

### Hostile replica

```sh
EXTPOS_REPO=/path/to/ardupilot-starnav-extpos docker compose -f $DET/hostile/docker-compose.hostile.yml up -d
python3 $DET/replica.py --api http://127.0.0.1:8001/autotest/api/ --container ap-build-hostile update
# ... proof.py run --profile hostile ..., or gate.py ...
EXTPOS_REPO=/path/to/ardupilot-starnav-extpos docker compose -f $DET/hostile/docker-compose.hostile.yml stop
```

A second container of `ap-build-local:latest`, on 127.0.0.1:8001 with its own
volumes, set up so that every host difference found is present at once:
- tmpfs worktrees (6 GB) and `/tmp` (4 GB): small disks, and directories listed
  in another order;
- an unlimited stack;
- `MALLOC_ARENA_MAX=1`, `OPENBLAS_CORETYPE=NEOVERSEN1`, `LUA_PATH`,
  `SITL_WATCHDOG_RESET`, `SITL_PANIC_EXIT` and `MAVLINK_DIALECT`;
- `hostile/pymavlink-home` planted as the service's `~/.pymavlink`: a custom
  mode map, and a `mavextra.py` that leaves a marker whenever pymavlink loads
  it;
- `hostile/user-site` planted as the service user's user site-packages
  (`~/.local/lib/python3.10/site-packages`, for the image's Python): a
  `usercustomize.py` that leaves the same marker whenever a Python program of
  that user starts there with the user site enabled.

Any marker is a violation. The service runs the repository's code for itself,
its builds and suite listings, with another HOME (`_clean_env` in
`docker/autotest/app.py`). The service itself and a test's own process run
with `PYTHONNOUSERSITE=1`, and the harness makes its own environment. A
`docker exec --user ardupilot` Python command on the hostile replica leaves a
marker too. Before anything runs, a hostile run asks the service user's Python
(with `-s`, so that asking cannot load the plant) for its user site: unless
that is where the user-site plant is mounted and its `usercustomize.py` is
there, the run is refused (exit 2), as a plant that cannot fire passes any run.

A hostile run refuses another image or manifest than `ap-build-local`'s, so
recreate it (`up -d --force-recreate`) after rebuilding that image. Never
`down -v`.

### The gate

```sh
python3 $DET/gate.py --commit SHA --ref REF --out DIR [--sample FILE] [--desk DEST --lane TEXT]
```

It requires the hostile replica up on `ap-build-local`'s image and manifest,
with its user-site plant able to fire (`proof.py`'s own check, before anything
runs), and every sample test present at SHA. It updates both replicas, then runs
`gate-sample.txt` (23 tests) under saturated and then hostile, delivering each
run as it lands (`{profile}` in DEST and TEXT names the profile). It compares
the two runs and prints `GATE: PASS (verdicts pinned: <n> SUCCESS, <m> FAILURE)`
(exit 0) or `GATE: FAIL: <reason>; ...` (exit 1); it exits 2, with one line on
stderr, when it cannot run (DEST or TEXT that does not format, a sample that
does not load, or any error). Besides a comparison that differs or cannot be
made (the FAIL line gives compare's own reason: `IDENTITY`, `NOBIN`, no tests
or an unreadable run), an ERROR or LOST row and a plant violation, a FAIL
reason is a run that exited 1 (it is still delivered), any load problem a run
recorded (a missing plant or load record counts too), and a run whose rows are
not exactly the sample's tests: the gate names each test a run lacks or adds.

**Verdicts are pinned.** Each line of `gate-sample.txt` is a full test name, a
TAB and the verdict the gate expects for it, `SUCCESS` or `FAILURE`: today 22
`SUCCESS` and `test.Plane.TakeoffTakeoff3` `FAILURE` (the verdicts of the
recorded gate at fed95c2971, identical in both profiles). The gate fails, and
names the test, the profile, the pinned verdict and the one it got, when either
profile gives a sample test any other verdict, so a harness or SITL-HAL change
that makes a test fail early in both profiles cannot pass because the two runs
agree. A sample file with an empty list, a repeated name, or a line with no
verdict or one other than `SUCCESS` or `FAILURE` is refused (exit 2). This
replaces the earlier rule that any mix of `SUCCESS` and `FAILURE` passes. To
change a pinned verdict on purpose, edit `gate-sample.txt` in the same change
that alters the verdict.

The gate is required before merging harness or SITL-HAL changes, and is part of
the 4.7.3 re-stack's acceptance (design §8.8).

### Keeping the Mac awake

`proof.py run` spawns `caffeinate -dims -w <its pid>`, so the Mac neither sleeps
nor idles while a run is going; a 16-slot profile of the full suite takes hours.
Run `proof.py run` and `gate.py` in the background and wait for them to exit
(see the top of this file).

#!/usr/bin/env python3
# AP_FLAKE8_CLEAN
'''
Run Plane and QuadPlane test sets on a replica under a host-load profile, and
deliver each run for review (design section 8.8, the proof runs).

proof.py tests --commit SHA --out FILE
    Writes the sorted test.<Suite>.<name> of the Plane and QuadPlane suites at
    SHA (each suite's tests() minus its disabled_tests()) to FILE, one per
    line: enum/list_tests.py runs in a throwaway ap-build-local:latest
    container on a git archive of SHA's Tools/ from $DETFIX_WORKTREE (H24).
    Exit 0 ok; 1 if the listing fails; 2 for a usage error.
proof.py run --profile P --commit SHA --ref REF --out DIR [--tests-from FILE] [--resume]
    Checks that the profile's replica is ready (J11), idle, without a CPU
    quota or stress (as the container reports it in a word: a docker failure
    never reads as no stress, O1), and with kernel.randomize_va_space 2
    (H41); keeps the Mac awake (caffeinate); builds the commit with an
    unloaded test.Plane.GetCapabilities, the warm-up (H12), which is never a
    row; for a profile that runs 16 at a time, requires the warm-up's log to
    report 16 usable SITL slots; applies the profile's load and checks that
    it is there; then runs each test as its own batch, at most the profile's
    concurrency at a time, fetches it and records its row. FILE holds one
    full test name per line. Each invocation's window is in run.json from
    before its warm-up (a new run's from when its warm-up has a verdict):
    its rows, the tests whose batches it started, each recorded before its
    batch starts, and its end check (the load checked as still applied, then
    removed) once that has run; an end check is never repeated. The rows of
    a window that died before its end check have unverified load, a load
    problem. --resume continues DIR on the same
    image, refusing a malformed windows record: it runs only the tests with
    no row or a LOST row, never a verdict; with none left, it finishes a run
    that never finished, once the replica is idle, removing the load a
    window that died left. A resume's window write clears finished_utc; one
    that ends before its first batch, its window no longer pending, puts it
    back. finished_utc is set only when no window is pending (I1): with no
    rows left, a resume reads a window's plants still pending, or notes an
    interrupted window, then finishes.
    The exit, a resume's included, is what DIR/run.json records: 0 when every
    row is SUCCESS, FAILURE or ERROR, the run finished (finished_utc) and it
    recorded no load problem (and, for hostile, no plant violation); 1
    otherwise; 2: a precondition failed or the load could not be applied, and
    no row was added; 3: the run stopped early on an unexpected error (fix it,
    then --resume).
proof.py restore
    Stops the saturated profile's stress and removes a CPU quota left on
    ap-build-local, recreating its container; exit 0 once neither is left.
proof.py desktop RUN_DIR DEST --lane TEXT
    Delivers a finished run (RT-37, H4): DEST/GREEN|RED/<Family>.<Test>.{BIN,txt},
    its warm-up in DEST/WARMUP/ (J9), and the lane, with the run's recorded
    load problems, appended to dirname(DEST)/README.md. Exit 2, with nothing
    written, when the run has not finished (a window still pending included)
    or its run.json, windows record or verdicts cannot be read.

Profiles: quiet runs 4 tests at a time; saturated 16, plus one busy loop per
CPU inside the container (E2); throttled 16, with the container held to 2
CPUs by docker update --cpus 2, removed afterwards by recreating the container
(--cpus 0 keeps the quota). MAX_SITL_INSTANCES=19 leaves 16 usable slots.
hostile runs 16 at a time on the hostile replica (hostile/, port 8001), which
must run the local replica's image and manifest (H40); its plants (for
pymavlink and the user site) leave markers, and every marker (an empty or
unreadable one included) is a violation (exit 1): no service process may load
a plant. Before anything runs, the service user's Python must read its user
site from where the user-site plant is mounted, and the plant must be there;
otherwise the run is refused (exit 2). The markers live on a tmpfs that a stop
or restart empties, so they are read whenever a window ends, stopped early
included, and each reading is merged with the run's earlier ones, never
replacing them; a reading that fails, by a non-zero exit or an error, is a
violation. A reading that covers batches whose markers were never stored (a
window's warm-up and the tests it started) needs the run's sentinel, written
before each invocation's warm-up, to be there still; if it is gone, their
markers were lost, a violation (N1). othercpu runs SMOKE_SUBSET by default, 4
at a time, each test in a throwaway ap-build-local:latest container with SITL
under qemu-aarch64 -cpu max (othercpu/run_one.sh), on the template the warm-up
built; its row is LOST unless the watcher saw SITL under the wrapper and never
saw it running natively.

Run directory (compare.py's layout, H39):
  DIR/run.json      label, profile, commit, ref, api, container, image_id,
                    manifest_sha256 (H40), aslr, warmup {batch, state},
                    concurrency, stress, cpus, load_problems (every
                    invocation's, merged), started_utc, finished_utc, tests,
                    windows (each window's stamp, rows: the tests whose
                    batches it started, end_check: null until it has run,
                    then "done", or "unverified" once a later invocation found
                    it never ran, and the load_problems it found that count:
                    none unless it started a batch); hostile adds
                    plant_sentinel (its sentinel is
                    /tmp/hostile-plant-run.<plant_sentinel>), plant_violations,
                    and each window's plants: null until a reading stored its
                    markers, then "read", or "lost"
  DIR/verdicts.tsv  test, state, batch, test_id, wall_s
  DIR/tests/<Family>.<Test>/  the row's fetched test (test.log, dataflash/)
  DIR/raw/<batch>/  each batch as fetched; its test moves to DIR/tests/,
                    except the warm-up's, and a LOST attempt's returns here
                    when its test runs again
  DIR/plant-markers.txt  hostile: every plant marker line read, merged
othercpu rows have batch othercpu and test_id othercpu-<nnnn>, and their test
directories also hold rc, native-sitl.txt and wrapped-sitl.txt.
A row's batch is <label>-<UTC>-<nnnn>, nnnn its test's place in the sorted
list; the label is <profile>-<commit[:10]>. Its state is the service's, or
LOST when the test has no verdict: no test.log, a build error (a wall-clock
build timeout is never a verdict, H12), an ERROR that is not autotest's
infrastructure exit, or a test that was cancelled or never finished.
'''

import argparse
import concurrent.futures
import hashlib
import http.client
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import urllib.request
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass

import replica
from compare import VERDICTS_HEADER

DET = os.path.dirname(os.path.abspath(__file__))
API = "http://127.0.0.1:8000/autotest/api/"
DOCKER = "docker"
REPLICA = os.path.join(DET, "replica.py")
COMPOSE = os.path.join(DET, "..", "docker-compose.yml")
CAFFEINATE = ("caffeinate", "-dims", "-w")
DEFAULT_EXTPOS = "/Users/jforbes/Documents/Development.nosync/ardupilot-starnav-extpos"
DEFAULT_WORKTREE = DEFAULT_EXTPOS + "/.claude/worktrees/determinism-fix"
LOCAL = "ap-build-local"
IMAGE = "ap-build-local:latest"
HOSTILE = "hostile"
MANIFEST = "/etc/ardupilot/image-manifest.txt"
VEHICLE = "Plane"
WARMUP_TEST = "test.Plane.GetCapabilities"
STRESS_TAG = "detfix-stress"
STRESS = ('i=0; while [ $i -lt $(nproc) ]; do sh -c "while :; do :; done" ' + STRESS_TAG
          + ' & i=$((i+1)); done; wait')
NO_QUOTA = "max 100000"
STRESS_WORKER = "done " + STRESS_TAG     # a stress worker's args, not the loop that starts them
# The stress's state as the container itself reports it, in one word (O1): docker's own failures exit 1 with
# nothing printed, as pgrep and pkill do when nothing matches, so an exit status alone never says "no stress".
# The [d] keeps the pattern from matching the shell that runs it.
STRESS_STATE = (f'pgrep -f "[{STRESS_TAG[0]}]{STRESS_TAG[1:]}" >/dev/null; r=$?; if [ $r -eq 0 ]; then echo running; '
                'elif [ $r -eq 1 ]; then echo none; else echo "pgrep exit $r"; fi')
STRESS_STOP = (f'pkill -f "[{STRESS_TAG[0]}]{STRESS_TAG[1:]}"; r=$?; if [ $r -eq 0 ]; then echo stopped; '
               'elif [ $r -eq 1 ]; then echo none; else echo "pkill exit $r"; fi')
LOAD_CHECK_S, LOAD_POLL_S = 60, 0.5      # how long the stress may take to start (not a verdict)
SLOTS = 16                                # usable SITL slots for the profiles that run 16 at a time
MAX_SITL_INSTANCES = "19"                 # the replica's pool: 19, less banned slots 0, 8 and 9
MARKERS = "/tmp/hostile-plant-mavextra."
SENTINELS = "/tmp/hostile-plant-run."    # a run's sentinel: SENTINELS + its plant_sentinel
PLANT_CLEAR = f"rm -f {MARKERS}* {SENTINELS}*"
# The sentinel's state as the container itself reports it (M1): docker's own failures exit 1 with nothing printed,
# so test -f's exit status alone never says "absent". Run as: sh -c SENTINEL_CHECK sh <sentinel>.
SENTINEL_CHECK = 'if [ -f "$1" ]; then echo present; else echo absent; fi'
# Every line of every marker; an empty marker file, or one that cannot be read, is
# named instead (and so is a violation). awk ends a last line that lacks a newline.
PLANT_READ = (f'for f in {MARKERS}*; do [ -e "$f" ] || continue; grep -q "[^[:space:]]" "$f"; r=$?; '
              'if [ $r -eq 1 ]; then echo "empty marker $f"; elif [ $r -ne 0 ]; then echo "unreadable marker $f"; '
              'else awk 1 "$f" || echo "unreadable marker $f"; fi; done; exit 0')
# The user-site plant: hostile/docker-compose.hostile.yml mounts hostile/user-site here, as the service user's user
# site-packages for the image's Python. The service user's Python is asked, with -s so that asking cannot load the
# plant, for its user site and whether the plant's usercustomize.py is there.
SERVICE_USER = "ardupilot"
USER_SITE = "/home/ardupilot/.local/lib/python3.10/site-packages"
USER_SITE_QUERY = ("import json, os, site; s = site.getusersitepackages(); "
                   "print(json.dumps([s, os.path.isfile(os.path.join(s, 'usercustomize.py'))]))")

FULL_SHA = re.compile(r"[0-9a-f]{40}")
FULL_TEST = re.compile(r"test\.(Plane|QuadPlane)\.\w+")
LABEL = re.compile(r"[\w.-]+")
IMAGE_ID = re.compile(r"sha256:[0-9a-f]{64}")
SHA256 = re.compile(r"[0-9a-f]{64}")
TOKEN = re.compile(r"[0-9a-f]{32}")
BUILD_ERROR = re.compile(r"^Build error: ", re.M)
INFRA_EXIT = re.compile(r"Infrastructure error \(exit code (-?[0-9]+)\)")
POOL_LINE = re.compile(r"^=== Waiting for SITL instance \(\d+/(\d+) free\) ===$", re.M)
# The othercpu watcher's patterns, passed to othercpu/run_one.sh (minor i): a
# SITL running natively, and one running under the qemu-aarch64 wrapper.
NATIVE_SITL = re.compile(r"^([^ ]*/)?arduplane(\.real)?( |$)")
WRAPPED_SITL = re.compile(r"^([^ ]*/)?qemu-aarch64( [^ ]+)* ([^ ]*/)?arduplane(\.real)?( |$)")

# The API is on this machine: never send it through a configured proxy.
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


@dataclass
class Profile:
    name: str
    concurrency: int
    stress: bool
    cpus: int | None
    api: str
    container: str
    wrapper: str | None = None


PROFILES = {
    "quiet": Profile("quiet", 4, False, None, API, LOCAL),
    "saturated": Profile("saturated", 16, True, None, API, LOCAL),
    "throttled": Profile("throttled", 16, False, 2, API, LOCAL),
    HOSTILE: Profile(HOSTILE, 16, False, None, "http://127.0.0.1:8001/autotest/api/", "ap-build-hostile"),
    "othercpu": Profile("othercpu", 4, False, None, API, LOCAL, wrapper="qemu-aarch64 -cpu max"),
}

SMOKE_SUBSET = ["test.Plane." + n for n in ("GetCapabilities", "ThrottleFailsafe", "ExtWindNaNFuzz", "ScriptStats",
                                            "DeterministicLuaOrder", "MAVFTP", "WatchdogHome")]
SMOKE_SUBSET += ["test.QuadPlane.InitialMode"]
DEFAULT_TESTS = {"othercpu": SMOKE_SUBSET}


@dataclass
class Row:
    test: str
    state: str
    batch: str
    test_id: str
    wall_s: float


class Refused(Exception):
    '''A precondition failed: the run adds no row (exit 2).'''


def family_name(test: str) -> str:
    '''test.QuadPlane.X -> QuadPlane.X'''
    return test[len("test."):] if test.startswith("test.") else test


def state_for_returncode(rc: int) -> str:
    '''The service's state for autotest.py's exit code (T24): 0 SUCCESS, 3
    (its infrastructure exit) or a signal ERROR, anything else FAILURE.'''
    if rc == 0:
        return "SUCCESS"
    if rc == 3 or rc < 0:
        return "ERROR"
    return "FAILURE"


def final_state(state: str, log_text: str) -> str:
    '''A row's state from the service's STATE and the test's test.log: LOST
    for a FAILURE that is a build error (H12), an ERROR whose log does not end
    with autotest's infrastructure exit (the service's own exception), and any
    state that is not a verdict.'''
    if state == "SUCCESS":
        return "SUCCESS"
    if state == "FAILURE":
        return "LOST" if BUILD_ERROR.search(log_text) else "FAILURE"
    if state == "ERROR":
        lines = log_text.strip().splitlines()
        m = INFRA_EXIT.fullmatch(lines[-1].strip()) if lines else None
        return "ERROR" if m and state_for_returncode(int(m.group(1))) == "ERROR" else "LOST"
    return "LOST"


def build_key(commit: str) -> str:
    '''The replica's build key for Plane at commit with no waf arguments
    (build_cache_key in docker/autotest/app.py); its template is
    build_templates/bld-<key>-plane.'''
    return hashlib.sha256(f"{commit}:{VEHICLE}:[]:[]".encode()).hexdigest()[:16]


def aslr_ok(text: str) -> bool:
    '''kernel.randomize_va_space is 2, full address randomisation (H41).'''
    return text.strip() == "2"


def compose_env(environ: Mapping[str, str]) -> dict[str, str]:
    '''The environment for docker compose: environ, with EXTPOS_REPO set to
    the extpos checkout when it is unset or empty (H43).'''
    env = dict(environ)
    if not env.get("EXTPOS_REPO"):
        env["EXTPOS_REPO"] = DEFAULT_EXTPOS
    return env


def plant_violations(markers: list[str]) -> list[str]:
    '''The hostile replica's plant markers (each the repr of a program's
    sys.argv), every one a violation, whatever wrote it: the service runs the
    repository's code for itself, its suite listings included, with another
    HOME (_clean_env, docker/autotest/app.py), so no service process may load
    the plant. Blank lines are skipped.'''
    return [marker.strip() for marker in markers if marker.strip()]


def native_sitl(ps_lines: list[str]) -> list[str]:
    '''The ps -eo args= lines of a SITL running natively: arduplane (or the
    service's arduplane.real) as the program, not as a wrapper's argument.'''
    return [line for line in ps_lines if NATIVE_SITL.match(line)]


def run_window(tests: list[str], concurrency: int, run_one: Callable[[str], Row],
               stop: threading.Event | None = None) -> list[Row]:
    '''run_one(test) for each test in order, at most concurrency at a time;
    returns the rows sorted by test. No test starts once stop is set. The
    first exception sets it before its worker takes another test, so no test
    starts after a failure; the tests still running finish, then the first
    exception, in test order, propagates.'''
    stop = threading.Event() if stop is None else stop

    def guarded(test):
        if stop.is_set():
            return None
        try:
            return run_one(test)
        except BaseException:
            stop.set()
            raise

    with concurrent.futures.ThreadPoolExecutor(max_workers=concurrency) as pool:
        futures = [pool.submit(guarded, test) for test in tests]
        try:
            concurrent.futures.wait(futures, return_when=concurrent.futures.FIRST_EXCEPTION)
        except BaseException:   # this thread was interrupted (KeyboardInterrupt): start nothing more
            stop.set()
            raise
        finally:
            if stop.is_set():
                for future in futures:
                    future.cancel()
    for future in futures:
        if not future.cancelled() and future.exception() is not None:
            raise future.exception()
    rows = [future.result() for future in futures if not future.cancelled()]
    if len(rows) != len(tests) or None in rows:
        raise RuntimeError("the window stopped before every test ran")
    return sorted(rows, key=lambda row: row.test)


def _write_atomic(path, text):
    with open(path + ".tmp", "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(path + ".tmp", path)


def _read_json(path):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def write_verdicts(run_dir: str, rows: list[Row]) -> None:
    '''run_dir/verdicts.tsv: the header, then the rows sorted by test.'''
    lines = [VERDICTS_HEADER] + ["\t".join((r.test, r.state, r.batch, r.test_id, repr(float(r.wall_s))))
                                 for r in sorted(rows, key=lambda row: row.test)]
    _write_atomic(os.path.join(run_dir, "verdicts.tsv"), "\n".join(lines) + "\n")


def read_verdicts(run_dir: str) -> dict[str, Row]:
    '''{test: Row} from run_dir/verdicts.tsv. ValueError on another header, a
    short row or a repeated test.'''
    path = os.path.join(run_dir, "verdicts.tsv")
    with open(path, encoding="utf-8") as f:
        lines = f.read().splitlines()
    if not lines or lines[0] != VERDICTS_HEADER:
        raise ValueError(f"{path}: the first line is not {VERDICTS_HEADER!r}")
    rows = {}
    for line in lines[1:]:
        cols = line.split("\t")
        if len(cols) != 5 or cols[0] in rows:
            raise ValueError(f"{path}: bad or repeated row {line!r}")
        rows[cols[0]] = Row(cols[0], cols[1], cols[2], cols[3], float(cols[4]))
    return rows


def tests_to_run(tests: list[str], done: dict[str, Row]) -> list[str]:
    '''The tests, in order, with no row or a LOST row: a verdict is never rerun.'''
    return [test for test in tests if test not in done or done[test].state == "LOST"]


def _deliverable(run_dir):
    '''(rows, run.json) of a run that may be delivered. Refused, before
    anything is written, unless both read and the run finished: finished_utc
    set, a valid windows record, and no window still pending, its end check
    or (hostile) its plant reading not yet recorded (F3).'''
    try:
        rows = read_verdicts(run_dir)
        meta = _read_json(os.path.join(run_dir, "run.json"))
    except (OSError, ValueError) as e:
        raise Refused(f"cannot deliver {run_dir}: {e}") from None
    if not isinstance(meta, dict):
        raise Refused(f"cannot deliver {run_dir}: run.json is not a JSON object")
    if not meta.get("finished_utc"):
        raise Refused(f"cannot deliver {run_dir}: it has not finished (no finished_utc in run.json); --resume it")
    windows = meta.get("windows")
    if not _windows_ok(windows, meta.get("tests") or [], meta.get("profile") == HOSTILE):
        raise Refused(f"cannot deliver {run_dir}: run.json has no valid windows record")
    pending = len(_pending(windows))
    if pending:
        raise Refused(f"cannot deliver {run_dir}: it has not finished ({pending} window(s) in run.json still pending); "
                      f"--resume it")
    warmup = meta.get("warmup")
    if warmup is not None and not (isinstance(warmup, dict) and isinstance(warmup.get("state"), str)
                                   and LABEL.fullmatch(str(warmup.get("batch", "")))):
        raise Refused(f"cannot deliver {run_dir}: run.json has a bad warmup {warmup!r}")
    for key in ("load_problems", "plant_violations"):
        values = meta.get(key, [])
        if not isinstance(values, list) or not all(isinstance(v, str) for v in values):
            raise Refused(f"cannot deliver {run_dir}: run.json has bad {key} {values!r}")
    return rows, meta


def desktop(run_dir: str, dest: str, lane: str) -> tuple[int, int]:
    '''Deliver a finished run (H4): its rows to dest/GREEN|RED, its warm-up
    to dest/WARMUP (J9), and the lane to dirname(dest)/README.md as
    replica.py's desktop does, plus the warm-up's line and the run's recorded
    load problems and plant violations. Refused (nothing written) unless the
    run finished and its verdicts and run.json read. Returns (green, red) of
    the rows.'''
    rows, meta = _deliverable(run_dir)
    states = {family_name(test): row.state for test, row in rows.items()}
    green, red = replica.desktop_export(os.path.join(run_dir, "tests"), states, dest)
    warmup = meta.get("warmup")
    if warmup:
        replica.desktop_export(os.path.join(run_dir, "raw", warmup["batch"]),
                               {family_name(WARMUP_TEST): warmup["state"]}, os.path.join(dest, "WARMUP"))
    dest = os.path.abspath(dest)
    readme = os.path.join(os.path.dirname(dest), "README.md")
    text = f"## {os.path.basename(dest)}\n\n{lane}\n\nGREEN {green}, RED {red}\n"
    if warmup:
        text += f"\nwarm-up {warmup['state']} (build only, not a result row)\n"
    if meta.get("load_problems"):
        text += "\nload problems: " + "; ".join(meta["load_problems"]) + "\n"
    if meta.get("plant_violations"):
        text += "\nplant violations: " + "; ".join(meta["plant_violations"]) + "\n"
    separator = "\n" if os.path.isfile(readme) and os.path.getsize(readme) else ""
    with open(readme, "a", encoding="utf-8") as f:
        f.write(separator + text)
    return green, red


def _stamp():
    return time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())


def _utc():
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _run(argv, **kwargs) -> subprocess.CompletedProcess:
    '''Every command proof.py runs: stdout captured as text, stderr passed through.'''
    return subprocess.run(argv, stdout=subprocess.PIPE, text=True, **kwargs)


def _docker(*args):
    '''docker args; its stdout, stripped. Refused if it fails.'''
    proc = _run([DOCKER, *args])
    if proc.returncode != 0:
        raise Refused(f"docker {' '.join(args)}: exit {proc.returncode}")
    return proc.stdout.strip()


def _status(api):
    with _OPENER.open(api + "status", timeout=replica.STATUS_TIMEOUT_S) as reply:
        return json.load(reply)


def _identity(name, image_id, sha256sum_output):
    sums = sha256sum_output.split()
    manifest = sums[0] if sums else ""
    if not IMAGE_ID.fullmatch(image_id) or not SHA256.fullmatch(manifest):
        raise Refused(f"{name}: no image identity (image {image_id!r}, manifest {manifest!r})")
    return image_id, manifest


def container_identity(container: str) -> tuple[str, str]:
    '''(image ID, sha256 of its image manifest) of a running container (H40).'''
    return _identity(container, _docker("inspect", "-f", "{{.Image}}", container),
                     _docker("exec", container, "sha256sum", MANIFEST))


def image_identity() -> tuple[str, str]:
    '''(ID, sha256 of its image manifest) of ap-build-local:latest, the image
    othercpu's throwaway containers run (H40).'''
    return _identity(IMAGE, _docker("image", "inspect", "-f", "{{.Id}}", IMAGE),
                     _docker("run", "--rm", "--entrypoint", "sha256sum", IMAGE, MANIFEST))


def _run_identity(p):
    '''The image identity of the run's tests (H40). The hostile replica must
    run the local replica's image and manifest. othercpu's tests run in
    ap-build-local:latest, which must be what the replica (whose warm-up
    builds their template) runs.'''
    identity = container_identity(p.container)
    if p.name == HOSTILE:
        local = container_identity(LOCAL)
        if local != identity:
            raise Refused(f"{p.container} runs {identity}, {LOCAL} {local}: they must match (H40)")
    if p.wrapper is not None:
        image = image_identity()
        if image != identity:
            raise Refused(f"{p.container} runs {identity}, but {IMAGE} is {image} (H40)")
    return identity


def _check_idle(p):
    '''The profile's replica is ready (J11) and runs no test.'''
    try:
        replica.wait_ready(p.api)
        running = _status(p.api).get("running_count")
    except (RuntimeError, OSError, ValueError, http.client.HTTPException) as e:
        raise Refused(f"{p.api}: {e}") from None
    if running != 0:
        raise Refused(f"{p.api}: running_count {running}: the replica is not idle")


def _stress_state(container, script):
    '''(the word the container reports, "") for STRESS_STATE ("running" or
    "none") or STRESS_STOP ("stopped" or "none"); (None, the cause) when
    docker or the check gave no such word (O1).'''
    why, text = _failed([DOCKER, "exec", container, "sh", "-c", script])
    word = text.strip()
    if not why and word in ("running", "stopped", "none"):
        return word, ""
    return None, (f"docker exec: {why}" if why else f"the check reported {word!r}")


def _check_replica(p):
    '''The profile's replica is ready (J11) and idle, has no CPU quota and no
    stress running, and randomizes address spaces (H41).'''
    _check_idle(p)
    nano = _docker("inspect", "-f", "{{.HostConfig.NanoCpus}}", p.container)
    if nano != "0":
        raise Refused(f"{p.container}: a CPU quota is set (NanoCpus {nano}); run proof.py restore")
    state, why = _stress_state(p.container, STRESS_STATE)
    if state is None:
        raise Refused(f"{p.container}: could not verify that no stress is running: {why}")
    if state == "running":
        raise Refused(f"{p.container}: the stress is running; run proof.py restore")
    aslr = _docker("exec", p.container, "cat", "/proc/sys/kernel/randomize_va_space")
    if not aslr_ok(aslr):
        raise Refused(f"{p.container}: kernel.randomize_va_space is {aslr!r}, not 2 (H41)")


def list_tests(commit: str) -> list[str]:
    '''The sorted full names of the Plane and QuadPlane suites' tests at
    commit (proof.py tests). RuntimeError if the archive, the container or
    the listing fails.'''
    worktree = os.environ.get("DETFIX_WORKTREE") or DEFAULT_WORKTREE
    with tempfile.TemporaryFile() as git_err:
        git = subprocess.Popen(["git", "-C", worktree, "archive", "--format=tar", commit, "Tools"],
                               stdout=subprocess.PIPE, stderr=git_err, env=replica.git_env())
        try:
            proc = _run([DOCKER, "run", "--rm", "-i", "--network", "none", "-v", os.path.join(DET, "enum") + ":/e:ro",
                         "--entrypoint", "bash", IMAGE, "-c",
                         "mkdir -p /tmp/t && cd /tmp/t && tar -xf - && python3 /e/list_tests.py Plane QuadPlane"],
                        stdin=git.stdout)
        finally:
            git.stdout.close()
            git_rc = git.wait()
        git_err.seek(0)
        git_text = git_err.read().decode(errors="replace").strip()
    if git_rc != 0 or proc.returncode != 0:
        raise RuntimeError(f"listing the tests at {commit} failed: git archive in {worktree} exit {git_rc}"
                           f"{' (' + git_text + ')' if git_text else ''}, container exit {proc.returncode}")
    names = proc.stdout.split()
    bad = [name for name in names if not FULL_TEST.fullmatch(name)]
    if not names or bad or len(set(names)) != len(names):
        raise RuntimeError(f"the test listing at {commit} is not a set of test names: {bad[:5] or names[:5]}")
    return sorted(names)


def _keep_awake():
    '''caffeinate -dims until this process exits.'''
    try:
        return subprocess.Popen([*CAFFEINATE, str(os.getpid())])
    except OSError as e:
        raise Refused(f"cannot keep the Mac awake: {e}") from None


def _run_batch(p, commit, ref, test, batch, out):
    '''Run test alone as batch on p's replica, then fetch the batch to
    out/raw/<batch>. Returns (the service's STATE, test_id, wall seconds),
    STATE "" when the fetch holds no row for test alone.'''
    replica_cmd = [sys.executable, REPLICA, "--api", p.api, "--container", p.container]
    start = time.monotonic()
    _run(replica_cmd + ["run", "--vehicle", VEHICLE, "--tests", test, "--ref", ref, "--commit", commit,
                        "--batch-id", batch, "--wait"])
    wall_s = round(time.monotonic() - start, 1)
    raw = os.path.join(out, "raw", batch)
    _run(replica_cmd + ["fetch", batch, "--dest", raw])
    fetched = {}
    if os.path.isfile(os.path.join(raw, "verdicts.tsv")):
        with open(os.path.join(raw, "verdicts.tsv"), encoding="utf-8") as f:
            fetched = dict((cols[0], cols[1:]) for cols in (line.split("\t") for line in f.read().splitlines()))
    if list(fetched) != [test] or len(fetched[test]) != 2:
        return "", "", wall_s
    return fetched[test][0], fetched[test][1], wall_s


def _verdict(state, test_dir):
    '''final_state of a fetched test; LOST without its test.log.'''
    try:
        with open(os.path.join(test_dir, "test.log"), encoding="latin-1") as f:
            return final_state(state, f.read())
    except FileNotFoundError:
        return "LOST"


def _warmup(p, commit, ref, out, batch):
    '''H12: test.Plane.GetCapabilities at commit with no load builds the
    commit's template, so no test builds under load. It stays in
    out/raw/<batch>/ and is never a row.'''
    state, _, _ = _run_batch(p, commit, ref, WARMUP_TEST, batch, out)
    final = _verdict(state, os.path.join(out, "raw", batch, family_name(WARMUP_TEST)))
    print(f"proof.py: warm-up {batch}: {final}", file=sys.stderr)
    if final == "LOST":
        raise Refused(f"the warm-up {batch} has no verdict; if its build failed, the service keeps the failure "
                      f"until `docker restart {p.container}`")
    return {"batch": batch, "state": final}


def _shelve(out, row):
    '''Before a LOST row's test runs again, move its files from tests/ back
    to raw/<its batch>/, so tests/ only holds current rows. Never overwrites.'''
    src = os.path.join(out, "tests", family_name(row.test))
    if not os.path.isdir(src):
        return
    dst = base = os.path.join(out, "raw", row.batch, family_name(row.test))
    n = 1
    while os.path.exists(dst):
        dst, n = f"{base}.{n}", n + 1
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    os.rename(src, dst)


def _template(commit):
    return f"/data/autotest-workdir/build_templates/bld-{build_key(commit)}-plane/build/sitl/bin/arduplane"


def _read_lines(path):
    '''The non-blank lines of a file; None if it does not exist.'''
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return [line for line in f.read().splitlines() if line.strip()]
    except FileNotFoundError:
        return None


def _read_rc(path):
    '''The exit status run_one.sh wrote; None if it wrote none.'''
    lines = _read_lines(path)
    if not lines or len(lines) != 1 or not re.fullmatch(r"-?[0-9]+", lines[0].strip()):
        return None
    return int(lines[0])


def _othercpu_row(p, commit, out, test, number):
    '''Run test in a throwaway ap-build-local:latest container, SITL under
    p.wrapper (othercpu/run_one.sh), on the template the warm-up built. The
    row is LOST without an exit status, if the watcher saw SITL running
    natively, or unless it saw SITL under the wrapper (minor h).'''
    test_dir = os.path.abspath(os.path.join(out, "tests", family_name(test)))
    os.makedirs(test_dir)
    start = time.monotonic()
    _run([DOCKER, "run", "--rm", "--network", "none", "--cap-add", "SYS_ADMIN",
          "-v", f"{LOCAL}_autotest-workdir:/w:ro", "-v", f"{LOCAL}_shared-ardupilot:/data/shared-ardupilot:ro",
          "-v", os.path.join(DET, "othercpu") + ":/det:ro", "-v", test_dir + ":/out",
          "--tmpfs", "/data/autotest-workdir/worktrees:rw,exec,size=4g,mode=1777",
          "--entrypoint", "bash", IMAGE, "/det/run_one.sh", f"bld-{build_key(commit)}-plane", test, p.wrapper,
          NATIVE_SITL.pattern, WRAPPED_SITL.pattern])
    wall_s = round(time.monotonic() - start, 1)
    rc = _read_rc(os.path.join(test_dir, "rc"))
    native = _read_lines(os.path.join(test_dir, "native-sitl.txt"))
    wrapped = _read_lines(os.path.join(test_dir, "wrapped-sitl.txt"))
    if native:
        print(f"proof.py: {test}: SITL ran natively, not under {p.wrapper}: {native_sitl(native) or native}", file=sys.stderr)
    if not wrapped:
        print(f"proof.py: {test}: the watcher never saw SITL under {p.wrapper}", file=sys.stderr)
    state = "LOST" if rc is None or native is None or native or not wrapped else state_for_returncode(rc)
    return Row(test, state, "othercpu", f"othercpu-{number:04d}", wall_s)


def _failed(argv):
    '''(why the command failed, its output), run as _run runs it: "exit N",
    or the error it raised (docker that cannot run, output that does not
    decode); "" when it succeeded.'''
    try:
        proc = _run(argv)
    except (OSError, ValueError) as e:
        return f"{type(e).__name__}: {e}", ""
    return (f"exit {proc.returncode}" if proc.returncode else ""), proc.stdout


def _plant_check(p, out, meta):
    '''Read the hostile replica's plant markers and merge them into
    out/plant-markers.txt and run.json's plant_violations (A1 Important 2):
    the markers sit on a tmpfs that a stop or restart empties, so a reading
    never replaces an earlier one. The violations are the run's recorded
    ones, those of every marker line ever read, and a reading that failed
    (a non-zero exit or an error raised alike). The reading stores the
    markers of the windows no reading stored yet only if the run's sentinel,
    written before each invocation's warm-up, is still there once the markers
    are read (N1): every such window ran its warm-up and the tests in its
    rows, each recorded before its batch started. If it is gone, /tmp was
    emptied or cleared since, and their markers are lost, a violation; a
    sentinel check that fails is one too, recorded as unverifiable (F2).
    Either way those windows are not counted clean. The violations and the
    windows' plants are written together, before anything is printed (PD).'''
    pending = [window for window in meta["windows"] if window.get("plants") is None]
    failed, text = _failed([DOCKER, "exec", p.container, "sh", "-c", PLANT_READ])
    lines = [line for line in text.splitlines() if line.strip()] if not failed else []
    found = [f"plant markers not read: docker exec {p.container}: {failed}"] if failed else []
    path = os.path.join(out, "plant-markers.txt")
    merged = _union(_read_lines(path) or [], lines)
    _write_atomic(path, "".join(line + "\n" for line in merged))
    sentinel, batches = SENTINELS + meta["plant_sentinel"], sum(1 + len(window["rows"]) for window in pending)
    seen = _sentinel_seen(p.container, sentinel) if pending else "present"
    if seen == "absent":        # the check ran and found no sentinel
        found.append(f"plant evidence lost: {sentinel} not found on {p.container}, so its /tmp was emptied or cleared "
                     f"after the sentinel was written; the markers of {batches} batches (warm-ups and tests) were never "
                     f"stored")
    elif seen != "present":     # the check gave no answer (F2, M1): nothing was observed about /tmp
        found.append(f"plant evidence unverifiable: the sentinel check failed ({seen}), so whether {p.container}'s "
                     f"/tmp kept the markers of {batches} batches (warm-ups and tests) is unknown")
    meta["plant_violations"] = _union(_union(meta.get("plant_violations") or [], plant_violations(merged)), found)
    for window in pending:
        if seen != "present" or not failed:
            window["plants"] = "read" if seen == "present" else "lost"
    _write_meta(out, meta)
    for violation in plant_violations(lines):
        print(f"proof.py: hostile plant executed: {violation}", file=sys.stderr)
    for problem in found:
        print(f"proof.py: {problem}", file=sys.stderr)


def _sentinel_seen(container, sentinel):
    '''"present" or "absent", as the hostile container itself reports the
    run's sentinel (M1); otherwise why the check gave no such answer.'''
    why, text = _failed([DOCKER, "exec", container, "sh", "-c", SENTINEL_CHECK, "sh", sentinel])
    word = text.strip()
    if not why and word in ("present", "absent"):
        return word
    return why or f"the check reported {word!r}"


def _check_user_site_plant(p):
    '''The hostile replica's user-site plant can fire: its service user's
    Python reads its user site from USER_SITE, where the plant is mounted, and
    the plant's usercustomize.py is there. A plant that cannot fire leaves no
    marker whatever runs, so the run is refused instead.'''
    why, text = _failed([DOCKER, "exec", "--user", SERVICE_USER, p.container, "python3", "-s", "-c",
                         USER_SITE_QUERY])
    try:
        site, present = json.loads(text) if not why else (None, None)
    except (ValueError, TypeError):
        site, present = None, None
    if not isinstance(site, str) or not isinstance(present, bool):
        raise Refused(f"{p.container}: could not ask the service user's Python for its user site: "
                      f"{why or 'it printed ' + repr(text.strip())}")
    if site != USER_SITE:
        raise Refused(f"{p.container}: the user-site plant is at {USER_SITE}, but the service user's Python reads "
                      f"its user site from {site}, so the plant cannot fire")
    if not present:
        raise Refused(f"{p.container}: the user-site plant cannot fire: {USER_SITE}/usercustomize.py is missing")


def _plant_start(p, out, meta, resume):
    '''Before a hostile invocation's warm-up: a new run clears the markers
    and sentinels left on the replica; a resumed one reads the markers of any
    window no reading stored yet. Then the run's sentinel is written, so a
    reading can tell whether /tmp has kept every marker since (N1).'''
    if not resume:
        _docker("exec", p.container, "sh", "-c", PLANT_CLEAR)
    elif any(window.get("plants") is None for window in meta["windows"]):
        _plant_check(p, out, meta)
    _docker("exec", p.container, "touch", SENTINELS + meta["plant_sentinel"])


def _replica_row(p, commit, ref, out, test, batch):
    state, test_id, wall_s = _run_batch(p, commit, ref, test, batch, out)
    src = os.path.join(out, "raw", batch, family_name(test))
    row = Row(test, _verdict(state, src), batch, test_id, wall_s)
    if os.path.isdir(src):
        os.rename(src, os.path.join(out, "tests", family_name(test)))
    return row


def _quota(p):
    '''cpu.max under the profile's quota.'''
    return f"{p.cpus * 100000} 100000"


def _load(p):
    '''The profile's load, applied after the warm-up (H12).'''
    if p.stress:
        _docker("exec", "-d", p.container, "sh", "-c", STRESS)
    if p.cpus is not None:
        _docker("update", "--cpus", str(p.cpus), p.container)


def _verify_load(p):
    '''The load is there once applied (minor a): one stress worker running per
    CPU, and the quota read back from cpu.max. Refused otherwise. The stress
    gets LOAD_CHECK_S to start; that wall-clock bound decides no verdict.'''
    if p.stress:
        cpus = _docker("exec", p.container, "nproc")
        if not cpus.isdigit():
            raise Refused(f"{p.container}: nproc gave {cpus!r}")
        deadline = time.monotonic() + LOAD_CHECK_S
        while True:
            proc = _run([DOCKER, "exec", p.container, "pgrep", "-c", "-f", STRESS_WORKER])
            running = proc.stdout.strip()
            if proc.returncode in (0, 1) and running.isdigit() and int(running) >= int(cpus):
                break
            if time.monotonic() >= deadline:
                raise Refused(f"{p.container}: {running or '?'} of {cpus} stress workers running "
                              f"{LOAD_CHECK_S} s after the stress started")
            time.sleep(LOAD_POLL_S)
    if p.cpus is not None:
        want = _quota(p)
        got = _docker("exec", p.container, "cat", "/sys/fs/cgroup/cpu.max")
        if got != want:
            raise Refused(f"{p.container}: cpu.max reads {got!r} after docker update --cpus {p.cpus}, not {want!r}")


def _check_slots(p, out, batch):
    '''A profile that runs 16 at a time needs 16 usable SITL slots, as the
    replica reports them in the warm-up's log, "Waiting for SITL instance
    (n/16 free)" (minor b). Refused otherwise.'''
    if p.concurrency < SLOTS:
        return
    try:
        with open(os.path.join(out, "raw", batch, family_name(WARMUP_TEST), "test.log"), encoding="latin-1") as f:
            pools = POOL_LINE.findall(f.read())
    except OSError:
        pools = []
    if not pools or int(pools[-1]) != SLOTS:
        raise Refused(f"{p.container} reports {pools[-1] if pools else 'no'} usable SITL slots, not {SLOTS}: "
                      f"run it with MAX_SITL_INSTANCES={MAX_SITL_INSTANCES}")


def _quota_left(container):
    '''What is left of a CPU quota: none once NanoCpus is 0 and cpu.max is "max 100000".'''
    nano = _run([DOCKER, "inspect", "-f", "{{.HostConfig.NanoCpus}}", container])
    cpu_max = _run([DOCKER, "exec", container, "cat", "/sys/fs/cgroup/cpu.max"])
    left = []
    if nano.returncode != 0 or nano.stdout.strip() != "0":
        left.append(f"{container}: NanoCpus {nano.stdout.strip()!r} (exit {nano.returncode}), not 0")
    if cpu_max.returncode != 0 or cpu_max.stdout.strip() != NO_QUOTA:
        left.append(f"{container}: cpu.max {cpu_max.stdout.strip()!r} (exit {cpu_max.returncode}), not {NO_QUOTA}")
    return left


def _recreate(container):
    '''Remove a CPU quota by recreating ap-build-local (docker update --cpus 0
    keeps it), its pool pinned to MAX_SITL_INSTANCES=19 whatever the shell
    has (minor b); returns what is still wrong.'''
    env = compose_env(os.environ)
    env["MAX_SITL_INSTANCES"] = MAX_SITL_INSTANCES
    rc = _run([DOCKER, "compose", "-f", COMPOSE, "up", "-d", "--force-recreate", "--no-build"], env=env).returncode
    return ([f"docker compose up --force-recreate: exit {rc}"] if rc else []) + _quota_left(container)


def _unload(p):
    '''Remove the profile's load; returns what was wrong with it: a stress
    not running, running without the profile's, or whose state could not be
    checked (O1), and a quota that was not in place before the recreate or
    is left after it.'''
    problems = []
    state, why = _stress_state(p.container, STRESS_STOP)
    if state is None:
        problems.append(f"{p.container}: could not verify the stress state at the end of the run: {why}")
    elif p.stress and state != "stopped":
        problems.append(f"{p.container}: the stress was not running at the end of the run (pkill exit 1)")
    elif not p.stress and state == "stopped":
        problems.append(f"{p.container}: a stress was running during a run without one")
    if p.cpus is not None:
        proc = _run([DOCKER, "exec", p.container, "cat", "/sys/fs/cgroup/cpu.max"])
        got, rc = proc.stdout.strip(), proc.returncode
        if rc != 0 or got != _quota(p):
            problems.append(f"{p.container}: the quota was not in place at the end of the run "
                            f"(cpu.max {got!r}{f', exit {rc}' if rc else ''})")
        problems += _recreate(p.container)
    return problems


def restore() -> int:
    '''proof.py restore: no stress and no CPU quota left on ap-build-local.'''
    state, why = _stress_state(LOCAL, STRESS_STOP)
    problems = [] if state is not None else [f"{LOCAL}: could not verify the stress state: {why}"]
    if _quota_left(LOCAL):
        problems += _recreate(LOCAL)
    for problem in problems:
        print(f"proof.py: {problem}", file=sys.stderr)
    if not problems:
        print(f"restored: {LOCAL} has no stress and no CPU quota")
    return 1 if problems else 0


def _check_args(commit, tests, label):
    if not FULL_SHA.fullmatch(commit):
        raise Refused(f"--commit needs a full 40-hex SHA: {commit}")
    if not LABEL.fullmatch(label):
        raise Refused(f"a label is letters, digits, '_', '.' and '-' only: {label}")
    if not tests:
        raise Refused("no tests to run")
    bad = [test for test in tests if not FULL_TEST.fullmatch(test)]
    if bad:
        raise Refused(f"not a full Plane or QuadPlane test name: {', '.join(bad)}")
    if len(set(tests)) != len(tests):
        raise Refused("a test is named twice")


def _windows_ok(windows, tests, hostile):
    '''A run.json's windows record is well formed (PE): a list of objects
    with exactly a window's keys, a string stamp, distinct rows that are the
    run's tests, a known end_check, load_problems of strings and, for
    hostile, a known plants.'''
    keys = {"stamp", "rows", "end_check", "load_problems"} | ({"plants"} if hostile else set())
    return isinstance(windows, list) and all(
        isinstance(w, dict) and set(w) == keys and isinstance(w["stamp"], str) and isinstance(w["rows"], list)
        and all(test in tests for test in w["rows"]) and len(set(w["rows"])) == len(w["rows"])
        and w["end_check"] in (None, "done", "unverified")
        and isinstance(w["load_problems"], list) and all(isinstance(problem, str) for problem in w["load_problems"])
        and (not hostile or w["plants"] in (None, "read", "lost"))
        for w in windows)


def _pending(windows):
    '''The windows whose end check, or for hostile plant reading, is not yet
    recorded: while any is, the run is not finished (I1).'''
    return [w for w in windows if w["end_check"] is None or ("plants" in w and w["plants"] is None)]


def _open_run(out, meta, resume):
    '''(run.json's data, rows so far). A new run needs an out without
    run.json; --resume needs one of the same label, profile, commit, ref and
    tests.'''
    path = os.path.join(out, "run.json")
    if not resume:
        if os.path.exists(path):
            raise Refused(f"{out} holds a run already: --resume it, or choose another --out")
        return meta, {}
    try:
        old = _read_json(path)
        done = read_verdicts(out)
    except (OSError, ValueError) as e:
        raise Refused(f"cannot resume {out}: {e}") from None
    for key in ("label", "profile", "commit", "ref", "tests"):
        value = old.get(key) if isinstance(old, dict) else None
        if value != meta[key]:
            raise Refused(f"cannot resume {out}: its {key} is {value!r}, not {meta[key]!r}")
    if not _windows_ok(old.get("windows"), meta["tests"], meta["profile"] == HOSTILE):
        raise Refused(f"cannot resume {out}: run.json has no valid windows record")
    if meta["profile"] == HOSTILE and not TOKEN.fullmatch(str(old.get("plant_sentinel"))):
        raise Refused(f"cannot resume {out}: run.json has no valid plant_sentinel")
    return old, done


def _rows_exit(rows):
    return 1 if any(row.state == "LOST" for row in rows.values()) else 0


def _union(old, new):
    '''old, then what of new old lacks: evidence is merged, never replaced.'''
    return list(dict.fromkeys([*old, *new]))


def _write_meta(out, meta):
    _write_atomic(os.path.join(out, "run.json"), json.dumps(meta, indent=1) + "\n")


def _run_exit(p, meta, done):
    '''The run's exit as its run.json records it (A1 Important 1): 0 when
    every row is a verdict, the run finished, and it recorded no load problem
    (and, for hostile, a plant check that found no violation: plant_violations
    present and empty); 1 otherwise.'''
    if _rows_exit(done) or not meta.get("finished_utc") or meta.get("load_problems"):
        return 1
    if p.name == HOSTILE and meta.get("plant_violations") != []:
        return 1
    return 0


def _record_load(out, meta, problems):
    '''Merge an invocation's load problems into run.json (A1 Important 2).'''
    for problem in problems:
        print(f"proof.py: {problem}", file=sys.stderr)
    meta["load_problems"] = _union(meta.get("load_problems") or [], problems)
    _write_meta(out, meta)


def _note_interrupted(out, meta, done):
    '''A window whose end check never ran (its invocation died first) leaves
    the load of its rows unverified (N3): a load problem when any of them is
    a verdict (a LOST row runs again). It is marked "unverified", so it is
    counted once. Returns whether there was one.'''
    problems, found = [], False
    for window in meta["windows"]:
        if window["end_check"] is None:
            found, window["end_check"] = True, "unverified"
            rows = [test for test in window["rows"] if test in done and done[test].state != "LOST"]
            if rows:
                problems.append(f"load unverified for {len(rows)} rows run by an interrupted window ({window['stamp']})")
    if found:
        _record_load(out, meta, problems)
    return found


def _end_window(p, out, meta, window, loaded, finished=None):
    '''The end of an invocation, its window run to the end or stopped early:
    a hostile window's plant markers read first (N1); then the load removed
    and, once the invocation's window is in run.json, the end check recorded
    as done (N2), with its problems in the window and the run's
    load_problems when the window started a batch under that load. Otherwise
    no row ran under it, so they are only printed; and a resume of a
    finished run (finished, its finished_utc) whose window started no batch
    and is no longer pending leaves the run finished as it found it (F3).'''
    try:
        if window is not None and p.name == HOSTILE:
            _plant_check(p, out, meta)
    finally:
        problems = _unload(p) if loaded else []
        counted = problems if window is not None and window["rows"] else []
        for problem in problems if not counted else []:
            print(f"proof.py: {problem}", file=sys.stderr)
        if window is not None:
            window.update(end_check="done", load_problems=counted)
            if finished and not window["rows"] and not _pending(meta["windows"]):
                meta["finished_utc"] = finished
            _record_load(out, meta, counted)


def _finish(p, out, meta):
    '''finished_utc, set only when no window is pending (I1); for hostile,
    the markers of any window no reading stored yet (its invocation died
    first, or its reading failed) are read before (N1). While a reading
    still fails, the run stays unfinished, and a resume reads it again.'''
    if p.name == HOSTILE and any(window.get("plants") is None for window in meta["windows"]):
        _plant_check(p, out, meta)
    if not _pending(meta["windows"]):
        meta["finished_utc"] = _utc()
    _write_meta(out, meta)


def run_profile(profile: str, commit: str, ref: str, out: str, tests: list[str],
                label: str | None = None, resume: bool = False) -> int:
    '''proof.py run: returns its exit status (see the module docstring), as
    the run's run.json records it.'''
    p = PROFILES[profile]
    label = label or f"{p.name}-{commit[:10]}"
    try:
        _check_args(commit, tests, label)
        tests = sorted(tests)
        meta, done = _open_run(out, {
            "label": label, "profile": p.name, "commit": commit, "ref": ref, "api": p.api,
            "container": p.container, "image_id": None, "manifest_sha256": None, "aslr": None,
            "warmup": None, "concurrency": p.concurrency, "stress": p.stress, "cpus": p.cpus,
            "load_problems": [], "started_utc": _utc(), "finished_utc": None, "tests": tests, "windows": [],
            **({"plant_sentinel": uuid.uuid4().hex} if p.name == HOSTILE else {})}, resume)
    except Refused as e:
        print(f"proof.py: {e}", file=sys.stderr)
        return 2
    meta.setdefault("load_problems", [])
    todo = tests_to_run(tests, done)
    if not todo:
        print(f"proof.py: {out}: every test has a verdict", file=sys.stderr)
        if not meta.get("finished_utc") or _pending(meta["windows"]):
            # the invocation that ran the last rows stopped before finished_utc (N2-N4), or a window is pending (I1)
            try:
                _check_idle(p)
            except Refused as e:
                print(f"proof.py: {e}", file=sys.stderr)
                return 2
            if _note_interrupted(out, meta, done):
                for problem in _unload(p):     # what that window left; its rows are unverified already
                    print(f"proof.py: {problem}", file=sys.stderr)
            _finish(p, out, meta)
        return _run_exit(p, meta, done)
    awake, loaded, window, finished = None, False, None, None
    try:
        try:
            awake = _keep_awake()
            _check_replica(p)
            identity = _run_identity(p)
            if resume and (meta["image_id"], meta["manifest_sha256"]) != identity:
                raise Refused(f"cannot resume {out}: the run's image is {meta['image_id']} with manifest "
                              f"{meta['manifest_sha256']}, the replica's {identity[0]} with {identity[1]} (H40)")
            if p.name == HOSTILE:
                _check_user_site_plant(p)
            _note_interrupted(out, meta, done)
            if p.name == HOSTILE:
                _plant_start(p, out, meta, resume)
            stamp = _stamp()
            record = {"stamp": stamp, "rows": [], "end_check": None, "load_problems": [],
                      **({"plants": None} if p.name == HOSTILE else {})}
            meta["windows"].append(record)
            if resume:      # before the warm-up runs; a new run's is written once its warm-up has a verdict
                finished, meta["finished_utc"] = meta["finished_utc"], None     # pending: not finished (F3)
                _write_meta(out, meta)
                window = record
            os.makedirs(os.path.join(out, "tests"), exist_ok=True)
            meta["warmup"] = _warmup(p, commit, ref, out, f"{label}-warmup-{stamp}")
            _check_slots(p, out, meta["warmup"]["batch"])
            if p.wrapper is not None and _run([DOCKER, "exec", p.container, "test", "-x", _template(commit)]).returncode:
                raise Refused(f"{p.container} holds no {_template(commit)}: the warm-up did not build {commit} (H12)")
            meta.update(image_id=identity[0], manifest_sha256=identity[1], aslr=2)
            write_verdicts(out, list(done.values()))
            _write_meta(out, meta)
            window = record
            loaded = True
            _load(p)
            _verify_load(p)
        except Refused as e:
            print(f"proof.py: {e}", file=sys.stderr)
            return 2
        number = {test: n for n, test in enumerate(tests, 1)}
        lock = threading.Lock()

        def run_one(test):
            with lock:
                window["rows"].append(test)     # before its batch starts (N1), so before its verdict too
                _write_meta(out, meta)
            if test in done:
                _shelve(out, done[test])
            if p.wrapper is None:
                row = _replica_row(p, commit, ref, out, test, f"{label}-{stamp}-{number[test]:04d}")
            else:
                row = _othercpu_row(p, commit, out, test, number[test])
            with lock:
                done[test] = row
                write_verdicts(out, list(done.values()))
            print(f"{test}\t{row.state}", flush=True)
            return row

        run_window(todo, p.concurrency, run_one)
    finally:
        try:
            _end_window(p, out, meta, window, loaded, finished)
        finally:
            if awake is not None:
                awake.terminate()
                awake.wait()
    _finish(p, out, meta)
    return _run_exit(p, meta, done)


def _parser():
    p = argparse.ArgumentParser(prog="proof.py", description="Run, restore and deliver determinism proof runs.")
    sub = p.add_subparsers(dest="command", required=True)

    s = sub.add_parser("tests", help="list the Plane and QuadPlane tests at a commit")
    s.add_argument("--commit", required=True, help="full 40-hex SHA")
    s.add_argument("--out", required=True, help="the file to write")

    s = sub.add_parser("run", help="run a test set on a replica under a profile")
    s.add_argument("--profile", required=True, choices=sorted(PROFILES))
    s.add_argument("--commit", required=True, help="full 40-hex SHA")
    s.add_argument("--ref", required=True, help="branch or full SHA the replica fetches")
    s.add_argument("--out", required=True, help="the run directory")
    s.add_argument("--tests-from", help="one full test name per line (othercpu: SMOKE_SUBSET by default)")
    s.add_argument("--resume", action="store_true", help="continue the run in --out")

    sub.add_parser("restore", help="remove the stress and a CPU quota left on ap-build-local")

    s = sub.add_parser("desktop", help="deliver a run for review")
    s.add_argument("run_dir")
    s.add_argument("dest")
    s.add_argument("--lane", required=True)
    return p


def main(argv=None):
    try:
        args = _parser().parse_args(argv)
    except SystemExit as e:
        return e.code
    if args.command == "tests":
        if not FULL_SHA.fullmatch(args.commit):
            print(f"proof.py: --commit needs a full 40-hex SHA: {args.commit}", file=sys.stderr)
            return 2
        try:
            names = list_tests(args.commit)
        except (RuntimeError, OSError) as e:
            print(f"proof.py: {e}", file=sys.stderr)
            return 1
        _write_atomic(args.out, "".join(name + "\n" for name in names))
        print(f"proof.py: {len(names)} tests at {args.commit} in {args.out}", file=sys.stderr)
        return 0
    if args.command == "restore":
        return restore()
    if args.command == "desktop":
        try:
            desktop(args.run_dir, args.dest, args.lane)
        except Refused as e:
            print(f"proof.py: {e}", file=sys.stderr)
            return 2
        except (OSError, ValueError, KeyError, TypeError) as e:
            print(f"proof.py: {e}", file=sys.stderr)
            return 1
        print(f"delivered: {args.dest}")
        return 0
    if args.tests_from:
        try:
            with open(args.tests_from, encoding="utf-8") as f:
                tests = [line.strip() for line in f if line.strip()]
        except OSError as e:
            print(f"proof.py: {e}", file=sys.stderr)
            return 2
    elif args.profile in DEFAULT_TESTS:
        tests = list(DEFAULT_TESTS[args.profile])
    else:
        print(f"proof.py: --tests-from is required for the {args.profile} profile", file=sys.stderr)
        return 2
    try:
        return run_profile(args.profile, args.commit, args.ref, args.out, tests, resume=args.resume)
    except Exception:
        traceback.print_exc()
        print("proof.py: the run stopped early; fix the cause, then --resume it", file=sys.stderr)
        return 3


if __name__ == "__main__":
    sys.exit(main())

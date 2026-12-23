#!/usr/bin/env python3
# AP_FLAKE8_CLEAN
'''
Drive the ap-build-local replica's autotest REST API.

replica.py [--api URL] [--container NAME] COMMAND ...
  update [--ref BRANCH]
      git/update of BRANCH from the tyr-laboratories remote; prints the output.
  run --vehicle V --tests test.F.T,... --ref REF --commit SHA [--batch-id ID] [--wait]
      Submits one batch. Without --wait prints the batch id. With --wait prints
      "<test>\\t<STATE>" per test, sorted, once every test's artifacts are
      collected (its worktree is gone in the container).
  fetch BATCH --dest DIR
      Copies DIR/<Family>.<Test>/{test.log,meta.json,*.txt,dataflash/*} out of
      the container and writes DIR/verdicts.tsv (test, STATE, test_id; sorted).
  desktop FETCH_DIR DEST --lane TEXT
      Delivers a fetched batch: DEST/GREEN|RED/<Family>.<Test>.{BIN,txt}, and
      the lane appended to dirname(DEST)/README.md.
  check --tests test.F.T,... --lane TEXT [--vehicle V] [--ref BRANCH] [--commit SHA]
      update, run --wait as batch chk-<sha10>-<k>, fetch to $DETFIX_RUNS/<batch>
      and desktop to $DETFIX_DESK/<batch>. SHA defaults to the worktree's HEAD
      ($DETFIX_WORKTREE).

Every command that calls the API first waits for the service (wait_ready).
Exit status: 0 ok; 1 for a non-SUCCESS test, an update line ending FAILED, a
missing test.log, a service that is not ready, or any other failure; 2 for a
usage error.
'''

import argparse
import http.client
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

API = "http://127.0.0.1:8000/autotest/api/"
CONTAINER = "ap-build-local"
DOCKER = "docker"
REMOTE = "tyr-laboratories"
DEFAULT_REF = "fcpm/determinism-fix-20261216"
DEFAULT_WORKTREE = "/Users/jforbes/Documents/Development.nosync/ardupilot-starnav-extpos/.claude/worktrees/determinism-fix"
DEFAULT_RUNS = "/Users/jforbes/Documents/Development.nosync/detfix-proof"
DEFAULT_DESK = ("/Users/jforbes/Documents/Development.nosync/ardupilot-starnav-extpos/"
                ".claude/fc-pm-artifacts/determinism-fix/deliveries")
RESULTS_DIR = "/data/autotest-results"
WORKTREES_DIR = "/data/autotest-workdir/worktrees"
POLL_S = 5
READY_S = 120
STATUS_TIMEOUT_S = 10
HTTP_TIMEOUT_S = 900
FETCH_CHUNK = 25

FULL_TEST = re.compile(r"test\.\w+\.\w+")
FULL_SHA = re.compile(r"[0-9a-f]{40}")
TEST_ID = re.compile(r"[\w-]+")

# The variables that make git use a repository other than the one it is run in
# (GIT_DIR and the rest): `git rev-parse --local-env-vars` prints them. A tool
# run from a git hook or `git rebase -x` inherits them, and a git of its own
# then reads, or writes, the caller's repository (tests/test_replica.py checks
# this list against the installed git).
LOCAL_GIT_ENV = ("GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_CONFIG", "GIT_CONFIG_PARAMETERS", "GIT_CONFIG_COUNT",
                 "GIT_OBJECT_DIRECTORY", "GIT_DIR", "GIT_WORK_TREE", "GIT_IMPLICIT_WORK_TREE", "GIT_GRAFT_FILE",
                 "GIT_INDEX_FILE", "GIT_NO_REPLACE_OBJECTS", "GIT_REPLACE_REF_BASE", "GIT_PREFIX", "GIT_SHALLOW_FILE",
                 "GIT_COMMON_DIR")

# The API is always on this machine: never send it through a configured proxy.
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _call(api, method, path, body=None, timeout=HTTP_TIMEOUT_S):
    '''One JSON request to <api><path>; returns the decoded reply.'''
    url = api + path
    data = None if body is None else json.dumps(body).encode()
    request = urllib.request.Request(url, data=data, method=method,
                                     headers={"Content-Type": "application/json"})
    try:
        with _OPENER.open(request, timeout=timeout) as reply:
            return json.load(reply)
    except urllib.error.HTTPError as e:
        detail = e.read().decode(errors="replace").strip()
        raise RuntimeError(f"{method} {url}: HTTP {e.code} {detail}") from None


def _batch_path(batch_id):
    return "batches/" + urllib.parse.quote(batch_id, safe="")


def wait_ready(api: str, timeout: float = READY_S) -> None:
    '''Return once GET <api>status answers "repo_exists": true, asking every
    POLL_S. A refused or dropped connection, or false, keeps waiting: the
    container may just have been (re)started. Past timeout it raises
    RuntimeError("service not ready").'''
    deadline = time.monotonic() + timeout
    while True:
        try:
            if _call(api, "GET", "status", timeout=STATUS_TIMEOUT_S).get("repo_exists") is True:
                return
        except (OSError, http.client.HTTPException, ValueError):
            pass
        if time.monotonic() >= deadline:
            raise RuntimeError("service not ready")
        time.sleep(POLL_S)


def git_update(api, ref):
    '''POST git/update of ref; returns (rc, output), rc 1 if a line ends FAILED.'''
    output = _call(api, "POST", "git/update", {"remote_name": REMOTE, "ref": ref})["output"]
    failed = any(line.rstrip().endswith("FAILED") for line in output.splitlines())
    return (1 if failed else 0), output


def submit(api, vehicle, tests, ref, commit, batch_id=None):
    '''POST tests/batch; returns the batch id.'''
    body = {"vehicle": vehicle, "tests": tests, "remote": REMOTE, "ref": ref, "commit": commit}
    if batch_id:
        body["batch_id"] = batch_id
    reply = _call(api, "POST", "tests/batch", body)
    print(f"replica.py: batch {reply['batch_id']} submitted ({reply['count']} tests)", file=sys.stderr)
    return reply["batch_id"]


def _docker_sh(container, script):
    return [DOCKER, "exec", container, "sh", "-c", script]


def _worktrees_left(container, test_ids):
    '''The test ids whose worktree still exists in the container.'''
    script = (f"for t in {' '.join(map(shlex.quote, test_ids))}; do "
              f"[ -e {WORKTREES_DIR}/\"$t\" ] && echo \"$t\"; done; exit 0")
    proc = subprocess.run(_docker_sh(container, script), stdout=subprocess.PIPE, text=True)
    if proc.returncode != 0:
        raise RuntimeError(f"docker exec {container} failed (exit {proc.returncode})")
    return proc.stdout.split()


def wait_batch(api, container, batch_id):
    '''Wait until every test of the batch has finished and its artifacts are
    collected (its worktree is gone); returns sorted (test, state) pairs.'''
    while True:
        batch = _call(api, "GET", _batch_path(batch_id))
        if batch["complete"]:
            break
        time.sleep(POLL_S)
    test_ids = [t["test_id"] for t in batch["tests"]]
    while _worktrees_left(container, test_ids):
        time.sleep(POLL_S)
    return sorted((t["test"], t["state"]) for t in batch["tests"])


def _print_verdicts(rows):
    '''Print "<test>\\t<STATE>" lines; returns 0 if every test is SUCCESS, else 1.'''
    for test, state in rows:
        print(f"{test}\t{state}")
    return 0 if all(state == "SUCCESS" for _, state in rows) else 1


def _family_name(test):
    '''test.Plane.X -> Plane.X'''
    return test[len("test."):] if test.startswith("test.") else test


def _untar_results(container, test_ids, into):
    '''Extract each test id's test.log, meta.json, *.txt and dataflash/ from the
    container's results into <into>/<test_id>/, tarring only paths that exist.'''
    paths = " ".join(f"{q}/test.log {q}/meta.json {q}/*.txt {q}/dataflash" for q in map(shlex.quote, test_ids))
    script = (f"cd {RESULTS_DIR} || exit 1; set --; "
              f"for p in {paths}; do [ -e \"$p\" ] && set -- \"$@\" \"$p\"; done; "
              "[ $# -eq 0 ] || exec tar -cf - \"$@\"")
    with subprocess.Popen(_docker_sh(container, script), stdout=subprocess.PIPE) as proc:
        try:
            if proc.stdout.peek(1):
                with tarfile.open(fileobj=proc.stdout, mode="r|") as tar:
                    tar.extractall(into, filter="data")
        except tarfile.TarError as e:
            raise RuntimeError(f"docker exec {container} tar: {e}") from None
        while proc.stdout.read(65536):   # the archive's end padding: drain it so tar exits cleanly
            pass
    if proc.returncode != 0:
        raise RuntimeError(f"docker exec {container} tar failed (exit {proc.returncode})")


def fetch(api, container, batch_id, dest):
    '''Copy a batch's results to dest/<Family>.<Test>/ and write
    dest/verdicts.tsv (test, STATE, test_id; sorted), FETCH_CHUNK test ids per
    docker exec. Returns the tests that have no test.log.'''
    tests = _call(api, "GET", _batch_path(batch_id))["tests"]
    names = [t["test"] for t in tests]
    if len(set(names)) != len(names) or not all(
            FULL_TEST.fullmatch(t["test"]) and TEST_ID.fullmatch(t["test_id"]) for t in tests):
        raise RuntimeError(f"batch {batch_id}: test names must be full and unique, ids plain: {names}")
    os.makedirs(dest, exist_ok=True)
    staging = tempfile.mkdtemp(prefix=".fetch-", dir=dest)
    try:
        for i in range(0, len(tests), FETCH_CHUNK):
            _untar_results(container, [t["test_id"] for t in tests[i:i + FETCH_CHUNK]], staging)
        for t in tests:
            src, dst = os.path.join(staging, t["test_id"]), os.path.join(dest, _family_name(t["test"]))
            if os.path.isdir(dst):
                shutil.rmtree(dst)
            if os.path.isdir(src):
                os.replace(src, dst)
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    rows = sorted((t["test"], t["state"], t["test_id"]) for t in tests)
    with open(os.path.join(dest, "verdicts.tsv"), "w", encoding="utf-8") as f:
        f.writelines("\t".join(row) + "\n" for row in rows)
    missing = [test for test, _, _ in rows if not os.path.isfile(os.path.join(dest, _family_name(test), "test.log"))]
    print(f"replica.py: fetched {len(rows)} tests into {dest}", file=sys.stderr)
    for test in missing:
        print(f"replica.py: missing test.log: {test}", file=sys.stderr)
    return missing


def _largest_bin(dataflash):
    '''The largest *.BIN directly in dataflash (ties to the later name), or None.'''
    try:
        paths = [os.path.join(dataflash, n) for n in os.listdir(dataflash) if n.endswith(".BIN")]
    except FileNotFoundError:
        return None
    paths = [p for p in paths if os.path.isfile(p)]
    return max(paths, key=lambda p: (os.path.getsize(p), p)) if paths else None


def desktop_export(tests_dir: str, states: dict[str, str], dest: str) -> tuple[int, int]:
    '''For each <Family>.<Test> in states (a directory in tests_dir), write
    dest/GREEN|RED/<Family>.<Test>.BIN, its largest dataflash BIN (ties to the
    later name; none if it has none), and .txt, its test.log. SUCCESS is
    GREEN, anything else RED. Returns (green, red).'''
    counts = {"GREEN": 0, "RED": 0}
    for folder in counts:
        os.makedirs(os.path.join(dest, folder), exist_ok=True)
    for name, state in sorted(states.items()):
        folder = "GREEN" if state == "SUCCESS" else "RED"
        counts[folder] += 1
        src, out = os.path.join(tests_dir, name), os.path.join(dest, folder, name)
        bin_path = _largest_bin(os.path.join(src, "dataflash"))
        if bin_path:
            shutil.copyfile(bin_path, out + ".BIN")
        if os.path.isfile(os.path.join(src, "test.log")):
            shutil.copyfile(os.path.join(src, "test.log"), out + ".txt")
    return counts["GREEN"], counts["RED"]


def deliver(fetch_dir, dest, lane):
    '''Export a fetched batch (its verdicts.tsv) to dest, then append
    "## <basename dest>", the lane text and "GREEN <g>, RED <r>" to
    dirname(dest)/README.md. Returns (green, red).'''
    states = {}
    with open(os.path.join(fetch_dir, "verdicts.tsv"), encoding="utf-8") as f:
        for line in f.read().splitlines():
            if line:
                test, state = line.split("\t")[:2]
                states[_family_name(test)] = state
    green, red = desktop_export(fetch_dir, states, dest)
    dest = os.path.abspath(dest)
    readme = os.path.join(os.path.dirname(dest), "README.md")
    separator = "\n" if os.path.isfile(readme) and os.path.getsize(readme) else ""
    with open(readme, "a", encoding="utf-8") as f:
        f.write(f"{separator}## {os.path.basename(dest)}\n\n{lane}\n\nGREEN {green}, RED {red}\n")
    return green, red


def git_env(env=None):
    '''env (default os.environ) as a git that must act on the repository it
    is told to gets it: without any of LOCAL_GIT_ENV. GIT_CONFIG_GLOBAL and
    GIT_CONFIG_NOSYSTEM, which are not repository-locating, stay.'''
    return {name: value for name, value in (os.environ if env is None else env).items() if name not in LOCAL_GIT_ENV}


def _worktree_head():
    worktree = os.environ.get("DETFIX_WORKTREE") or DEFAULT_WORKTREE
    proc = subprocess.run(["git", "-C", worktree, "rev-parse", "HEAD"], stdout=subprocess.PIPE, text=True,
                          env=git_env())
    head = proc.stdout.strip()
    if proc.returncode != 0 or not FULL_SHA.fullmatch(head):
        raise RuntimeError(f"cannot read the HEAD of the worktree {worktree}")
    return head


def _next_check_batch(api, runs, commit):
    '''chk-<sha10>-<k>, with k past every chk-<sha10>-* directory in runs and
    every such batch id the service knows, so a killed check's id is never reused.'''
    prefix = f"chk-{commit[:10]}-"
    numbered = re.compile(re.escape(prefix) + r"([0-9]+)")
    names = [b.get("batch_id") or "" for b in _call(api, "GET", "batches")]
    if os.path.isdir(runs):
        names += os.listdir(runs)
    used = [int(m.group(1)) for m in map(numbered.fullmatch, names) if m]
    return f"{prefix}{max(used, default=0) + 1}"


def cmd_update(args):
    wait_ready(args.api, READY_S)
    rc, output = git_update(args.api, args.ref)
    print(output)
    return rc


def cmd_run(args):
    wait_ready(args.api, READY_S)
    batch_id = submit(args.api, args.vehicle, args.tests, args.ref, args.commit, args.batch_id)
    if not args.wait:
        print(batch_id)
        return 0
    return _print_verdicts(wait_batch(args.api, args.container, batch_id))


def cmd_fetch(args):
    wait_ready(args.api, READY_S)
    return 1 if fetch(args.api, args.container, args.batch, args.dest) else 0


def cmd_desktop(args):
    deliver(args.fetch_dir, args.dest, args.lane)
    print(f"delivered: {args.dest}")
    return 0


def cmd_check(args):
    commit = args.commit or _worktree_head()
    runs = os.environ.get("DETFIX_RUNS") or DEFAULT_RUNS
    desk = os.environ.get("DETFIX_DESK") or DEFAULT_DESK
    wait_ready(args.api, READY_S)
    batch = _next_check_batch(args.api, runs, commit)
    rc, output = git_update(args.api, args.ref)
    print(output, file=sys.stderr)
    if rc:
        return 1
    batch_id = submit(args.api, args.vehicle, args.tests, args.ref, commit, batch)
    rc = _print_verdicts(wait_batch(args.api, args.container, batch_id))
    if fetch(args.api, args.container, batch_id, os.path.join(runs, batch)):
        rc = 1
    deliver(os.path.join(runs, batch), os.path.join(desk, batch), args.lane)
    print(f"delivered: {os.path.join(desk, batch)}")
    return rc


def _test_list(text):
    tests = [t for t in text.split(",") if t]
    if not tests or not all(FULL_TEST.fullmatch(t) for t in tests):
        raise argparse.ArgumentTypeError(f"needs full test names, test.<Family>.<Test>[,...]: {text}")
    if len(set(tests)) != len(tests):
        raise argparse.ArgumentTypeError(f"names a test twice: {text}")
    return tests


def _full_sha(text):
    if not FULL_SHA.fullmatch(text):
        raise argparse.ArgumentTypeError(f"needs a full 40-hex SHA: {text}")
    return text


def _parser():
    p = argparse.ArgumentParser(prog="replica.py", description="Drive the replica's autotest REST API.")
    p.add_argument("--api", default=API, help=f"API base URL (default {API})")
    p.add_argument("--container", default=CONTAINER, help=f"replica container (default {CONTAINER})")
    sub = p.add_subparsers(dest="command", required=True)

    s = sub.add_parser("update", help="git/update a branch from the tyr-laboratories remote")
    s.add_argument("--ref", default=DEFAULT_REF)
    s.set_defaults(func=cmd_update)

    s = sub.add_parser("run", help="submit one batch, optionally waiting for its verdicts")
    s.add_argument("--vehicle", required=True)
    s.add_argument("--tests", required=True, type=_test_list, help="test.<Family>.<Test>[,...]")
    s.add_argument("--ref", required=True, help="branch or full SHA, passed through")
    s.add_argument("--commit", required=True, type=_full_sha)
    s.add_argument("--batch-id")
    s.add_argument("--wait", action="store_true")
    s.set_defaults(func=cmd_run)

    s = sub.add_parser("fetch", help="copy a batch's logs and BINs out of the container")
    s.add_argument("batch")
    s.add_argument("--dest", required=True)
    s.set_defaults(func=cmd_fetch)

    s = sub.add_parser("desktop", help="deliver a fetched batch as GREEN/RED BIN and log files")
    s.add_argument("fetch_dir")
    s.add_argument("dest")
    s.add_argument("--lane", required=True)
    s.set_defaults(func=cmd_desktop)

    s = sub.add_parser("check", help="update, run, fetch and deliver one replica check")
    s.add_argument("--tests", required=True, type=_test_list, help="test.<Family>.<Test>[,...]")
    s.add_argument("--lane", required=True)
    s.add_argument("--vehicle", default="Plane")
    s.add_argument("--ref", default=DEFAULT_REF)
    s.add_argument("--commit", type=_full_sha, help="default: the worktree's HEAD")
    s.set_defaults(func=cmd_check)
    return p


def main(argv=None):
    try:
        args = _parser().parse_args(argv)
    except SystemExit as e:
        return e.code
    args.api = args.api.rstrip("/") + "/"
    try:
        return args.func(args)
    except (RuntimeError, OSError, http.client.HTTPException) as e:
        print(f"replica.py: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())

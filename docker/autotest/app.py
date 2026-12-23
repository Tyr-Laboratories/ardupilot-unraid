"""
Autotest service — runs ArduPilot SITL tests and exposes results via API.
Supports concurrent tests using git worktrees for isolation.
"""
import ast
import asyncio
import ctypes
import fcntl
import json
import logging
import os
import re
import shutil
import signal
import socket
import stat
import subprocess
import time
import traceback
import uuid
from pathlib import Path

import httpx
import psutil

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel
from starlette.responses import StreamingResponse

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

app = FastAPI(title="ArduPilot Autotest", docs_url="/autotest/api/docs", redoc_url=None)

WORKDIR = Path(os.environ.get("AUTOTEST_WORKDIR", "/workdir"))
# Use shared golden repo if available; fall back to per-service clone
_shared = os.environ.get("SHARED_ARDUPILOT_DIR")
ARDUPILOT_DIR = Path(_shared) if _shared else WORKDIR / "ardupilot"
WORKTREES_DIR = WORKDIR / "worktrees"
RESULTS_DIR = Path(os.environ.get("AUTOTEST_RESULTS_DIR", "/results"))
BUILDLOGS_DIR = Path(os.environ.get("BUILDLOGS_DIR", "/buildlogs"))

# --- Locks ---
# Serialize git fetch operations (short-held, ~30s max)
_fetch_lock = asyncio.Lock()
# Per-commit locks for template creation (independent commits build in parallel)
_template_cache_guard = asyncio.Lock()  # protects template_cache dict only
_template_locks: dict[str, asyncio.Lock] = {}
# Per-key locks for builds (different vehicles/configs build in parallel)
_build_cache_guard = asyncio.Lock()  # protects build_cache dict only
_build_key_locks: dict[str, asyncio.Lock] = {}

# SITL instance pool. Each slot gets unique ports via SITL -I slot (offsets
# all of SITL's ports by slot*10). Determinism comes from removing wall-clock
# dependencies (SIM_DETERMINISTIC=1, SIM_RNG_SEED=42, PYTHONHASHSEED=0,
# per-test random.seed, lockstep ticks), NOT from CPU headroom — so we can
# heavily oversubscribe the cores. MAX_SITL_INSTANCES is env-configurable.
#
# Scaling limit: SITL's -I instance is a uint8, so slot must stay <= 255.
# Within that, the framework used to collide: the Python lockstep socket
# bound a fixed 5791+slot*10 which is congruent mod 10 with SITL's rcin bind
# 5501+slot*10 (differ by 290) -> EADDRINUSE at >=30 concurrent slots. That
# was fixed on the framework side by binding the Python lockstep socket to an
# ephemeral port (SITL acks to the from-address), so slot*10 stride is
# collision-free up to the 255 -I cap.
MAX_SITL_INSTANCES = int(os.environ.get("MAX_SITL_INSTANCES", "16"))
# RT-119 (founder-approved server fix, 2026-07-24): slots whose
# 10-strided port families land on ports bound by this container's own
# services are EXCLUDED from the pool. Observed on every mass batch: a
# few tests boot-die with 'bind failed on port 8000 - Address already
# in use' — slot 224's SERIAL0 is 5760 + 10*224 = 8000, the API port.
# TCP listeners in this netns: 8000 (api proxy), 8080/8090/8091
# (uvicorns), 6379 (redis — offset +9 of slot 61's block, NOT a bound
# SITL offset, so 61 stays usable), 2019 (below every family).
# Poisoned slots:
#   SERIAL0 family 5760+10i:            i=224 (:8000), 232 (:8080),
#                                       233 (:8090/:8091)
#   spare_network_port family 8000+10i: i=0 (:8000), 8 (:8080),
#                                       9 (:8090/:8091)
BANNED_SITL_SLOTS = frozenset({0, 8, 9, 224, 232, 233})
SITL_POOL_SIZE = sum(1 for _i in range(MAX_SITL_INSTANCES)
                     if _i not in BANNED_SITL_SLOTS)
sitl_instance_pool = asyncio.Queue()
for _i in range(MAX_SITL_INSTANCES):
    if _i not in BANNED_SITL_SLOTS:
        sitl_instance_pool.put_nowait(_i)

tests: dict[str, dict] = {}

# --- Server-Sent Events ---
# Each connected client gets a queue; state changes push to all queues.
_sse_clients: list[asyncio.Queue] = []


def _notify_state_change(test_id: str, state: str):
    """Push a state-change event to all connected SSE clients."""
    data = json.dumps({"test_id": test_id, "state": state})
    for q in _sse_clients:
        try:
            q.put_nowait(data)
        except asyncio.QueueFull:
            pass  # drop event for slow clients


def _set_state(test_info: dict, state: str):
    """Set test state and notify SSE clients."""
    test_info["state"] = state
    _notify_state_change(test_info["test_id"], state)


# Cache of ready-to-copy template worktrees keyed by commit SHA
# Each entry: {"path": Path, "last_used": float}
template_cache: dict[str, dict] = {}
TEMPLATES_DIR = WORKDIR / "templates"
MAX_CACHED_TEMPLATES = 10

# Cache of pre-built templates keyed by (commit, vehicle, waf_configure, waf_build)
# Each entry: {"path": Path, "last_used": float}
build_cache: dict[str, dict] = {}
BUILD_TEMPLATES_DIR = WORKDIR / "build_templates"
MAX_CACHED_BUILDS = 10
# waf's lock file at a build template's top, which records the environment the
# template's configure ran in
WAF_LOCK = ".lock-waf_linux_build"

# WP8 hostile fix: the HOME of the processes that run the repository's code
# for the service (_clean_env), and their git config, a file of the image that
# only root writes (docker/local/Dockerfile, docker/bundled/Dockerfile)
CLEAN_HOME = WORKDIR / "clean-home"
CLEAN_GITCONFIG = "/etc/ardupilot/gitconfig"
# Why a process the service starts keeps the service's own environment (run_cmd's
# keep_env, _spawn_env); every other process runs in _clean_env()
SHARED_REPO_GIT = ("git on the shared repo itself: fetching and resolving refs use the service's remotes and "
                   "credentials, and run none of the repository's code")
SUDO_MOUNT = "sudo mount or umount: sudo resets the environment itself, and neither runs the repository's code"
# The image's own tool directories (the harness's FIXED_PATH too): the PATH of the clean environment and of the
# service's own git and sudo, which keep the rest of its environment. The service's PATH starts with the shared
# repo's Tools/autotest, a checkout, where a git or sudo must never resolve
SYSTEM_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"

# Cache of failed build keys to avoid retrying broken builds.
# Cleared on container restart. Key -> error message.
_build_failures: dict[str, str] = {}


def save_test_metadata(test_info: dict):
    """Persist test metadata to disk as JSON."""
    meta_path = RESULTS_DIR / test_info["test_id"] / "meta.json"
    meta_path.parent.mkdir(parents=True, exist_ok=True)
    meta = {
        "test_id": test_info["test_id"],
        "batch_id": test_info.get("batch_id"),
        "vehicle": test_info["vehicle"],
        "test": test_info["test"],
        "remote": test_info["remote"],
        "ref": test_info["ref"],
        "state": test_info["state"],
        "waf_configure_args": test_info.get("waf_configure_args", []),
        "waf_build_args": test_info.get("waf_build_args", []),
        "created_at": test_info["created_at"],
        "finished_at": test_info.get("finished_at"),
    }
    meta_path.write_text(json.dumps(meta, indent=2), encoding="utf-8")


def load_persisted_tests():
    """Reload test metadata from disk on startup."""
    if not RESULTS_DIR.exists():
        return
    count = 0
    for test_dir in RESULTS_DIR.iterdir():
        if not test_dir.is_dir():
            continue
        meta_path = test_dir / "meta.json"
        if not meta_path.exists():
            continue
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            test_id = meta["test_id"]
            # Mark any previously-running tests as ERROR (interrupted by restart)
            if meta["state"] in ("PENDING", "UPDATING", "BUILDING", "TESTING"):
                meta["state"] = "ERROR"
                meta["finished_at"] = meta.get("finished_at") or time.time()
                meta_path.write_text(json.dumps(meta, indent=2), encoding="utf-8")
            # Load log from disk
            log_path = test_dir / "test.log"
            log_text = log_path.read_text(encoding="utf-8") if log_path.exists() else ""
            tests[test_id] = {
                **meta,
                "log": log_text,
                "task": None,
                "process": None,
                "worktree": None,
            }
            count += 1
        except Exception as e:
            logger.warning(f"Failed to load test metadata from {test_dir}: {e}")
    logger.info(f"Loaded {count} persisted test(s) from disk")


@app.on_event("startup")
async def startup():
    """Load persisted tests and clean up orphaned worktrees."""
    # 0. Prime psutil CPU counter (first call with interval=0 always returns 0)
    psutil.cpu_percent(interval=None)

    # 1. Reload test history from disk
    load_persisted_tests()

    # 2. Clean up orphaned test copies and buildlogs (plain dirs, just rm),
    # once each overlay work dir's root-owned work/ is gone (C6)
    if WORKTREES_DIR.exists():
        for item in WORKTREES_DIR.iterdir():
            if item.is_dir() and item.name.startswith(".work_"):
                _clear_overlay_work(item.name.removeprefix(".work_"))
        for item in WORKTREES_DIR.iterdir():
            if item.is_dir():
                shutil.rmtree(item, ignore_errors=True)
                logger.info(f"Cleaned up test copy: {item.name}")

    # 3. Reload build templates from disk into cache, but drop those
    # configured with submodule updates (R3), or not in the clean environment
    # (WP8 hostile fix), which are rebuilt when used
    if BUILD_TEMPLATES_DIR.exists():
        for item in BUILD_TEMPLATES_DIR.iterdir():
            if item.is_dir() and item.name.startswith("bld-") and not _submodule_updates_off(item):
                shutil.rmtree(item, ignore_errors=True)
                logger.info(f"Dropped build template {item.name}: not configured with --no-submodule-update")
            elif item.is_dir() and item.name.startswith("bld-") and not _configured_clean(item):
                shutil.rmtree(item, ignore_errors=True)
                logger.info(f"Dropped build template {item.name}: not configured in the clean environment")
            elif item.is_dir() and item.name.startswith("bld-"):
                # Dir name: bld-<16char_key>-<vehicle>
                # Extract key: everything between first and last hyphen-segment
                parts = item.name.split("-")
                # parts = ["bld", "<key>", "<vehicle>"] but key may be 8 or 16 chars
                key = parts[1] if len(parts) >= 3 else item.name
                build_cache[key] = {"path": item, "last_used": time.time()}
                logger.info(f"Restored build template: {item.name} (key={key})")
        logger.info(f"Restored {len(build_cache)} build template(s) from disk")

    # Evict excess build templates down to MAX_CACHED_BUILDS
    while len(build_cache) > MAX_CACHED_BUILDS:
        oldest_key = min(build_cache, key=lambda k: build_cache[k]["last_used"])
        oldest = build_cache.pop(oldest_key)
        if oldest["path"].exists():
            shutil.rmtree(oldest["path"], ignore_errors=True)
        logger.info(f"Startup eviction: build template {oldest_key[:8]}")

    # 4. Reload source templates into cache
    if (ARDUPILOT_DIR / "waf").exists() and TEMPLATES_DIR.exists():
        for tpl in TEMPLATES_DIR.iterdir():
            if tpl.is_dir() and tpl.name.startswith("tpl-"):
                commit_prefix = tpl.name.removeprefix("tpl-")
                # Find full commit SHA
                rc, out = await run_cmd(
                    ["git", "rev-parse", commit_prefix],
                    cwd=ARDUPILOT_DIR, timeout=10, keep_env=SHARED_REPO_GIT,
                )
                commit = out.strip() if rc == 0 else commit_prefix
                template_cache[commit] = {"path": tpl, "last_used": time.time()}
                logger.info(f"Restored source template: {tpl.name} -> {commit[:12]}")
        logger.info(f"Restored {len(template_cache)} source template(s) from disk")

        # Evict excess source templates down to MAX_CACHED_TEMPLATES
        while len(template_cache) > MAX_CACHED_TEMPLATES:
            oldest_key = min(template_cache, key=lambda k: template_cache[k]["last_used"])
            oldest = template_cache.pop(oldest_key)
            try:
                await run_cmd(["git", "worktree", "unlock", str(oldest["path"])], cwd=ARDUPILOT_DIR, timeout=10,
                              keep_env=SHARED_REPO_GIT)
            except Exception:
                pass
            try:
                await run_cmd(["git", "worktree", "remove", "--force", str(oldest["path"])], cwd=ARDUPILOT_DIR,
                              timeout=30, keep_env=SHARED_REPO_GIT)
            except Exception:
                shutil.rmtree(oldest["path"], ignore_errors=True)
            logger.info(f"Startup eviction: source template {oldest_key[:12]}")

        await run_cmd(["git", "worktree", "prune"], cwd=ARDUPILOT_DIR, keep_env=SHARED_REPO_GIT)
    logger.info("Startup cleanup complete")


# --- Models ---

class TestRequest(BaseModel):
    vehicle: str = "Plane"
    test: str = "test.PlaneTests1b"
    remote: str = "origin"
    ref: str = "master"
    commit: str | None = None  # Pin exact SHA — fetches ref but checks out this commit
    waf_configure_args: list[str] = []
    waf_build_args: list[str] = []
    batch_id: str | None = None


class BatchSubmitRequest(BaseModel):
    """Submit multiple tests at once as a batch."""
    vehicle: str = "Plane"
    tests: list[str]  # e.g. ["test.Plane.Foo", "test.Plane.Bar"]
    remote: str = "origin"
    ref: str = "master"
    commit: str | None = None
    waf_configure_args: list[str] = []
    waf_build_args: list[str] = []
    batch_id: str | None = None  # client can supply; auto-generated if omitted


class GitUpdateRequest(BaseModel):
    remote_url: str | None = None
    remote_name: str = "origin"
    ref: str = "master"


class AddRemoteRequest(BaseModel):
    name: str
    url: str


# --- Helpers ---

def _worker_cpu_affinity():
    """RT-98 (founder, 2026-07-22): keep CPU 0 free of build/SITL work so
    the API and web UI stay responsive while tests pin the box (observed:
    load 356, dashboard unreachable). Applied as preexec_fn on build and
    test subprocesses; children inherit the mask."""
    try:
        cpus = sorted(os.sched_getaffinity(0))
        if len(cpus) > 1:
            os.sched_setaffinity(0, set(cpus[1:]))
    except (AttributeError, OSError):
        pass


# WP8a: waf records the build template's absolute paths (its lock file's
# run_dir, top_dir and out_dir; build/c4che's SRCROOT, BUILDROOT and INCLUDES)
# and accepts its lock file only in a directory with the inode of a recorded
# path. A test's copy lives at another path, so a waf build in it (Plane.Replay
# builds tool/Replay) was refused as "not configured". Each test's process tree
# therefore runs in a private mount namespace in which its copy is also mounted
# at the template's path: every recorded path is the copy, waf builds there,
# and what the test writes through those paths lands in its own copy, never in
# the shared template or another test's copy. The test still runs in its copy's
# own directory. The service has no capabilities, so the mount namespace
# belongs to a new user namespace that maps only the service's uid and gid: the
# test runs as the same user and groups, still without capabilities, and sees
# files of other owners (root's) as owned by nobody.
_CLONE_NEWNS = 0x00020000
_CLONE_NEWUSER = 0x10000000
_MS_BIND = 0x1000
_MS_REC = 0x4000
_MS_PRIVATE = 0x40000


def _copy_at_template(copy: Path, template: Path, report: socket.socket):
    """A preexec_fn that moves the test's process into a private user and mount
    namespace in which copy is also mounted at template's path, then sends
    "ns" on report, a datagram socket, with a descriptor of that namespace
    attached (R2: the service holds it, recorded before the process can
    exit). If a step fails, it sends "<step>: [Errno <n>] <reason>" instead
    and raises, and then the test never starts: CPython replaces the exception
    with a SubprocessError of its own, so report is how the service learns
    which step failed."""
    libc = ctypes.CDLL(None, use_errno=True)
    unshare = libc.unshare
    unshare.argtypes = [ctypes.c_int]
    mount = libc.mount
    mount.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_char_p, ctypes.c_ulong, ctypes.c_void_p]
    uid, gid = os.getuid(), os.getgid()
    id_maps = (("setgroups", b"/proc/self/setgroups", b"deny"),
               ("uid_map", b"/proc/self/uid_map", b"%d %d 1" % (uid, uid)),
               ("gid_map", b"/proc/self/gid_map", b"%d %d 1" % (gid, gid)))
    source, target = os.fsencode(copy), os.fsencode(template)

    def check(rc: int):
        if rc != 0:
            err = ctypes.get_errno()
            raise OSError(err, os.strerror(err))

    def enter():
        step = "unshare"
        try:
            check(unshare(_CLONE_NEWUSER | _CLONE_NEWNS))
            for step, path, text in id_maps:
                fd = os.open(path, os.O_WRONLY)
                try:
                    os.write(fd, text)
                finally:
                    os.close(fd)
            # nothing mounted here propagates out of the namespace
            step = "make-rprivate"
            check(mount(b"none", b"/", None, _MS_REC | _MS_PRIVATE, None))
            step = "bind"
            check(mount(source, target, None, _MS_BIND, None))
            step = "hand over the mount namespace"
            socket.send_fds(report, [b"ns"], [os.open("/proc/self/ns/mnt", os.O_RDONLY)])
        except OSError as e:
            try:
                report.send(f"{step}: [Errno {e.errno}] {e.strerror}".encode(errors="replace"))
            except OSError:
                pass
            raise
    return enter


def _received(sock: socket.socket) -> tuple[str, int | None]:
    """The datagram the test's process sent on sock before it exec'd or
    failed to start, and the descriptor it carried: ("", None) if none. It
    sent before the service saw it start or fail, so nothing waits here."""
    sock.setblocking(False)
    try:
        msg, fds, _, _ = socket.recv_fds(sock, 4096, 1)
    except OSError:
        return "", None
    for fd in fds:
        # received descriptors are inheritable; no child of the service may hold the test's namespace (H1)
        os.set_inheritable(fd, False)
    return msg.decode(errors="replace"), (fds[0] if fds else None)


def _ns_identity(st: os.stat_result) -> tuple[int, int]:
    return st.st_dev, st.st_ino


def _release_mnt_ns(test_info: dict) -> None:
    """Close the test's held mount namespace, once its last kill has run."""
    fd = test_info.pop("mnt_ns", None)
    if fd is not None:
        os.close(fd)


def _state_for_returncode(rc: int) -> str:
    """A test's final state from autotest.py's exit code: 0 is SUCCESS; 3
    (autotest's infrastructure-error exit) or a negative code (killed by a
    signal) is ERROR; anything else is FAILURE."""
    if rc == 0:
        return "SUCCESS"
    if rc == 3 or rc < 0:
        return "ERROR"
    return "FAILURE"


def _result_line(rc: int) -> str:
    """The log line that records a test's exit code."""
    state = _state_for_returncode(rc)
    if state == "SUCCESS":
        return "\nAll tests passed!\n"
    if state == "ERROR":
        return f"\nInfrastructure error (exit code {rc})\n"
    return f"\nTests failed (exit code {rc})\n"


def _kill_test_processes(test_id: str, proc) -> None:
    """RT-174: once a test has ended or been cancelled, kill its session's
    process group, any process whose executable or working directory is in
    its worktree, and every process in its private mount namespace, so no
    process outlives its test. In that namespace a process can sit in the
    copy through the template's path (waf and its compilers do), which the
    path rule does not see. The service holds the namespace from the test's
    start to its last kill, so no other namespace can take its identity."""
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    root = WORKTREES_DIR / test_id
    held = tests.get(test_id, {}).get("mnt_ns")
    ns = _ns_identity(os.fstat(held)) if held is not None else None
    for p in psutil.process_iter(["exe", "cwd"]):
        paths = [Path(x) for x in (p.info["exe"], p.info["cwd"]) if x]
        mine = any(x == root or root in x.parents for x in paths)
        if not mine and ns is not None:
            try:
                mine = _ns_identity(os.stat(f"/proc/{p.pid}/ns/mnt")) == ns
            except OSError:
                pass
        if mine:
            try:
                p.kill()
            except psutil.Error:
                pass


def _clean_env() -> dict[str, str]:
    """WP8 hostile fix: the whole environment of every process that runs the
    repository's code for the service (making a commit's templates: git's
    checkouts, waf's configure and build, bytecode compilation; listing the
    test suites), all but a test's autotest.py, which makes its own.
    Constants, so nothing in the service's environment or its user's home
    reaches that code. PATH finds python3, git and the compilers, without the
    service's first entry (the shared repo's Tools/autotest, which its
    PYTHONPATH names too); HOME is CLEAN_HOME, since pymavlink, which the
    build imports through dronecan, loads $HOME/.pymavlink/mavextra.py;
    PYTHONNOUSERSITE keeps user site-packages out wherever HOME is; LANG and
    LC_ALL make Python read and write UTF-8 text; GIT_CONFIG_GLOBAL is the git
    config the submodule step needs (RT-150's URL rewrites and
    safe.directory; on the replica, protocol.file.allow for the local module
    stores too), which submodule recursion keeps: it is not one of git's
    local-env-vars, which git-submodule clears."""
    return {
        "PATH": SYSTEM_PATH,
        "HOME": str(CLEAN_HOME),
        "PYTHONNOUSERSITE": "1",
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "GIT_CONFIG_GLOBAL": CLEAN_GITCONFIG,
    }


class UncleanEnvironment(Exception):
    """The clean environment is not what _clean_env needs, so nothing starts
    in it: an infrastructure error. Not a RuntimeError, which the caller of
    get_or_create_build_template reports as a build failure."""


def _make_clean_home():
    """Make CLEAN_HOME if it is missing, require an empty directory (not a
    link) of the service's own, and leave it read-only (mode 0500), so that
    nothing but the service can write in it. A file found in it is an error,
    never cleared: something put it there."""
    CLEAN_HOME.mkdir(mode=0o500, parents=True, exist_ok=True)
    found = CLEAN_HOME.lstat()
    if not stat.S_ISDIR(found.st_mode) or found.st_uid != os.getuid():
        raise UncleanEnvironment(f"{CLEAN_HOME}, the HOME of the repository's code, is not a directory of the "
                                 f"service's own")
    CLEAN_HOME.chmod(0o500)
    names = sorted(os.listdir(CLEAN_HOME))
    if names:
        raise UncleanEnvironment(f"{CLEAN_HOME}, the HOME of the repository's code, is not empty: {', '.join(names)}")


def _check_clean_gitconfig():
    """Require CLEAN_GITCONFIG to be a regular file of root's, not a link,
    that no group or other user can write and the service user can read,
    before any git the service runs. Git reads the file three ways: the
    clean environment names it as GIT_CONFIG_GLOBAL; git on the shared repo
    reads it as its system config, GIT_CONFIG_SYSTEM, as the entrypoint's git
    does; and the service user's global config includes it. Git runs as if a
    missing file were empty, however it is named, and skips a file it cannot
    read as GIT_CONFIG_GLOBAL, so without this check RT-150's URL rewrites
    could be lost without a word; a file its group or others can write could
    lose them too. The service user reads root's
    file through its "other" read bit, which is required. The directory that
    holds the file must be root's too, and writable by root alone, or the
    file could be replaced between this check and git's read."""
    try:
        found = os.lstat(CLEAN_GITCONFIG)
        mode = stat.filemode(found.st_mode)
        parent = os.path.dirname(CLEAN_GITCONFIG)
        held = os.stat(parent)
        if not stat.S_ISREG(found.st_mode) or found.st_uid != 0:
            why = f"is not a regular file of root's: {mode}, uid {found.st_uid}"
        elif found.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
            why = f"is writable by its group or others: {mode}"
        elif not found.st_mode & stat.S_IROTH or not os.access(CLEAN_GITCONFIG, os.R_OK):
            why = f"is not readable by the service user: {mode}"
        elif not stat.S_ISDIR(held.st_mode) or held.st_uid != 0 or held.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
            why = (f"is in {parent}, which is not a directory of root's that only root can write: "
                   f"{stat.filemode(held.st_mode)}, uid {held.st_uid}")
        else:
            why = None
    except OSError as e:
        why = f"cannot be read: {e}"
    if why is not None:
        raise UncleanEnvironment(f"{CLEAN_GITCONFIG}, the git config with RT-150's URL rewrites, {why}")


def _spawn_env(keep_env: str | None) -> dict[str, str] | None:
    """The environment of a process the service starts: _clean_env(), once
    its HOME is made (or found) empty and its git config is root's file,
    unless keep_env says why the process keeps the service's own, with
    SYSTEM_PATH as its PATH: Python finds the program to start on the PATH of
    the environment it is given, and git and sudo find theirs on it too, so
    none resolves through the shared repo's Tools/autotest, first on the
    service's PATH. Git on the shared repo keeps it, starts only on the same git
    config check, and reads that file as its system config
    (GIT_CONFIG_SYSTEM; the image has no /etc/gitconfig for it to replace,
    and GIT_CONFIG_NOSYSTEM is dropped). Every git it starts inherits that,
    submodule recursion at any depth included: git-submodule clears only the
    variables `git rev-parse --local-env-vars` lists, and GIT_CONFIG_SYSTEM
    is not one of them, as GIT_CONFIG_COUNT is. So RT-150's URL rewrites do
    not hang on the include in the service user's ~/.gitconfig. The
    service's environment has no GIT_CONFIG_* variable of its own."""
    if keep_env == SHARED_REPO_GIT:
        _check_clean_gitconfig()
        env = {name: value for name, value in os.environ.items() if name != "GIT_CONFIG_NOSYSTEM"}
        return dict(env, PATH=SYSTEM_PATH, GIT_CONFIG_SYSTEM=CLEAN_GITCONFIG)
    if keep_env:
        return dict(os.environ, PATH=SYSTEM_PATH)
    _make_clean_home()
    _check_clean_gitconfig()
    return _clean_env()


async def run_cmd(cmd: list[str], cwd: str | Path | None = None,
                  timeout: int = 300, log_cb=None,
                  preexec_fn=None, keep_env: str | None = None) -> tuple[int, str]:
    # keep_env: why cmd keeps the service's environment; without it, cmd runs in _clean_env()
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
        cwd=cwd,
        preexec_fn=preexec_fn,
        env=_spawn_env(keep_env),
    )
    try:
        if log_cb:
            # Stream output line-by-line to the callback
            chunks = []
            async def read_stream():
                while True:
                    line = await proc.stdout.readline()
                    if not line:
                        break
                    text = line.decode(errors="replace")
                    chunks.append(text)
                    log_cb(text)
            await asyncio.wait_for(read_stream(), timeout=timeout)
            await proc.wait()
            return proc.returncode, "".join(chunks)
        else:
            stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
            return proc.returncode, stdout.decode(errors="replace")
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        return -1, "Command timed out"


async def ensure_repo(log_cb=None):
    if not (ARDUPILOT_DIR / "waf").exists():
        # Clean up incomplete clone if present
        if ARDUPILOT_DIR.exists():
            logger.info("Removing incomplete clone...")
            shutil.rmtree(ARDUPILOT_DIR, ignore_errors=True)
        logger.info("Cloning ardupilot repository...")
        if log_cb:
            log_cb("Cloning ardupilot repository (first run)...\n")
        rc, out = await run_cmd(
            ["git", "clone", "--progress", "--recurse-submodules",
             "https://github.com/ArduPilot/ardupilot.git", str(ARDUPILOT_DIR)],
            timeout=600, log_cb=log_cb, keep_env=SHARED_REPO_GIT,
        )
        if rc != 0:
            raise RuntimeError(f"Failed to clone: {out}")
        logger.info("Clone complete")
        if log_cb:
            log_cb("Clone complete\n")

    # Ensure submodules are initialized in the main repo (golden copy for templates)
    if not (ARDUPILOT_DIR / "modules" / "mavlink" / ".git").exists():
        logger.info("Initializing submodules in base repo...")
        if log_cb:
            log_cb("Initializing submodules in base repo...\n")
        cpu_count = os.cpu_count() or 4
        rc, out = await run_cmd(
            ["git", "submodule", "update", "--init", "--recursive",
             "--depth", "1", f"--jobs={cpu_count}"],
            cwd=ARDUPILOT_DIR, timeout=600, log_cb=log_cb, keep_env=SHARED_REPO_GIT,
        )
        if rc != 0:
            logger.warning(f"Submodule init issue: {out}")

    WORKTREES_DIR.mkdir(parents=True, exist_ok=True)
    TEMPLATES_DIR.mkdir(parents=True, exist_ok=True)
    BUILD_TEMPLATES_DIR.mkdir(parents=True, exist_ok=True)


async def commit_is_local(commit_or_ref: str, remote_name: str) -> tuple[bool, str | None]:
    """Check if a commit is already available locally. Returns (found, sha)."""
    # Try as full SHA or tag
    rc, out = await run_cmd(
        ["git", "cat-file", "-t", commit_or_ref],
        cwd=ARDUPILOT_DIR, keep_env=SHARED_REPO_GIT,
    )
    if rc == 0:
        rc2, sha = await run_cmd(
            ["git", "rev-parse", "--verify", f"{commit_or_ref}^{{commit}}"],
            cwd=ARDUPILOT_DIR, keep_env=SHARED_REPO_GIT,
        )
        if rc2 == 0:
            return True, sha.strip()

    # Try as remote/branch (works for both "master" and "feature/foo")
    if len(commit_or_ref) < 40:
        rc, out = await run_cmd(
            ["git", "rev-parse", "--verify", f"refs/remotes/{remote_name}/{commit_or_ref}"],
            cwd=ARDUPILOT_DIR, keep_env=SHARED_REPO_GIT,
        )
        if rc == 0:
            return True, out.strip()

    return False, None


async def fetch_remote(remote_name: str, remote_url: str | None = None, ref: str | None = None) -> str:
    """Fetch from a remote, optionally adding/updating the URL first."""
    await ensure_repo()
    output_lines = []

    if remote_url:
        rc, out = await run_cmd(
            ["git", "remote", "get-url", remote_name], cwd=ARDUPILOT_DIR, keep_env=SHARED_REPO_GIT
        )
        if rc != 0:
            rc, out = await run_cmd(
                ["git", "remote", "add", remote_name, remote_url],
                cwd=ARDUPILOT_DIR, keep_env=SHARED_REPO_GIT,
            )
            output_lines.append(f"Added remote {remote_name}: {remote_url}")
        else:
            current_url = out.strip()
            if current_url != remote_url:
                await run_cmd(
                    ["git", "remote", "set-url", remote_name, remote_url],
                    cwd=ARDUPILOT_DIR, keep_env=SHARED_REPO_GIT,
                )
                output_lines.append(
                    f"Updated remote {remote_name}: {current_url} -> {remote_url}"
                )

    fetch_cmd = ["git", "fetch", remote_name, "--prune", "--force", "--tags",
                 "--no-recurse-submodules"]
    if ref and len(ref) < 40:
        # Explicitly fetch the target branch to ensure we get latest commits
        fetch_cmd.append(f"+refs/heads/{ref}:refs/remotes/{remote_name}/{ref}")

    # Cross-process file lock to coordinate with custombuild-builder
    lock_path = ARDUPILOT_DIR / ".fetch.lock"
    loop = asyncio.get_event_loop()

    def _locked_fetch():
        with open(lock_path, "w", encoding="utf-8") as lf:
            fcntl.flock(lf, fcntl.LOCK_EX)
            try:
                result = subprocess.run(
                    fetch_cmd, cwd=ARDUPILOT_DIR,
                    capture_output=True, timeout=300, env=_spawn_env(SHARED_REPO_GIT),
                )
                return result.returncode, (result.stdout + result.stderr).decode(errors="replace")
            finally:
                fcntl.flock(lf, fcntl.LOCK_UN)

    rc, out = await loop.run_in_executor(None, _locked_fetch)
    output_lines.append(f"Fetch {remote_name}: {'OK' if rc == 0 else 'FAILED'}")
    if rc != 0:
        output_lines.append(out)

    return "\n".join(output_lines)


async def resolve_ref(remote_name: str, ref: str) -> str:
    """Resolve a ref to a commit SHA in the main repo."""
    if len(ref) < 40:
        rc, out = await run_cmd(
            ["git", "rev-parse", "--verify", f"{remote_name}/{ref}"],
            cwd=ARDUPILOT_DIR, keep_env=SHARED_REPO_GIT,
        )
        if rc == 0:
            return out.strip()

    rc, out = await run_cmd(
        ["git", "rev-parse", "--verify", f"{ref}^{{commit}}"],
        cwd=ARDUPILOT_DIR, keep_env=SHARED_REPO_GIT,
    )
    if rc == 0:
        return out.strip()

    return ref


async def get_or_create_template(commit: str, log_cb=None) -> Path:
    """
    Get a cached template worktree for a commit, or create one.
    Templates are git worktrees with submodules initialized — ready to copy.
    Must be called under per-commit lock from _template_locks.
    """
    # Double-check cache (another task with same commit may have finished first)
    async with _template_cache_guard:
        if commit in template_cache:
            entry = template_cache[commit]
            if entry["path"].exists():
                entry["last_used"] = time.time()
                logger.info(f"Template cache HIT for {commit[:12]}")
                return entry["path"]
            else:
                del template_cache[commit]

    logger.info(f"Template cache MISS for {commit[:12]}, creating...")
    if log_cb:
        log_cb(f"Creating source template for {commit[:12]}...\n")

    # Evict oldest if at capacity
    evict_entry = None
    async with _template_cache_guard:
        if len(template_cache) >= MAX_CACHED_TEMPLATES:
            oldest_key = min(template_cache, key=lambda k: template_cache[k]["last_used"])
            evict_entry = template_cache.pop(oldest_key)
            logger.info(f"Evicting template {oldest_key[:12]}")
    if evict_entry:
        await run_cmd(
            ["git", "worktree", "unlock", str(evict_entry["path"])],
            cwd=ARDUPILOT_DIR, timeout=10,
        )
        rc, _ = await run_cmd(
            ["git", "worktree", "remove", "--force", str(evict_entry["path"])],
            cwd=ARDUPILOT_DIR, timeout=60,
        )
        if rc != 0:
            loop = asyncio.get_event_loop()
            await loop.run_in_executor(None, shutil.rmtree, evict_entry["path"], True)
        await run_cmd(["git", "worktree", "prune"], cwd=ARDUPILOT_DIR)

    # Create template worktree
    tpl_path = TEMPLATES_DIR / f"tpl-{commit[:12]}"
    if tpl_path.exists():
        loop = asyncio.get_event_loop()
        await loop.run_in_executor(None, shutil.rmtree, tpl_path, True)

    # Unlock any stale lock and prune missing worktrees before creating
    await run_cmd(
        ["git", "worktree", "unlock", str(tpl_path)],
        cwd=ARDUPILOT_DIR, timeout=10,
    )
    await run_cmd(["git", "worktree", "prune"], cwd=ARDUPILOT_DIR, timeout=30)

    if log_cb:
        log_cb(f"  Creating worktree at {tpl_path.name}...\n")
    rc, out = await run_cmd(
        ["git", "worktree", "add", "--force", "--detach", str(tpl_path), commit],
        cwd=ARDUPILOT_DIR, timeout=120, log_cb=log_cb,
    )
    if rc != 0:
        raise RuntimeError(f"Failed to create template worktree: {out}")

    # Fast submodule init: copy git module stores from main repo, then checkout.
    # This avoids all network fetches — purely local filesystem operations.
    # On btrfs (Docker vDisk), --reflink=auto makes the copy near-instant (COW).
    main_modules = ARDUPILOT_DIR / ".git" / "modules"
    if main_modules.exists():
        if log_cb:
            log_cb(f"  Copying submodule objects from base repo (local)...\n")
        # Worktree .git is a file pointing to the main repo's worktrees dir;
        # we need the actual git dir for this worktree
        tpl_gitdir = tpl_path / ".git"
        if tpl_gitdir.is_file():
            # Read the gitdir path from the worktree .git file
            gitdir_content = tpl_gitdir.read_text(encoding="utf-8").strip()
            if gitdir_content.startswith("gitdir: "):
                actual_gitdir = Path(gitdir_content[8:])
                if not actual_gitdir.is_absolute():
                    actual_gitdir = (tpl_path / actual_gitdir).resolve()
            else:
                actual_gitdir = tpl_gitdir
        else:
            actual_gitdir = tpl_gitdir

        modules_dest = actual_gitdir / "modules"
        rc, out = await run_cmd(
            ["cp", "-a", "--reflink=auto", str(main_modules), str(modules_dest)],
            timeout=120, log_cb=log_cb,
        )
        if rc != 0:
            logger.warning(f"Failed to copy modules, falling back to remote fetch: {out}")

        if log_cb:
            log_cb(f"  Initializing submodule working trees...\n")
        rc, out = await run_cmd(
            ["git", "submodule", "update", "--init", "--recursive"],
            cwd=tpl_path, timeout=300, log_cb=log_cb,
        )
    else:
        # Fallback: no cached modules, fetch from remote
        cpu_count = os.cpu_count() or 4
        if log_cb:
            log_cb(f"  Submodule update from remote ({cpu_count} jobs)...\n")
        rc, out = await run_cmd(
            ["git", "submodule", "update", "--init", "--recursive",
             "--depth", "1", f"--jobs={cpu_count}"],
            cwd=tpl_path, timeout=300, log_cb=log_cb,
        )
    if rc != 0:
        logger.warning(f"Submodule update issue for template {commit[:12]}: {out}")

    # Lock the template so it's not accidentally pruned
    await run_cmd(
        ["git", "worktree", "lock", str(tpl_path)],
        cwd=ARDUPILOT_DIR, timeout=10,
    )

    async with _template_cache_guard:
        template_cache[commit] = {"path": tpl_path, "last_used": time.time()}
    logger.info(f"Template created for {commit[:12]} at {tpl_path}")
    return tpl_path


async def overlay_mount(lower: Path, dest: Path) -> Path:
    """
    Create an overlayfs mount over a read-only template.
    Instant regardless of template size — only modified files are written.
    Returns the mount point (dest).
    """
    upper = dest.parent / f".upper_{dest.name}"
    work = dest.parent / f".work_{dest.name}"
    upper.mkdir(parents=True, exist_ok=True)
    work.mkdir(parents=True, exist_ok=True)
    dest.mkdir(parents=True, exist_ok=True)

    rc, out = await run_cmd(
        ["sudo", "mount", "-t", "overlay", "overlay",
         "-o", f"lowerdir={lower},upperdir={upper},workdir={work}",
         str(dest)],
        timeout=10, keep_env=SUDO_MOUNT,
    )
    if rc != 0:
        # Fallback to cp if overlay not available
        logger.warning(f"Overlay mount failed ({out.strip()}), falling back to cp")
        shutil.rmtree(upper, ignore_errors=True)
        shutil.rmtree(work, ignore_errors=True)
        shutil.rmtree(dest, ignore_errors=True)
        rc, out = await run_cmd(
            ["cp", "-a", "--reflink=auto", str(lower), str(dest)],
            timeout=300,
        )
        if rc != 0:
            raise RuntimeError(f"Failed to copy {lower} -> {dest}: {out}")
    return dest


async def create_test_copy(test_id: str, template_path: Path) -> Path:
    """Overlay mount from build template — instant, writes only diffs."""
    dest = WORKTREES_DIR / test_id
    return await overlay_mount(template_path, dest)


def _clear_overlay_work(test_id: str):
    """C6: overlayfs makes the work/ inside the overlay's work dir owned by
    root with mode 0, so rmtree cannot enter it and the whole .work_<id>
    leaked. The service may still rmdir it, as the owner of .work_<id>, once
    it is empty. It is not empty after a test deleted files of the template
    (waf's build does): the kernel leaves its shared whiteout (#<hex>) there.
    The kernel clears work/ whenever an overlay is mounted on that work dir,
    so mount and unmount one first, through the service's existing sudo
    grant. Never while the test's copy is still mounted."""
    copy_path = WORKTREES_DIR / test_id
    upper = WORKTREES_DIR / f".upper_{test_id}"
    inner = WORKTREES_DIR / f".work_{test_id}" / "work"
    if not os.path.lexists(inner) or os.path.ismount(copy_path):
        return
    try:
        os.rmdir(inner)
        return
    except OSError:
        pass
    # a work dir leaked by an earlier clean-up has lost its copy and upper dir
    copy_path.mkdir(exist_ok=True)
    upper.mkdir(exist_ok=True)
    mount = subprocess.run(
        ["sudo", "mount", "-t", "overlay", "overlay",
         "-o", f"lowerdir={copy_path},upperdir={upper},workdir={inner.parent}", str(copy_path)],
        capture_output=True, timeout=10, env=_spawn_env(SUDO_MOUNT))
    if mount.returncode == 0:
        subprocess.run(["sudo", "umount", str(copy_path)], capture_output=True, timeout=10,
                       env=_spawn_env(SUDO_MOUNT))
    try:
        os.rmdir(inner)
    except OSError as e:
        logger.warning(f"Cannot remove {inner}: {e}")


def cleanup_test_copy(test_id: str):
    """Unmount overlay (if mounted) and remove the test copy, its overlay's
    upper dir and its work dir."""
    copy_path = WORKTREES_DIR / test_id
    upper = WORKTREES_DIR / f".upper_{test_id}"
    work = WORKTREES_DIR / f".work_{test_id}"

    # Unmount overlay first (ignore error if it was a plain copy)
    subprocess.run(["sudo", "umount", str(copy_path)],
                   capture_output=True, timeout=10, env=_spawn_env(SUDO_MOUNT))
    _clear_overlay_work(test_id)

    for p in (copy_path, upper, work):
        if p.exists():
            shutil.rmtree(p, ignore_errors=True)


# --- Build cache ---

# Test-suite and alias vehicles build another vehicle's binary — map them to
# the vehicle whose waf build command actually exists. Justified by the
# ArduPilot tree's Tools/autotest/autotest.py __bin_names table (QuadPlane and
# PlaneTests* -> arduplane, CopterTests* -> arducopter, Helicopter ->
# arducopter-heli, BalanceBot/Sailboat -> ardurover, Tracker -> antennatracker)
# and the wscript vehicle build commands (antennatracker, blimp, copter, heli,
# plane, rover, sub). Plain vehicles are deliberately absent: build_target()
# must be identity for them so existing cache keys (which embed the vehicle
# string) keep hitting. Unknown names fall through unchanged.
_VEHICLE_BUILD_TARGETS = {
    "QuadPlane": "Plane",
    "PlaneTests1a": "Plane",
    "PlaneTests1b": "Plane",
    "PlaneTests1c": "Plane",
    "CopterTests1a": "Copter",
    "CopterTests1b": "Copter",
    "CopterTests1c": "Copter",
    "CopterTests1d": "Copter",
    "CopterTests1e": "Copter",
    "CopterTests2a": "Copter",
    "CopterTests2b": "Copter",
    "Helicopter": "Heli",
    "BalanceBot": "Rover",
    "Sailboat": "Rover",
    "Tracker": "AntennaTracker",
}


def build_target(vehicle: str) -> str:
    """Canonical build vehicle for a submitted test vehicle; `.lower()` of the
    result is the waf build command. Suite/alias vehicles resolve to the plain
    vehicle so they share its cached build; everything else passes through."""
    return _VEHICLE_BUILD_TARGETS.get(vehicle, vehicle)


def _submodule_updates_off(template: Path) -> bool:
    """Whether the build template was configured with --no-submodule-update
    (its build/c4che says so); False when it cannot tell, however reading it
    fails (not UTF-8 included), so that the template is dropped."""
    try:
        cache = (template / "build" / "c4che" / "sitl_cache.py").read_text(encoding="utf-8")
    except Exception:
        return False
    return re.search(r"^SUBMODULE_UPDATE = False$", cache, re.M) is not None


def _configured_clean(template: Path) -> bool:
    """Whether the build template's configure ran in _clean_env() (waf's lock
    file records its environment); False when it cannot tell, however reading
    or evaluating the record fails (not UTF-8, or a TypeError for {[]: 1}), so
    that the template is dropped."""
    try:
        found = re.search(r"^environ = (.*)$", (template / WAF_LOCK).read_text(encoding="utf-8"), re.M)
        return found is not None and ast.literal_eval(found.group(1)) == _clean_env()
    except Exception:
        return False


def build_cache_key(commit: str, vehicle: str,
                    waf_configure_args: list[str],
                    waf_build_args: list[str]) -> str:
    """Deterministic cache key for a build configuration. Keyed on the
    canonical build target so e.g. QuadPlane shares Plane's cached build."""
    import hashlib
    raw = f"{commit}:{build_target(vehicle)}:{sorted(waf_configure_args)}:{sorted(waf_build_args)}"
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


async def get_or_create_build_template(
    commit: str, vehicle: str,
    waf_configure_args: list[str], waf_build_args: list[str],
    source_template: Path, log_cb=None,
) -> Path:
    """
    Get a cached pre-built template, or build one from the source template.
    Must be called under per-key lock from _build_key_locks.
    """
    key = build_cache_key(commit, vehicle, waf_configure_args, waf_build_args)

    # Check if this build previously failed (don't retry broken builds)
    if key in _build_failures:
        err = _build_failures[key]
        if log_cb:
            log_cb(f"Build previously failed ({key[:8]}), skipping retry\n")
        raise RuntimeError(f"Build previously failed: {err}")

    # Double-check cache (another task with same key may have finished first)
    async with _build_cache_guard:
        if key in build_cache and build_cache[key]["path"].exists():
            build_cache[key]["last_used"] = time.time()
            if log_cb:
                log_cb(f"Build cache HIT ({key[:8]}): {vehicle} already built for {commit[:12]}\n")
            logger.info(f"Build cache HIT: {key[:8]}")
            return build_cache[key]["path"]

    if log_cb:
        log_cb(f"Build cache MISS ({key[:8]}): building {vehicle} for {commit[:12]}...\n")
    logger.info(f"Build cache MISS: {key[:8]}, building...")

    # Evict oldest if at capacity
    evict_path = None
    async with _build_cache_guard:
        if len(build_cache) >= MAX_CACHED_BUILDS:
            oldest_key = min(build_cache, key=lambda k: build_cache[k]["last_used"])
            oldest = build_cache.pop(oldest_key)
            evict_path = oldest["path"]
            logger.info(f"Evicted build template {oldest_key[:8]}")
    if evict_path and evict_path.exists():
        loop = asyncio.get_event_loop()
        await loop.run_in_executor(None, shutil.rmtree, evict_path, True)

    # Copy source template to build template dir
    target = build_target(vehicle).lower()
    bld_path = BUILD_TEMPLATES_DIR / f"bld-{key}-{target}"
    if bld_path.exists():
        loop = asyncio.get_event_loop()
        await loop.run_in_executor(None, shutil.rmtree, bld_path, True)

    if log_cb:
        log_cb(f"Copying source template to build dir...\n")
    rc, out = await run_cmd(
        ["cp", "-a", "--reflink=auto", str(source_template), str(bld_path)],
        timeout=300,
    )
    if rc != 0:
        raise RuntimeError(f"Failed to copy source template: {out}")

    # Configure. R3: without submodule updates, as every submodule is
    # already checked out (get_or_create_template): with them, every waf
    # build in a test's copy runs waf's git_submodule tasks, git submodule
    # status (and update) on the git metadata all copies of the commit share
    configure_cmd = ["python3", "./waf", "configure", "--board", "sitl", "--no-submodule-update"]
    configure_cmd.extend(waf_configure_args)
    if log_cb:
        log_cb(f"=== Configure: {' '.join(configure_cmd)} ===\n")

    rc, out = await run_cmd(configure_cmd, cwd=bld_path, timeout=120,
                            log_cb=log_cb)
    if rc != 0:
        loop = asyncio.get_event_loop()
        await loop.run_in_executor(None, shutil.rmtree, bld_path, True)
        err_msg = out[-500:]
        _build_failures[key] = err_msg
        raise RuntimeError(f"Build configure failed: {err_msg}")

    # Build
    # RT-98: leave one core for the API/web (affinity + one fewer job)
    cpu_count = max(1, (os.cpu_count() or 4) - 1)
    build_cmd = ["python3", "./waf", target, f"-j{cpu_count}"]
    build_cmd.extend(waf_build_args)
    if log_cb:
        log_cb(f"=== Build: {' '.join(build_cmd)} ===\n")

    rc, out = await run_cmd(build_cmd, cwd=bld_path, timeout=600,
                            log_cb=log_cb, preexec_fn=_worker_cpu_affinity)
    if rc != 0:
        loop = asyncio.get_event_loop()
        await loop.run_in_executor(None, shutil.rmtree, bld_path, True)
        err_msg = out[-500:]
        _build_failures[key] = err_msg
        raise RuntimeError(f"Build failed: {err_msg}")

    # Precompile Python bytecode into the build template so every test
    # overlay reads .pyc from the lower layer instead of racing to write
    # fresh .pyc files into its own upperdir. The jitter from concurrent
    # pyc rewrites ("import Tools.autotest.vehicle_test_suite" first touch
    # in 8 parallel overlays) was adding hundreds of ms of wall-clock skew
    # to the autotest startup path, which fed straight into MAVLink
    # pacing during EKF convergence windows. Compilation failures are
    # logged but non-fatal — absent .pyc just reverts to the previous
    # run-to-run jitter.
    if log_cb:
        log_cb("=== Precompiling Tools/autotest .pyc ===\n")
    await run_cmd(
        ["python3", "-m", "compileall", "-q", "-j", "4",
         "Tools/autotest", "libraries/AP_HAL_SITL"],
        cwd=bld_path, timeout=60, log_cb=log_cb,
    )

    async with _build_cache_guard:
        build_cache[key] = {"path": bld_path, "last_used": time.time()}
    if log_cb:
        log_cb(f"Build template cached: {bld_path}\n\n")
    logger.info(f"Build template created: {key[:8]} at {bld_path}")
    return bld_path


# --- Test runner ---

def _append_file(path: Path, content: str):
    with open(path, "a", encoding="utf-8") as f:
        f.write(content)


async def flush_log(test_info: dict):
    """Append only new log content to disk (O(n) total instead of O(n^2))."""
    log_path = RESULTS_DIR / test_info["test_id"] / "test.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)

    current_log = test_info["log"]
    flushed = test_info.get("_log_flushed_len", 0)

    if len(current_log) > flushed:
        new_content = current_log[flushed:]
        loop = asyncio.get_event_loop()
        await loop.run_in_executor(None, _append_file, log_path, new_content)
        test_info["_log_flushed_len"] = len(current_log)

    # Metadata is small — full rewrite is fine
    loop = asyncio.get_event_loop()
    await loop.run_in_executor(None, save_test_metadata, test_info)


def collect_artifacts(test_id: str, wt_path: Path, test_buildlogs: Path):
    """Copy all build artifacts to the persistent results directory."""
    dest = RESULTS_DIR / test_id
    dest.mkdir(parents=True, exist_ok=True)

    # 1. Autotest buildlogs (tlogs, output files, badge, index.html)
    if test_buildlogs.exists():
        for item in test_buildlogs.iterdir():
            try:
                target = dest / item.name
                if item.is_dir():
                    shutil.copytree(item, target, dirs_exist_ok=True)
                else:
                    shutil.copy2(item, target)
            except Exception as e:
                logger.warning(f"Failed to copy {item}: {e}")

    # 2. SITL dataflash logs (BIN files)
    sitl_logs = wt_path / "logs"
    if sitl_logs.exists():
        logs_dest = dest / "dataflash"
        logs_dest.mkdir(exist_ok=True)
        for item in sitl_logs.iterdir():
            try:
                shutil.copy2(item, logs_dest / item.name)
            except Exception as e:
                logger.warning(f"Failed to copy dataflash {item}: {e}")

    # 3. Symlink to web-visible buildlogs directory for /results/ page
    if BUILDLOGS_DIR.exists():
        web_dest = BUILDLOGS_DIR / f"autotest_{test_id}"
        try:
            if web_dest.is_symlink() or web_dest.exists():
                if web_dest.is_symlink():
                    web_dest.unlink()
                else:
                    shutil.rmtree(web_dest)
            web_dest.symlink_to(dest)
        except Exception as e:
            logger.warning(f"Failed to copy to buildlogs: {e}")

    logger.info(f"Artifacts collected for {test_id}: {[f.name for f in dest.iterdir()]}")


async def run_test_async(test_id: str, vehicle: str, test_target: str,
                         remote: str, ref: str,
                         waf_configure_args: list[str],
                         waf_build_args: list[str],
                         commit: str | None = None):
    test_info = tests[test_id]
    _set_state(test_info, "UPDATING")

    wt_path = None
    # Each test gets its own buildlogs dir so concurrent tests don't clobber each other
    test_buildlogs = WORKTREES_DIR / f"buildlogs_{test_id}"
    test_buildlogs.mkdir(parents=True, exist_ok=True)
    test_env = {
        **os.environ,
        "BUILDLOGS": str(test_buildlogs),
        "PYTHONIOENCODING": "utf-8",
        "LANG": os.environ.get("LANG", "C.UTF-8"),
        "LC_ALL": os.environ.get("LC_ALL", "C.UTF-8"),
        # Pin Python hash randomization seed so dict/set iteration order is
        # identical run-to-run. Without this, the autotest framework's
        # set_parameters() submission order, MAVProxy module load order, and
        # statustext dedup hashes can vary between batches and produce
        # different message timing — a real source of batch flakiness.
        "PYTHONHASHSEED": "0",
        # WP8 hostile fix: the test's Python starts in the service user's HOME,
        # so it would run that user's site-packages (.pth files, usercustomize)
        # before autotest.py re-execs under harness_env
        "PYTHONNOUSERSITE": "1",
    }

    pinned_commit = commit  # --commit flag from client (None if not pinned)

    try:
        test_info["log"] = f"=== Preparing source for {remote}/{ref}"
        if pinned_commit:
            test_info["log"] += f" (pinned: {pinned_commit[:12]})"
        test_info["log"] += " ===\n"
        await flush_log(test_info)

        def source_log(msg):
            test_info["log"] += msg

        await ensure_repo(log_cb=source_log)

        # Phase 1: Resolve commit — local checks are lock-free, only fetch serializes
        async def source_is_local() -> tuple[bool, str | None]:
            """Ref is usable locally. With a pinned commit the commit itself
            must be present too — a stale remote-tracking ref can resolve to
            an old tip while the pinned commit is still unfetched."""
            found, resolved = await commit_is_local(ref, remote)
            if found and pinned_commit:
                pin_found, _ = await commit_is_local(pinned_commit, remote)
                if not pin_found:
                    return False, resolved
            return found, resolved

        found, resolved = await source_is_local()
        if not found or not resolved:
            async with _fetch_lock:
                # Re-check after acquiring lock (another test may have fetched)
                found, resolved = await source_is_local()
                if not found or not resolved:
                    if pinned_commit:
                        test_info["log"] += f"Ref or pinned commit not local, fetching {remote}...\n"
                    else:
                        test_info["log"] += f"Ref not local, fetching {remote}...\n"
                    await flush_log(test_info)
                    fetch_out = await fetch_remote(remote, ref=ref)
                    test_info["log"] += fetch_out + "\n"
                    found, resolved = True, None  # fetched, now resolve below
                else:
                    test_info["log"] += f"Ref local ({resolved[:12]})\n"
        else:
            test_info["log"] += f"Ref local ({resolved[:12]})\n"

        if pinned_commit:
            commit = pinned_commit
            test_info["log"] += f"Using pinned commit: {commit}\n"
        elif resolved:
            commit = resolved
            test_info["log"] += f"Resolved to: {commit}\n"
        else:
            commit = await resolve_ref(remote, ref)
            test_info["log"] += f"Resolved to: {commit}\n"

        # Phase 2: Get or create template (per-commit lock)
        template_path = None
        async with _template_cache_guard:
            if commit in template_cache and template_cache[commit]["path"].exists():
                template_cache[commit]["last_used"] = time.time()
                template_path = template_cache[commit]["path"]
                test_info["log"] += f"Template cache HIT: {commit[:12]}\n"

        if template_path is None:
            # Get per-commit lock (independent commits build templates in parallel)
            async with _template_cache_guard:
                if commit not in _template_locks:
                    _template_locks[commit] = asyncio.Lock()
                commit_lock = _template_locks[commit]

            async with commit_lock:
                # Double-check after acquiring per-commit lock
                async with _template_cache_guard:
                    if commit in template_cache and template_cache[commit]["path"].exists():
                        template_cache[commit]["last_used"] = time.time()
                        template_path = template_cache[commit]["path"]
                        test_info["log"] += f"Template appeared while waiting (cache HIT)\n"
                if template_path is None:
                    template_path = await get_or_create_template(commit, log_cb=source_log)

        test_info["log"] += f"Template: {template_path}\n"
        await flush_log(test_info)

        # Get or create pre-built template (per-key lock: different builds run in parallel)
        _set_state(test_info, "BUILDING")
        def build_log(msg):
            test_info["log"] += msg

        bld_key = build_cache_key(commit, vehicle, waf_configure_args, waf_build_args)
        build_tpl = None

        # Fast path: check cache under short guard
        async with _build_cache_guard:
            if bld_key in build_cache and build_cache[bld_key]["path"].exists():
                build_cache[bld_key]["last_used"] = time.time()
                build_tpl = build_cache[bld_key]["path"]
                build_log(f"Build cache HIT ({bld_key[:8]}): {vehicle} already built for {commit[:12]}\n")

        if build_tpl is None:
            # Get or create per-key lock (only same build config serializes)
            async with _build_cache_guard:
                if bld_key not in _build_key_locks:
                    _build_key_locks[bld_key] = asyncio.Lock()
                key_lock = _build_key_locks[bld_key]

            async with key_lock:
                try:
                    build_tpl = await get_or_create_build_template(
                        commit, vehicle, waf_configure_args, waf_build_args,
                        template_path, log_cb=build_log,
                    )
                except RuntimeError as e:
                    _set_state(test_info, "FAILURE")
                    test_info["log"] += f"\nBuild error: {e}\n"
                    test_info["finished_at"] = time.time()
                    await flush_log(test_info)
                    return

        # Fast copy from pre-built template — no git or build ops
        test_info["log"] += f"=== Copying pre-built source for {test_id} ===\n"
        await flush_log(test_info)
        wt_path = await create_test_copy(test_id, build_tpl)
        test_info["worktree"] = str(wt_path)
        test_info["log"] += f"Copy ready: {wt_path}\n\n"
        await flush_log(test_info)

        # Grab a SITL instance slot (each uses unique ports: base + instance*10)
        _set_state(test_info, "QUEUED")
        test_info["log"] += f"\n=== Waiting for SITL instance ({sitl_instance_pool.qsize()}/{SITL_POOL_SIZE} free) ===\n"
        await flush_log(test_info)

        instance_num = await sitl_instance_pool.get()
        proc = None
        try:
            _set_state(test_info, "TESTING")
            test_info["log"] += f"=== SITL instance {instance_num} (ports {5760 + instance_num*10}+) ===\n"
            test_info["log"] += f"=== Running: {test_target} ===\n"
            test_info["log"] += f"=== BUILDLOGS: {test_buildlogs} ===\n"
            test_info["log"] += "=" * 60 + "\n"
            await flush_log(test_info)

            # Port isolation for concurrent SITL instances.
            # SITL -I N offsets ALL ports by N*10: base_port, serial ports,
            # RC input, etc. We must also patch the autotest framework so
            # it connects to the same offset ports.
            port_offset = instance_num * 10

            # 1. Shim SITL binaries to inject -I <instance>
            bin_dir = wt_path / "build" / "sitl" / "bin"
            if bin_dir.exists():
                for binary in bin_dir.iterdir():
                    if binary.is_file() and binary.stat().st_mode & 0o111:
                        real = binary.with_suffix(".real")
                        if not real.exists():
                            binary.rename(real)
                            binary.write_text(
                                f"#!/bin/bash\nexec {real} -I {instance_num} \"$@\"\n",
                                encoding="utf-8",
                            )
                            binary.chmod(0o755)

            # 2. Patch vehicle_test_suite.py — all port methods
            vts_path = wt_path / "Tools" / "autotest" / "vehicle_test_suite.py"
            if vts_path.exists():
                vts = vts_path.read_text(encoding="utf-8")
                # adjust_ardupilot_port: used for MAVLink ports (5760, 5762, 5763)
                vts = vts.replace(
                    "def adjust_ardupilot_port(self, port):\n"
                    "        '''adjust port in case we do not wish to use the default range (5760 and 5501 etc)'''\n"
                    "        return port",
                    "def adjust_ardupilot_port(self, port):\n"
                    "        '''adjust port in case we do not wish to use the default range (5760 and 5501 etc)'''\n"
                    f"        return port + {port_offset}",
                )
                # sitl_rcin_port: RC input port (5501)
                vts = vts.replace(
                    "def sitl_rcin_port(self, offset=0):\n"
                    "        if offset > 2:\n"
                    "            raise ValueError(\"offset too large\")\n"
                    "        return 5501 + offset",
                    "def sitl_rcin_port(self, offset=0):\n"
                    "        if offset > 2:\n"
                    "            raise ValueError(\"offset too large\")\n"
                    f"        return {5501 + port_offset} + offset",
                )
                # spare_network_port: auxiliary ports (8000+)
                vts = vts.replace(
                    "def spare_network_port(self, offset=0):\n"
                    "        '''returns a network port which should be able to be bound'''\n"
                    "        if offset > 2:\n"
                    "            raise ValueError(\"offset too large\")\n"
                    "        return 8000 + offset",
                    "def spare_network_port(self, offset=0):\n"
                    "        '''returns a network port which should be able to be bound'''\n"
                    "        if offset > 2:\n"
                    "            raise ValueError(\"offset too large\")\n"
                    f"        return {8000 + port_offset} + offset",
                )
                vts_path.write_text(vts, encoding="utf-8")

            # 3. Patch util.py — mavproxy default rcin port
            util_path = wt_path / "Tools" / "autotest" / "pysim" / "util.py"
            if util_path.exists():
                util_src = util_path.read_text(encoding="utf-8")
                util_src = util_src.replace(
                    "sitl_rcin_port=5501,",
                    f"sitl_rcin_port={5501 + port_offset},",
                )
                util_path.write_text(util_src, encoding="utf-8")

            run_env = test_env
            # Deterministic mode: disable SITL wall-clock sync and seed
            # RNG so tests produce identical results regardless of CPU
            # load or parallel instance count.
            run_env["SIM_DETERMINISTIC"] = "1"
            run_env["SIM_RNG_SEED"] = "42"
            # Lock-step protocol: SITL pauses physics each frame and
            # blocks on a UDP tick from Python. The Python framework
            # ticks the sim deterministically. This is what lets a
            # potato and a supercomputer produce identical results at
            # 50x parallel — wall-clock has no influence on outcomes.
            # SIM_LOCKSTEP_INSTANCE selects the per-test UDP port
            # (5790 + instance*10) so concurrent tests don't collide.
            run_env["SIM_LOCKSTEP"] = "1"
            run_env["SIM_LOCKSTEP_INSTANCE"] = str(instance_num)

            # WP8a: the test's copy is also at its build template's path;
            # the test's process hands over that namespace on report_child,
            # or reports why it could not start in it
            report, report_child = socket.socketpair(socket.AF_UNIX, socket.SOCK_DGRAM)
            try:
                enter_namespace = _copy_at_template(wt_path, build_tpl, report_child)

                def preexec():
                    _worker_cpu_affinity()
                    enter_namespace()

                # --speedup 100: belt-and-suspenders for branches without
                # the SIM_DETERMINISTIC patch.  High enough that SITL never
                # sleeps between frames.
                try:
                    # the test's own process keeps the service's environment, with its own
                    # variables (test_env): its autotest.py re-execs under harness_env
                    # (Tools/autotest/lockstep/hermetic.py), which replaces it
                    proc = await asyncio.create_subprocess_exec(
                        "python3", "Tools/autotest/autotest.py",
                        "--speedup", "100",
                        test_target,
                        stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.STDOUT,
                        cwd=wt_path,
                        env=run_env,
                        preexec_fn=preexec,
                        start_new_session=True,
                    )
                except subprocess.SubprocessError as e:
                    why, _ = _received(report)
                    raise RuntimeError(f"cannot start the test in its own namespace, with its copy at "
                                       f"{build_tpl}: {why or e}") from e
                # RT-174 (R2): held until the test's last kill
                _, test_info["mnt_ns"] = _received(report)
            finally:
                report_child.close()
                report.close()
            if test_info["mnt_ns"] is None:
                raise RuntimeError("the test's process did not hand over its mount namespace")
            test_info["process"] = proc

            line_count = 0
            while True:
                line = await proc.stdout.readline()
                if not line:
                    break
                test_info["log"] += line.decode(errors="replace")
                line_count += 1
                if line_count % 100 == 0:
                    await flush_log(test_info)

            await proc.wait()
            test_info["process"] = None
        finally:
            # However the test ends, kill its processes before its slot's
            # ports can go to another test
            if proc is not None:
                _kill_test_processes(test_id, proc)
            _release_mnt_ns(test_info)
            # Return instance slot to pool
            sitl_instance_pool.put_nowait(instance_num)

        _set_state(test_info, _state_for_returncode(proc.returncode))
        test_info["log"] += _result_line(proc.returncode)

    except asyncio.CancelledError:
        _set_state(test_info, "CANCELLED")
        test_info["log"] += "\nTest cancelled by user\n"
    except Exception as e:
        _set_state(test_info, "ERROR")
        test_info["log"] += f"\nUnexpected error: {e}\n"
        test_info["log"] += traceback.format_exc() + "\n"
        logger.exception("Test runner error")
    finally:
        test_info["process"] = None
        test_info["finished_at"] = time.time()

        # Final log flush
        await flush_log(test_info)

        # Collect all artifacts then remove the copy — run in executor to avoid
        # blocking event loop on potentially large file I/O
        loop = asyncio.get_event_loop()
        if wt_path:
            await loop.run_in_executor(None, collect_artifacts, test_id, wt_path, test_buildlogs)
            await loop.run_in_executor(None, cleanup_test_copy, test_id)

        # Clean up isolated buildlogs dir
        if test_buildlogs.exists():
            await loop.run_in_executor(None, shutil.rmtree, test_buildlogs, True)


def _extract_error(t: dict) -> str | None:
    """Extract a concise error reason from a failed test's log."""
    if t["state"] not in ("FAILURE", "ERROR"):
        return None
    log = t.get("log", "").strip()
    if not log:
        return None
    for line in reversed(log.splitlines()[-30:]):
        line = line.strip()
        # Build errors
        if line.startswith("Build failed:") or line.startswith("Build previously failed:"):
            return line
        if line.startswith("BUILD FAILED:"):
            return line
        if "Build configure failed:" in line:
            return line
        # Compile errors (extract the first error: line)
        if ": error:" in line:
            return line
        # Autotest exceptions
        if "NotAchievedException" in line or "Exception" in line:
            return line
        if "FAILED" in line and "tests:" in line:
            return line
    return None


def test_summary(t: dict) -> dict:
    summary = {
        "test_id": t["test_id"],
        "batch_id": t.get("batch_id"),
        "vehicle": t["vehicle"],
        "test": t["test"],
        "remote": t["remote"],
        "ref": t["ref"],
        "commit": t.get("commit"),
        "state": t["state"],
        "waf_configure_args": t.get("waf_configure_args", []),
        "waf_build_args": t.get("waf_build_args", []),
        "created_at": t["created_at"],
        "finished_at": t.get("finished_at"),
    }
    error = _extract_error(t)
    if error:
        summary["error"] = error
    return summary


def _error_context(t: dict) -> str:
    """Format error context: test_id, vehicle/target, remote/ref@commit."""
    commit = t.get("commit") or ""
    ref = t.get("ref", "")
    remote = t.get("remote", "")

    # Try to extract resolved commit from log if not in test metadata
    if not commit:
        log = t.get("log", "")
        for line in log.splitlines():
            if line.startswith("Using pinned commit:") or \
               line.startswith("Resolved commit:"):
                commit = line.split(":")[-1].strip()
                break

    ref_str = f"{remote}/{ref}"
    if commit:
        ref_str += f" @ {commit[:12]}"
    return f"{t['test_id']} | {t['vehicle']} | {ref_str}"


# --- Discovery API ---

@app.get("/autotest/api/vehicles")
async def list_test_vehicles():
    """List vehicles available for testing."""
    if not (ARDUPILOT_DIR / "waf").exists():
        return {"vehicles": []}
    rc, out = await run_cmd(
        ["python3", "Tools/autotest/autotest.py", "--list-vehicles-test"],
        cwd=ARDUPILOT_DIR, timeout=30,
    )
    if rc != 0:
        return {"vehicles": []}
    # Output is space-separated on one line
    vehicles = [v.strip() for v in out.strip().split() if v.strip()]
    return {"vehicles": sorted(vehicles)}


# autotest.py's --list-subtests-for-vehicle strips suite suffixes from the
# vehicle name ("PlaneTests1a" -> "Plane") and lists the plain vehicle's whole
# test universe — wrong for suite partitions. Enumerate the exact suite class
# from tester_class_map instead (same class + tests() walk the CLI path uses).
_LIST_SUBTESTS_SNIPPET = """\
import sys
sys.path.insert(0, "Tools/autotest")
import autotest
from vehicle_test_suite import Test
key = "test.%s" % sys.argv[1]
cls = autotest.tester_class_map.get(key)
if cls is None:
    sys.stderr.write("unknown test suite: %s\\n" % key)
    sys.exit(2)
names = []
for subtest in cls("/bin/true", None).tests():
    if not isinstance(subtest, Test):
        subtest = Test(subtest)
    names.append(subtest.name)
print(" ".join(sorted(names)))
"""


async def _get_subtests(vehicle: str) -> list[str]:
    """Get subtest names for a vehicle. Returns empty list on failure."""
    if not (ARDUPILOT_DIR / "waf").exists():
        return []
    rc, out = await run_cmd(
        ["python3", "-c", _LIST_SUBTESTS_SNIPPET, vehicle],
        cwd=ARDUPILOT_DIR, timeout=30,
    )
    if rc != 0:
        return []
    return [n.strip() for n in out.strip().split() if n.strip()]


@app.get("/autotest/api/subtests")
async def list_subtests(vehicle: str = "Plane"):
    """List available subtests for a vehicle."""
    names = await _get_subtests(vehicle)
    if not names:
        return {
            "subtests": [],
            "error": f"could not enumerate subtests for vehicle '{vehicle}'"
                     " (unknown vehicle/suite or repo not ready)",
        }
    return {"subtests": [{"name": n} for n in sorted(names)]}


@app.get("/autotest/api/test-suites")
async def list_test_suites():
    """List top-level test suites (test.Plane, test.Copter, etc.)."""
    if not (ARDUPILOT_DIR / "waf").exists():
        return {"suites": []}
    rc, out = await run_cmd(
        ["python3", "Tools/autotest/autotest.py", "--list"],
        cwd=ARDUPILOT_DIR, timeout=30,
    )
    if rc != 0:
        return {"suites": []}
    suites = [s.strip() for s in out.strip().splitlines() if s.strip().startswith("test.")]
    return {"suites": sorted(suites)}


# --- Test API ---

@app.get("/autotest/api/status")
async def api_status():
    running_states = ("UPDATING", "BUILDING", "TESTING", "QUEUED")
    running = [t for t in tests.values() if t["state"] in running_states]
    return {
        "status": "busy" if running else "idle",
        "running_count": len(running),
        "total_tests": len(tests),
        "repo_exists": (ARDUPILOT_DIR / "waf").exists(),
    }


@app.get("/autotest/api/events")
async def sse_events(request: Request):
    """Server-Sent Events stream for real-time test state changes."""
    q: asyncio.Queue = asyncio.Queue(maxsize=256)
    _sse_clients.append(q)

    async def event_stream():
        try:
            while True:
                if await request.is_disconnected():
                    break
                try:
                    data = await asyncio.wait_for(q.get(), timeout=30)
                    yield f"data: {data}\n\n"
                except asyncio.TimeoutError:
                    # Send keepalive comment to prevent proxy/browser timeout
                    yield ": keepalive\n\n"
        finally:
            _sse_clients.remove(q)

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.get("/autotest/api/metrics")
async def api_metrics():
    running_states = ("UPDATING", "BUILDING", "TESTING", "QUEUED")
    running = [t for t in tests.values() if t["state"] in running_states]
    pending = [t for t in tests.values() if t["state"] == "QUEUED"]
    mem = psutil.virtual_memory()
    load_1m = os.getloadavg()[0]
    return {
        "cpu_percent": psutil.cpu_percent(interval=0),
        "memory_percent": mem.percent,
        "memory_used_gb": round(mem.used / (1024**3), 1),
        "memory_total_gb": round(mem.total / (1024**3), 1),
        "running_tests": len(running),
        "pending_tests": len(pending),
        "load_avg_1m": round(load_1m, 1),
    }


@app.get("/autotest/api/tests/display-items")
async def display_items(limit: int = 20, offset: int = 0):
    """Return tests grouped by batch, paginated by display item count.
    Each batch = 1 item, each standalone test = 1 item."""
    # Group all tests by batch_id
    batches: dict[str, list] = {}
    standalone: list[dict] = []
    for t in tests.values():
        bid = t.get("batch_id")
        if bid:
            batches.setdefault(bid, []).append(t)
        else:
            standalone.append(t)

    # Build display items with created_at for sorting
    items = []
    for bid, batch_tests in batches.items():
        created = min(t["created_at"] for t in batch_tests)
        items.append({"batch_id": bid, "created_at": created, "tests": batch_tests})
    for t in standalone:
        items.append({"batch_id": None, "created_at": t["created_at"], "tests": [t]})

    items.sort(key=lambda x: x["created_at"], reverse=True)
    total = len(items)
    page = items[offset:offset + limit]

    # Serialize tests within each item
    result = []
    for item in page:
        result.append({
            "batch_id": item["batch_id"],
            "created_at": item["created_at"],
            "tests": [test_summary(t) for t in item["tests"]],
        })

    return {"items": result, "total": total, "limit": limit, "offset": offset}


@app.get("/autotest/api/tests")
async def list_tests(limit: int = 100, offset: int = 0, batch_id: str | None = None):
    from fastapi.responses import JSONResponse
    filtered = list(tests.values())
    if batch_id:
        filtered = [t for t in filtered if t.get("batch_id") == batch_id]
    sorted_tests = sorted(filtered, key=lambda t: t["created_at"], reverse=True)
    total = len(sorted_tests)
    page = sorted_tests[offset:offset + limit] if limit > 0 else sorted_tests
    data = [test_summary(t) for t in page]
    resp = JSONResponse(content=data)
    resp.headers["X-Total-Count"] = str(total)
    resp.headers["Access-Control-Expose-Headers"] = "X-Total-Count"
    return resp


@app.post("/autotest/api/tests")
async def submit_test(req: TestRequest):
    test_id = f"{req.vehicle.lower()}-{uuid.uuid4().hex[:8]}"
    batch_id = req.batch_id or None
    test_info = {
        "test_id": test_id,
        "batch_id": batch_id,
        "vehicle": req.vehicle,
        "test": req.test,
        "remote": req.remote,
        "ref": req.ref,
        "commit": req.commit,
        "waf_configure_args": req.waf_configure_args,
        "waf_build_args": req.waf_build_args,
        "state": "PENDING",
        "created_at": time.time(),
        "finished_at": None,
        "log": "",
        "_log_flushed_len": 0,
        "task": None,
        "process": None,
        "worktree": None,
    }
    tests[test_id] = test_info

    task = asyncio.create_task(
        run_test_async(
            test_id, req.vehicle, req.test, req.remote, req.ref,
            req.waf_configure_args, req.waf_build_args,
            commit=req.commit,
        )
    )
    test_info["task"] = task

    return {"test_id": test_id, "batch_id": batch_id, "status": "submitted"}


def _is_suite_target(target: str) -> str | None:
    """If target is a suite like 'test.Plane' or 'test.QuadPlane', return the vehicle name.
    Returns None for specific tests like 'test.Plane.ThrottleFailsafe'."""
    m = re.match(r'^test\.([A-Za-z]+)$', target)
    return m.group(1) if m else None


@app.post("/autotest/api/tests/batch")
async def submit_batch(req: BatchSubmitRequest):
    """Submit multiple tests in a single request. All launch in parallel.
    Suite targets (e.g. 'test.Plane') are expanded into individual subtests."""
    batch_id = req.batch_id or f"batch-{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:8]}"

    # Expand suite targets into individual subtests
    expanded_tests = []
    for target in req.tests:
        suite_vehicle = _is_suite_target(target)
        if suite_vehicle:
            subtests = await _get_subtests(suite_vehicle)
            if subtests:
                expanded_tests.extend(
                    f"test.{suite_vehicle}.{name}" for name in subtests
                )
                logger.info(
                    "Expanded %s into %d subtests", target, len(subtests)
                )
            else:
                # Couldn't expand — pass through as-is
                expanded_tests.append(target)
        else:
            expanded_tests.append(target)

    submitted = []
    for test_target in expanded_tests:
        test_id = f"{req.vehicle.lower()}-{uuid.uuid4().hex[:8]}"
        test_info = {
            "test_id": test_id,
            "batch_id": batch_id,
            "vehicle": req.vehicle,
            "test": test_target,
            "remote": req.remote,
            "ref": req.ref,
            "commit": req.commit,
            "waf_configure_args": req.waf_configure_args,
            "waf_build_args": req.waf_build_args,
            "state": "PENDING",
            "created_at": time.time(),
            "finished_at": None,
            "log": "",
            "_log_flushed_len": 0,
            "task": None,
            "process": None,
            "worktree": None,
        }
        tests[test_id] = test_info
        task = asyncio.create_task(
            run_test_async(
                test_id, req.vehicle, test_target, req.remote, req.ref,
                req.waf_configure_args, req.waf_build_args,
                commit=req.commit,
            )
        )
        test_info["task"] = task
        submitted.append({"test_id": test_id, "test": test_target})

    # Sync remote/vehicle/ref to admin panel (fire-and-forget, skip origin)
    if req.remote != "origin":
        asyncio.create_task(_sync_test_to_admin(req.remote, req.vehicle, req.ref))

    return {
        "batch_id": batch_id,
        "submitted": submitted,
        "count": len(submitted),
    }


async def _sync_test_to_admin(remote: str, vehicle: str, ref: str):
    """Register the tested remote/vehicle/ref in the admin panel."""
    try:
        # Get remote URL from git config
        rc, url = await run_cmd(
            ["git", "remote", "get-url", remote], cwd=ARDUPILOT_DIR, keep_env=SHARED_REPO_GIT
        )
        if rc != 0:
            return
        url = url.strip()

        async with httpx.AsyncClient() as client:
            await client.post(
                "http://127.0.0.1:8090/admin/api/ensure-release",
                json={
                    "remote_name": remote,
                    "remote_url": url,
                    "vehicle": vehicle,
                    "ref": ref,
                },
                timeout=10,
            )
    except Exception as e:
        logger.warning(f"Failed to sync test to admin panel: {e}")


@app.get("/autotest/api/tests/{test_id}")
async def get_test(test_id: str):
    if test_id not in tests:
        raise HTTPException(404, f"Test '{test_id}' not found")
    return test_summary(tests[test_id])


@app.get("/autotest/api/tests/{test_id}/logs")
async def get_test_logs(test_id: str, tail: int | None = None):
    if test_id not in tests:
        raise HTTPException(404, f"Test '{test_id}' not found")
    log = tests[test_id]["log"]
    if tail:
        lines = log.splitlines()
        log = "\n".join(lines[-tail:])
    return PlainTextResponse(log)


@app.post("/autotest/api/tests/{test_id}/cancel")
async def cancel_test(test_id: str):
    if test_id not in tests:
        raise HTTPException(404, f"Test '{test_id}' not found")
    t = tests[test_id]
    if t["state"] not in ("UPDATING", "BUILDING", "TESTING", "QUEUED", "PENDING"):
        raise HTTPException(400, f"Test is not running (state: {t['state']})")

    proc = t.get("process")
    if proc:
        _kill_test_processes(t["test_id"], proc)
    task = t.get("task")
    if task and not task.done():
        task.cancel()
    _set_state(t, "CANCELLED")
    t["finished_at"] = time.time()
    return {"status": "cancelled"}


# --- Batch API ---

@app.get("/autotest/api/batches")
async def list_batches():
    """List all batch IDs with summary counts."""
    batches: dict[str, dict] = {}
    for t in tests.values():
        bid = t.get("batch_id")
        if not bid:
            continue
        if bid not in batches:
            batches[bid] = {
                "batch_id": bid,
                "total": 0, "passed": 0, "failed": 0, "running": 0,
                "cancelled": 0,
                "vehicle": t["vehicle"], "remote": t["remote"], "ref": t["ref"],
                "created_at": t["created_at"],
            }
        b = batches[bid]
        b["total"] += 1
        if t["state"] == "SUCCESS":
            b["passed"] += 1
        elif t["state"] in ("FAILURE", "ERROR"):
            b["failed"] += 1
        elif t["state"] == "CANCELLED":
            b["cancelled"] += 1
        elif t["state"] in ("PENDING", "UPDATING", "BUILDING", "QUEUED", "TESTING"):
            b["running"] += 1
        b["created_at"] = min(b["created_at"], t["created_at"])
    return sorted(batches.values(), key=lambda b: b["created_at"], reverse=True)


@app.get("/autotest/api/batches/{batch_id}")
async def get_batch(batch_id: str):
    """Get all tests in a batch with their summaries."""
    batch_tests = [
        test_summary(t) for t in tests.values()
        if t.get("batch_id") == batch_id
    ]
    if not batch_tests:
        raise HTTPException(404, f"Batch '{batch_id}' not found")
    batch_tests.sort(key=lambda t: t["test"])
    passed = sum(1 for t in batch_tests if t["state"] == "SUCCESS")
    failed = sum(1 for t in batch_tests if t["state"] in ("FAILURE", "ERROR"))
    running = sum(1 for t in batch_tests if t["state"] in ("PENDING", "UPDATING", "BUILDING", "QUEUED", "TESTING"))
    cancelled = sum(1 for t in batch_tests if t["state"] == "CANCELLED")
    complete = running == 0
    return {
        "batch_id": batch_id,
        "complete": complete,
        "total": len(batch_tests),
        "passed": passed,
        "failed": failed,
        "running": running,
        "cancelled": cancelled,
        "tests": batch_tests,
    }


@app.post("/autotest/api/batches/{batch_id}/cancel")
async def cancel_batch(batch_id: str):
    """Cancel all running tests in a batch."""
    batch_tests = [t for t in tests.values() if t.get("batch_id") == batch_id]
    if not batch_tests:
        raise HTTPException(404, f"Batch '{batch_id}' not found")
    running_states = ("PENDING", "UPDATING", "BUILDING", "QUEUED", "TESTING")
    cancelled_count = 0
    for t in batch_tests:
        if t["state"] not in running_states:
            continue
        proc = t.get("process")
        if proc:
            _kill_test_processes(t["test_id"], proc)
        task = t.get("task")
        if task and not task.done():
            task.cancel()
        _set_state(t, "CANCELLED")
        t["finished_at"] = time.time()
        cancelled_count += 1
    return {"status": "cancelled", "cancelled_count": cancelled_count}


@app.get("/autotest/api/batches/{batch_id}/wait")
async def wait_for_batch(batch_id: str, timeout: int = Query(default=600, ge=1, le=3600)):
    """
    Long-poll endpoint: blocks until all tests in the batch are done or timeout.
    Returns the full batch summary when complete. Ideal for AI agents and CI scripts.
    Poll interval: 2s. Returns HTTP 408 on timeout.
    """
    running_states = ("PENDING", "UPDATING", "BUILDING", "QUEUED", "TESTING")
    deadline = time.time() + timeout

    while time.time() < deadline:
        batch_tests = [
            t for t in tests.values()
            if t.get("batch_id") == batch_id
        ]
        if not batch_tests:
            raise HTTPException(404, f"Batch '{batch_id}' not found")

        still_running = sum(1 for t in batch_tests if t["state"] in running_states)
        if still_running == 0:
            # All done — return full summary
            summaries = sorted(
                [test_summary(t) for t in batch_tests], key=lambda t: t["test"]
            )
            passed = sum(1 for t in summaries if t["state"] == "SUCCESS")
            failed = sum(1 for t in summaries if t["state"] in ("FAILURE", "ERROR"))
            cancelled = sum(1 for t in summaries if t["state"] == "CANCELLED")
            return {
                "batch_id": batch_id,
                "complete": True,
                "total": len(summaries),
                "passed": passed,
                "failed": failed,
                "cancelled": cancelled,
                "tests": summaries,
            }

        await asyncio.sleep(2)

    raise HTTPException(408, f"Timeout waiting for batch '{batch_id}' after {timeout}s")


@app.get("/autotest/api/batches/{batch_id}/summary")
async def batch_summary(batch_id: str):
    """
    Concise batch summary for AI agents: one-line-per-test with pass/fail and failure reason.
    Designed to fit in a single LLM context window.
    """
    batch_tests = [
        t for t in tests.values()
        if t.get("batch_id") == batch_id
    ]
    if not batch_tests:
        raise HTTPException(404, f"Batch '{batch_id}' not found")

    batch_tests.sort(key=lambda t: t["test"])
    running_states = ("PENDING", "UPDATING", "BUILDING", "QUEUED", "TESTING")
    still_running = sum(1 for t in batch_tests if t["state"] in running_states)

    lines = []
    failures = []
    error_counts: dict[str, int] = {}  # error -> count (for dedup)

    # Track first occurrence of each unique error for context
    error_first_test: dict[str, dict] = {}  # error -> first test dict

    for t in batch_tests:
        test_name = t["test"].split(".")[-1] if "." in t["test"] else t["test"]
        state = t["state"]
        if state == "SUCCESS":
            lines.append(f"  PASS  {test_name}")
        elif state in ("FAILURE", "ERROR"):
            reason = _extract_error(t) or ""
            lines.append(f"  FAIL  {test_name}")
            if reason:
                error_counts[reason] = error_counts.get(reason, 0) + 1
                if reason not in error_first_test:
                    error_first_test[reason] = t
                failures.append({
                    "test": test_name, "test_id": t["test_id"],
                    "reason": reason,
                })
        elif state == "CANCELLED":
            lines.append(f"  SKIP  {test_name}")
        else:
            lines.append(f"  .... {test_name} ({state})")

    passed = sum(1 for t in batch_tests if t["state"] == "SUCCESS")
    failed = sum(1 for t in batch_tests if t["state"] in ("FAILURE", "ERROR"))

    # Build the failure details section with context
    detail_lines = []
    if failures:
        if error_counts:
            top_error = max(error_counts, key=error_counts.get)
            top_count = error_counts[top_error]
            if top_count > 1 and top_count >= len(failures) * 0.5:
                ctx = _error_context(error_first_test[top_error])
                detail_lines.append(
                    f"Common error ({top_count}/{len(failures)} tests):"
                )
                detail_lines.append(f"  Source: {ctx}")
                detail_lines.append(f"  Error:  {top_error}")
                # Show remaining unique errors
                unique = [
                    f for f in failures if f["reason"] != top_error
                ]
                if unique:
                    detail_lines.append("")
                    detail_lines.append("Other errors:")
                    for f in unique:
                        ft = next(
                            (t for t in batch_tests
                             if t["test_id"] == f["test_id"]), None
                        )
                        ctx = _error_context(ft) if ft else f["test_id"]
                        detail_lines.append(f"  {ctx}")
                        detail_lines.append(f"    {f['reason']}")
            else:
                for f in failures:
                    ft = next(
                        (t for t in batch_tests
                         if t["test_id"] == f["test_id"]), None
                    )
                    ctx = _error_context(ft) if ft else f["test_id"]
                    detail_lines.append(f"  {ctx}")
                    detail_lines.append(f"    {f['reason']}")

    return PlainTextResponse(
        f"Batch {batch_id} — {passed} passed, {failed} failed, "
        f"{still_running} running, {len(batch_tests)} total\n"
        f"Remote: {batch_tests[0]['remote']}/{batch_tests[0]['ref']}\n\n"
        + "\n".join(lines)
        + (("\n\nFailure details:\n" + "\n".join(detail_lines))
           if detail_lines else "")
        + "\n"
    )


@app.get("/autotest/api/batches/{batch_id}/logs")
async def get_batch_logs(batch_id: str):
    """Get structured logs for all tests in a batch."""
    batch_tests = [
        t for t in tests.values()
        if t.get("batch_id") == batch_id
    ]
    if not batch_tests:
        raise HTTPException(404, f"Batch '{batch_id}' not found")
    batch_tests.sort(key=lambda t: t["test"])
    result = []
    for t in batch_tests:
        result.append({
            "test_id": t["test_id"],
            "test": t["test"],
            "state": t["state"],
            "log": t["log"],
        })
    return {"batch_id": batch_id, "tests": result}


# --- Git API ---

@app.post("/autotest/api/git/update")
async def api_git_update(req: GitUpdateRequest):
    await ensure_repo()
    fetch_out = await fetch_remote(req.remote_name, req.remote_url, ref=req.ref)

    # Checkout in main repo (for browsing, not for tests — tests use worktrees)
    checkout_ref = req.ref
    if len(req.ref) < 40:
        rc, _ = await run_cmd(
            ["git", "rev-parse", "--verify", f"{req.remote_name}/{req.ref}"],
            cwd=ARDUPILOT_DIR, keep_env=SHARED_REPO_GIT,
        )
        if rc == 0:
            checkout_ref = f"{req.remote_name}/{req.ref}"

    rc, out = await run_cmd(
        ["git", "checkout", "-f", checkout_ref], cwd=ARDUPILOT_DIR, keep_env=SHARED_REPO_GIT
    )
    checkout_out = f"Checkout {checkout_ref}: {'OK' if rc == 0 else 'FAILED'}"
    if rc != 0:
        checkout_out += f"\n{out}"

    rc, out = await run_cmd(
        ["git", "submodule", "update", "--init", "--recursive"],
        cwd=ARDUPILOT_DIR, timeout=300, keep_env=SHARED_REPO_GIT,
    )
    sub_out = f"Submodules: {'OK' if rc == 0 else 'FAILED'}"

    rc, out = await run_cmd(["git", "log", "--oneline", "-1"], cwd=ARDUPILOT_DIR, keep_env=SHARED_REPO_GIT)
    head_out = f"HEAD: {out.strip()}"

    return {
        "status": "ok",
        "output": f"{fetch_out}\n{checkout_out}\n{sub_out}\n{head_out}",
    }


@app.get("/autotest/api/git/remotes")
async def list_git_remotes():
    if not (ARDUPILOT_DIR / "waf").exists():
        return {"remotes": {}}
    rc, out = await run_cmd(["git", "remote", "-v"], cwd=ARDUPILOT_DIR, keep_env=SHARED_REPO_GIT)
    remotes = {}
    for line in out.strip().splitlines():
        parts = line.split()
        if len(parts) >= 2 and "(fetch)" in line:
            remotes[parts[0]] = parts[1]
    return {"remotes": remotes}


@app.get("/autotest/api/git/branches")
async def list_git_branches(remote: str = "origin"):
    if not (ARDUPILOT_DIR / "waf").exists():
        return {"branches": []}
    rc, out = await run_cmd(
        ["git", "branch", "-r", "--list", f"{remote}/*"], cwd=ARDUPILOT_DIR, keep_env=SHARED_REPO_GIT
    )
    branches = [
        b.strip().removeprefix(f"{remote}/")
        for b in out.strip().splitlines()
        if "->" not in b
    ]
    return {"branches": sorted(branches)}


@app.get("/autotest/api/git/tags")
async def list_git_tags(remote: str | None = None):
    if not (ARDUPILOT_DIR / "waf").exists():
        return {"tags": []}
    if remote:
        await run_cmd(
            ["git", "fetch", remote, "--tags"], cwd=ARDUPILOT_DIR, timeout=120, keep_env=SHARED_REPO_GIT
        )
    rc, out = await run_cmd(["git", "tag", "--sort=-creatordate"], cwd=ARDUPILOT_DIR, keep_env=SHARED_REPO_GIT)
    tags = [t.strip() for t in out.strip().splitlines() if t.strip()]
    return {"tags": tags[:200]}


@app.post("/autotest/api/git/add-remote")
async def add_git_remote(req: AddRemoteRequest):
    await ensure_repo()
    rc, _ = await run_cmd(
        ["git", "remote", "get-url", req.name], cwd=ARDUPILOT_DIR, keep_env=SHARED_REPO_GIT
    )
    if rc == 0:
        raise HTTPException(400, f"Remote '{req.name}' already exists")

    rc, out = await run_cmd(
        ["git", "remote", "add", req.name, req.url], cwd=ARDUPILOT_DIR, keep_env=SHARED_REPO_GIT
    )
    if rc != 0:
        raise HTTPException(400, f"Failed to add remote: {out}")

    rc, out = await run_cmd(
        ["git", "fetch", req.name, "--tags"],
        cwd=ARDUPILOT_DIR, timeout=300, keep_env=SHARED_REPO_GIT,
    )

    # Sync to admin panel so the remote appears in the UI
    try:
        async with httpx.AsyncClient() as client:
            await client.post(
                "http://127.0.0.1:8090/admin/api/remotes",
                json={"name": req.name, "url": req.url, "vehicles": []},
                timeout=10,
            )
    except Exception as e:
        logger.warning(f"Failed to sync remote to admin panel: {e}")

    return {
        "status": "ok",
        "output": f"Added remote {req.name} ({req.url})\n"
                  f"Fetch: {'OK' if rc == 0 else out}",
    }

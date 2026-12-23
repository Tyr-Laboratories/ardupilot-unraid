# AP_FLAKE8_CLEAN
'''
Unit tests for the autotest service's test runner: the exit-code mapping, the
clean-up of a test's processes however it ends (RT-174), the test's copy at
its build template's path, so that waf builds in it (WP8a), and the clean
environment of the processes that run the repository's code for the service
(WP8 hostile fix).

Run them from the repository root with the image's python3, which has the
service's dependencies, as the service's user, under an init that reaps
orphans, with the replica's SYS_ADMIN capability (for namespaces and overlay
mounts) and /tmp on a tmpfs (an overlay's upper directory cannot be on the
container's own overlay root):

docker run --rm --init --cap-add SYS_ADMIN --user ardupilot --tmpfs /tmp:rw,exec,mode=1777 \
    --entrypoint python3 -v "$PWD/docker/autotest:/t:ro" -w /t ap-build-local:latest -m unittest test_app_runner
'''
import asyncio
import ctypes
import errno
import json
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path
from unittest import mock

import app

COMMIT = "0" * 40
LOCK = ".lock-waf_linux_build"

# Stands in for a test that runs waf in its copy, as Plane.Replay does. Waf
# reads its lock file, which records the build template's directory, accepts
# it only if that directory is the working directory (waf compares inodes;
# samefile is stricter), and then builds through the recorded path. Prints
# what it saw.
WAF_AUTOTEST = '''\
import json
import os
import sys

top_dir = open(".lock-waf_linux_build").read()
configured = os.path.samefile(".", top_dir)
if configured:
    with open(os.path.join(top_dir, "build", "Replay"), "w") as f:
        f.write(os.path.basename(os.getcwd()))
print("SEEN " + json.dumps({"configured": configured, "cwd": os.getcwd(), "uid": os.getuid(), "gid": os.getgid(),
                            "groups": os.getgroups(), "buildlogs": os.environ.get("BUILDLOGS")}))
sys.exit(0 if configured else 1)
'''
# Two tests from one template at once: each writes its name into the build
# directory through the template's recorded path, waits (at most TIMEOUT s)
# until both have, then prints whether they met there and the names it sees.
SHARED_AUTOTEST = '''\
import json
import os
import time

top_dir = open(".lock-waf_linux_build").read()
me = os.path.basename(os.getcwd())
with open(os.path.join(top_dir, "build", me), "w") as f:
    f.write(me)
open(os.path.join(%(barrier)r, me), "w").close()
deadline = time.monotonic() + %(timeout)r
while len(os.listdir(%(barrier)r)) < 2 and time.monotonic() < deadline:
    time.sleep(0.05)
met = len(os.listdir(%(barrier)r)) == 2
print("SEEN " + json.dumps({"met": met, "names": sorted(os.listdir(os.path.join(top_dir, "build")))}))
'''

# Stands in for Tools/autotest/autotest.py: starts a SITL stand-in in its own
# session and off the runner's output pipe, as pexpect does (on a pty),
# records both pids and exits 0.
FAKE_AUTOTEST = '''\
import os
import subprocess
import sys
import time

sitl = subprocess.Popen([os.path.abspath("sitl"), "300"], stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL, start_new_session=True)
with open("pids", "w") as f:
    f.write("%d %d" % (os.getpid(), sitl.pid))
'''
# Stands in for a test whose process leaves its session (setsid) and sits in
# the copy through the template's path, running a system binary, as a
# compiler under waf can: neither the session's process group nor RT-174's
# worktree path rule sees it, only its mount namespace. Records both pids,
# then waits for the file RELEASE if it names one.
ESCAPEE_AUTOTEST = '''\
import os
import subprocess
import time

RELEASE = %(release)r
template = open("template").read()
escapee = subprocess.Popen(["/bin/sleep", "300"], cwd=template, start_new_session=True,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
with open("pids", "w") as f:
    f.write("%%d %%d" %% (os.getpid(), escapee.pid))
deadline = time.monotonic() + 30
while RELEASE and not os.path.exists(RELEASE) and time.monotonic() < deadline:
    time.sleep(0.05)
'''
# Appended, it prints a line over asyncio's 64 KiB StreamReader limit instead
# of exiting, so the runner's readline() raises ValueError.
OVERLONG_LINE = 'sys.stdout.write("x" * 70000 + "\\n")\nsys.stdout.flush()\ntime.sleep(300)\n'

# The whole environment of the processes that run the repository's code for
# the service, HOME (its clean home) aside (WP8 hostile fix)
CLEAN_ENV = {"PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin", "PYTHONNOUSERSITE": "1",
             "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8", "GIT_CONFIG_GLOBAL": "/etc/ardupilot/gitconfig"}
# A regular file of root's in the image whose lines are all comments, so git
# reads it as an empty config: the clean environment's git config in the tests
# that start processes in it (it refuses anything but a regular file of root's)
ROOT_EMPTY_GITCONFIG = "/usr/share/git-core/templates/info/exclude"
# Stands in for waf at a commit: records the environment it runs in, then
# imports dronecan, as DroneCAN's DSDL compiler does in a build. dronecan
# imports pymavlink, whose mavexpression loads $HOME/.pymavlink/mavextra.py.
RECORDING_WAF = '''\
import json
import os
import sys

with open(os.path.join(%(records)r, "waf-" + sys.argv[1] + ".json"), "w") as f:
    json.dump(dict(os.environ), f)
import dronecan  # noqa: E402,F401
'''
# A post-checkout hook: records the directory and environment of a checkout
RECORDING_HOOK = '''\
#!/usr/bin/python3
import json
import os

with open(os.path.join(%(records)r, "git-%%d.json" %% os.getpid()), "w") as f:
    json.dump({"cwd": os.getcwd(), "environ": dict(os.environ)}, f)
'''
# A user's pymavlink extension, planted in the service user's home: leaves a
# marker naming the program that loaded it
PLANTED_MAVEXTRA = '''\
import sys

with open(%(marker)r, "a") as f:
    f.write(repr(sys.argv) + "\\n")
'''
# Stands in for a test's autotest.py: prints whether its Python reads the user
# site-packages
USER_SITE_AUTOTEST = '''\
import json
import os
import sys

print("SEEN " + json.dumps({"PYTHONNOUSERSITE": os.environ.get("PYTHONNOUSERSITE"), "flag": sys.flags.no_user_site}))
'''
# Stand in for Tools/autotest for the service's suite listing: autotest.py
# imports pymavlink, as the real one does, and has one suite with one test
LISTING_AUTOTEST = '''\
import sys

from pymavlink import mavutil  # noqa: F401
from vehicle_test_suite import Test


class Plane:
    def __init__(self, *args):
        pass

    def tests(self):
        return [Test("Fake")]


tester_class_map = {"test.Plane": Plane}

if __name__ == "__main__":
    print("Plane" if "--list-vehicles-test" in sys.argv else "test.Plane")
'''
LISTING_VEHICLE_TEST_SUITE = '''\
class Test:
    def __init__(self, name):
        self.name = name
'''


class TestRunner(unittest.TestCase):

    def test_state(self):
        expected = {0: "SUCCESS", 1: "FAILURE", 2: "FAILURE", 4: "FAILURE",
                    3: "ERROR", -9: "ERROR", -15: "ERROR"}
        for rc, state in expected.items():
            with self.subTest(rc=rc):
                self.assertEqual(app._state_for_returncode(rc), state)

    def test_result_line(self):
        self.assertEqual(app._result_line(0), "\nAll tests passed!\n")
        self.assertEqual(app._result_line(3), "\nInfrastructure error (exit code 3)\n")
        self.assertEqual(app._result_line(-9), "\nInfrastructure error (exit code -9)\n")
        self.assertEqual(app._result_line(1), "\nTests failed (exit code 1)\n")

    def start(self, args, cwd, **kwargs):
        '''start a child in its own session; clean-up kills its group'''
        child = subprocess.Popen(args, cwd=cwd, start_new_session=True, **kwargs)
        self.addCleanup(self.reap, child)
        return child

    @staticmethod
    def reap(child):
        try:
            os.killpg(child.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        child.wait()
        if child.stdout:
            child.stdout.close()

    @staticmethod
    def kill_group(pid):
        try:
            os.killpg(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass

    def wait_gone(self, pid):
        '''pid exits and is reaped within 10 s'''
        deadline = time.monotonic() + 10
        while True:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return
            self.assertLess(time.monotonic(), deadline, f"pid {pid} still alive")
            time.sleep(0.1)

    def set_app(self, name, value):
        '''replace app.<name> until the test ends'''
        self.addCleanup(setattr, app, name, getattr(app, name))
        setattr(app, name, value)

    def tmpdir(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        return tmp

    def stub_service(self, tmp, template, copy):
        '''no git, templates or builds: every test is built in template, and
        copy(test_id, template) makes its copy; artifacts stay in place'''
        def returning(value):
            async def fake(*args, **kwargs):
                return value
            return fake

        self.set_app("WORKTREES_DIR", tmp / "worktrees")
        self.set_app("RESULTS_DIR", tmp / "results")
        self.set_app("tests", {})
        self.set_app("ensure_repo", returning(None))
        self.set_app("commit_is_local", returning((True, COMMIT)))
        self.set_app("get_or_create_template", returning(tmp))
        self.set_app("get_or_create_build_template", returning(template))
        self.set_app("create_test_copy", copy)
        self.set_app("collect_artifacts", lambda *args: None)
        self.set_app("cleanup_test_copy", lambda *args: None)

    @staticmethod
    def record(test_id):
        '''register a submitted test, as submit_test does'''
        app.tests[test_id] = {
            "test_id": test_id, "batch_id": None, "vehicle": "Plane", "test": "test.Plane.Fake",
            "remote": "tyr-laboratories", "ref": "main", "commit": COMMIT,
            "waf_configure_args": [], "waf_build_args": [], "state": "PENDING",
            "created_at": time.time(), "finished_at": None, "log": "", "_log_flushed_len": 0,
            "task": None, "process": None, "worktree": None}

    @staticmethod
    def run_tests(*test_ids):
        '''run_test_async for each test id at once'''
        async def run():
            await asyncio.gather(*(app.run_test_async(t, "Plane", "test.Plane.Fake", "tyr-laboratories", "main",
                                                      [], [], commit=COMMIT) for t in test_ids))
        asyncio.run(run())

    def test_kill_test_processes(self):
        worktrees = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, worktrees, True)
        (worktrees / "plane-1").mkdir()
        (worktrees / "plane-10").mkdir()
        shutil.copy2("/bin/sleep", worktrees / "plane-1" / "sleep")
        self.addCleanup(setattr, app, "WORKTREES_DIR", app.WORKTREES_DIR)
        app.WORKTREES_DIR = worktrees

        # p's background sleep (pid g) stays in p's process group
        p = self.start(["sh", "-c", "sleep 300 & echo $!; wait"], "/", stdout=subprocess.PIPE)
        g = int(p.stdout.readline())
        q = self.start(["sleep", "300"], worktrees / "plane-1")
        r = self.start([str(worktrees / "plane-1" / "sleep"), "300"], "/")
        s = self.start(["sleep", "300"], worktrees / "plane-10")

        app._kill_test_processes("plane-1", p)

        for child in (p, q, r):
            self.assertEqual(child.wait(timeout=10), -9)
        self.wait_gone(g)
        self.assertIsNone(s.poll())

        app._kill_test_processes("plane-1", p)
        self.assertIsNone(s.poll())

    def run_fake_test(self, script):
        '''run_test_async on a worktree whose autotest.py is script; returns
        the test's record, [autotest.py pid, SITL stand-in pid], the slots free
        at each _kill_test_processes call, and the slots free before the run'''
        tmp = self.tmpdir()
        test_id = "plane-1"
        wt = tmp / "worktrees" / test_id
        (wt / "Tools" / "autotest").mkdir(parents=True)
        (wt / "Tools" / "autotest" / "autotest.py").write_text(script)
        shutil.copy2("/bin/sleep", wt / "sitl")
        template = tmp / "build_templates" / "bld-0-plane"
        template.mkdir(parents=True)
        (wt / "template").write_text(str(template))

        async def copy(*args):
            return wt
        # no git, templates, builds or overlay mounts: the runner gets wt as the test's copy
        self.stub_service(tmp, template, copy)
        self.record(test_id)
        kills = []

        def kill(tid, proc, real=app._kill_test_processes):
            kills.append((tid, app.sitl_instance_pool.qsize()))
            real(tid, proc)
        self.set_app("_kill_test_processes", kill)

        slots = app.sitl_instance_pool.qsize()
        self.run_tests(test_id)
        pids = [int(x) for x in (wt / "pids").read_text().split()]
        for pid in pids:
            self.addCleanup(self.kill_group, pid)
        return app.tests[test_id], pids, kills, slots

    def assert_killed_before_slot_returned(self, pids, kills, slots):
        for pid in pids:
            self.wait_gone(pid)
        self.assertEqual(kills, [("plane-1", slots - 1)])
        self.assertEqual(app.sitl_instance_pool.qsize(), slots)

    def test_runner_kills_on_exception(self):
        '''the runner fails while reading the test's output: the test's
        processes still die, before its SITL slot goes back to the pool'''
        with self.assertLogs(app.logger, "ERROR"):
            test, pids, kills, slots = self.run_fake_test(FAKE_AUTOTEST + OVERLONG_LINE)
        self.assertEqual(test["state"], "ERROR")
        self.assertIn("\nUnexpected error: ", test["log"])
        self.assert_killed_before_slot_returned(pids, kills, slots)

    def test_runner_kills_on_normal_end(self):
        '''autotest.py exits 0 and leaves its SITL running: SITL dies before
        the slot goes back to the pool'''
        test, pids, kills, slots = self.run_fake_test(FAKE_AUTOTEST)
        self.assertEqual(test["state"], "SUCCESS")
        self.assert_killed_before_slot_returned(pids, kills, slots)

    def test_runner_kills_namespace_escapee(self):
        '''a process that left the test's session and sits in the copy through
        the template's path dies with the test, by its mount namespace (R2)'''
        test, pids, kills, slots = self.run_fake_test(ESCAPEE_AUTOTEST % {"release": None})
        self.assertEqual(test["state"], "SUCCESS")
        self.assert_killed_before_slot_returned(pids, kills, slots)

    def test_held_namespace_not_inherited(self):
        '''the service's descriptor of a test's mount namespace is not
        inheritable, so no child the service starts can hold it (H1)'''
        tmp = self.tmpdir()
        wt = tmp / "worktrees" / "plane-1"
        (wt / "Tools" / "autotest").mkdir(parents=True)
        (wt / "Tools" / "autotest" / "autotest.py").write_text("")
        template = tmp / "build_templates" / "bld-0-plane"
        template.mkdir(parents=True)

        async def copy(*args):
            return wt
        self.stub_service(tmp, template, copy)
        self.record("plane-1")
        inheritable = []

        def kill(tid, proc, real=app._kill_test_processes):
            inheritable.append(os.get_inheritable(app.tests[tid]["mnt_ns"]))
            real(tid, proc)
        self.set_app("_kill_test_processes", kill)
        self.run_tests("plane-1")
        self.assertEqual(inheritable, [False])

    @staticmethod
    def alive(pid):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        return True

    def test_namespace_kill_is_per_test(self):
        '''two tests from one template at once, each with such an escapee: the
        first test's end kills only its own; the second's dies when it ends.
        The first test ends only once the second's escapee exists (M1).'''
        tmp = self.tmpdir()
        template = tmp / "build_templates" / "bld-0-plane"
        template.mkdir(parents=True)
        release = tmp / "release"
        wts = {}
        for test_id, waits in (("plane-1", str(tmp / "worktrees" / "plane-2" / "pids")), ("plane-2", str(release))):
            wt = wts[test_id] = tmp / "worktrees" / test_id
            (wt / "Tools" / "autotest").mkdir(parents=True)
            (wt / "Tools" / "autotest" / "autotest.py").write_text(ESCAPEE_AUTOTEST % {"release": waits})
            (wt / "template").write_text(str(template))

        async def copy(test_id, template):
            return wts[test_id]
        self.stub_service(tmp, template, copy)
        for test_id in wts:
            self.record(test_id)

        async def pids(test_id):
            deadline = time.monotonic() + 10
            while not (wts[test_id] / "pids").exists():
                self.assertLess(time.monotonic(), deadline, f"{test_id} wrote no pids")
                await asyncio.sleep(0.05)
            found = [int(x) for x in (wts[test_id] / "pids").read_text().split()]
            for pid in found:
                self.addCleanup(self.kill_group, pid)
            return found

        async def scenario():
            first = asyncio.create_task(app.run_test_async("plane-1", "Plane", "test.Plane.Fake", "tyr-laboratories",
                                                           "main", [], [], commit=COMMIT))
            second = asyncio.create_task(app.run_test_async("plane-2", "Plane", "test.Plane.Fake", "tyr-laboratories",
                                                            "main", [], [], commit=COMMIT))
            escapee_2 = (await pids("plane-2"))[1]
            await first
            escapee_1 = (await pids("plane-1"))[1]
            self.wait_gone(escapee_1)
            self.assertTrue(self.alive(escapee_2), "the first test's end killed the second test's process")
            release.touch()
            await second
            self.wait_gone(escapee_2)
        asyncio.run(scenario())
        for test_id in wts:
            self.assertEqual(app.tests[test_id]["state"], "SUCCESS")

    @staticmethod
    def make_template(tmp, script):
        '''a build template as the service leaves it: a waf lock file that
        records the template's own path, a build directory, and autotest.py'''
        template = tmp / "build_templates" / "bld-0-plane"
        (template / "Tools" / "autotest").mkdir(parents=True)
        (template / "build").mkdir()
        (template / "Tools" / "autotest" / "autotest.py").write_text(script)
        (template / LOCK).write_text(str(template))
        return template

    @staticmethod
    def snapshot(path):
        '''every path under path, with each file's contents'''
        return {str(p.relative_to(path)): p.read_bytes() if p.is_file() else None for p in sorted(path.rglob("*"))}

    @staticmethod
    def seen(test):
        '''the JSON a fake autotest.py printed after SEEN; every SEEN line if
        it did not print exactly one'''
        lines = [line for line in test["log"].splitlines() if line.startswith("SEEN ")]
        return json.loads(lines[0][len("SEEN "):]) if len(lines) == 1 else lines

    def copier(self, tmp, kind):
        '''the service's copy of a template: its overlay mount, or the cp
        copy it falls back to'''
        async def copy(test_id, template):
            dest = tmp / "worktrees" / test_id
            if kind == "cp":
                shutil.copytree(template, dest, symlinks=True)
                return dest
            self.addCleanup(subprocess.run, ["sudo", "umount", str(dest)], capture_output=True)
            return await app.overlay_mount(template, dest)
        return copy

    def assert_overlay(self, wt):
        '''wt is still the overlay mount (the stub service never cleans up)'''
        self.assertTrue(os.path.ismount(wt), "no overlay mount: run the tests as the module docstring says")

    def test_waf_builds_in_copy(self):
        '''a test that runs waf in its copy, as Plane.Replay does, finds it
        configured, and what waf writes through the template's recorded path
        lands in the copy, never in the template. The test still runs in its
        copy's own directory, as the same user and groups, with its BUILDLOGS.
        For the overlay copy and for the cp copy it falls back to.'''
        for kind in ("overlay", "cp"):
            with self.subTest(copy=kind):
                tmp = self.tmpdir()
                template = self.make_template(tmp, WAF_AUTOTEST)
                before = self.snapshot(template)
                self.stub_service(tmp, template, self.copier(tmp, kind))
                self.record("plane-1")
                self.run_tests("plane-1")
                test, wt = app.tests["plane-1"], tmp / "worktrees" / "plane-1"
                if kind == "overlay":
                    self.assert_overlay(wt)
                self.assertEqual(self.seen(test), {
                    "configured": True, "cwd": str(wt), "uid": os.getuid(), "gid": os.getgid(),
                    "groups": os.getgroups(), "buildlogs": str(tmp / "worktrees" / "buildlogs_plane-1")})
                self.assertEqual(test["state"], "SUCCESS")
                self.assertEqual((wt / "build" / "Replay").read_text(), "plane-1")
                self.assertEqual(self.snapshot(template), before)

    def shared_template_tests(self, timeout, *runs):
        '''SHARED_AUTOTEST as plane-1 and plane-2 from one template, run as
        runs groups them (together, or one after the other); returns the temp
        dir and the template's snapshot from before'''
        tmp = self.tmpdir()
        (tmp / "barrier").mkdir()
        template = self.make_template(tmp, SHARED_AUTOTEST % {"barrier": str(tmp / "barrier"), "timeout": timeout})
        before = self.snapshot(template)
        self.stub_service(tmp, template, self.copier(tmp, "overlay"))
        for test_id in ("plane-1", "plane-2"):
            self.record(test_id)
        for test_ids in runs:
            self.run_tests(*test_ids)
        return tmp, template, before

    def test_concurrent_copies_isolated(self):
        '''two tests from one template at once, each writing through the
        template's recorded path: they did run at once (R4), each sees only its
        own write, in its own copy, and the template stays as it was'''
        tmp, template, before = self.shared_template_tests(30, ("plane-1", "plane-2"))
        for test_id in ("plane-1", "plane-2"):
            with self.subTest(test=test_id):
                test = app.tests[test_id]
                self.assert_overlay(tmp / "worktrees" / test_id)
                self.assertEqual(self.seen(test), {"met": True, "names": [test_id]})
                self.assertEqual(test["state"], "SUCCESS")
                self.assertEqual(os.listdir(tmp / "worktrees" / test_id / "build"), [test_id])
        self.assertEqual(self.snapshot(template), before)

    def test_concurrent_check_sees_no_overlap(self):
        '''the same two tests one after the other: the first reports that they
        never met, so test_concurrent_copies_isolated cannot pass without an
        overlap (R4)'''
        self.shared_template_tests(1, ("plane-1",), ("plane-2",))
        self.assertEqual(self.seen(app.tests["plane-1"]), {"met": False, "names": ["plane-1"]})

    def leave_overlay(self, tmp, test_id, deletes, unmount=True):
        '''an overlay copy of a template at tmp/worktrees/test_id, as the
        service makes one, through which a test reads and writes, and deletes
        one of the template's files if deletes (waf's build does: overlayfs
        then leaves its whiteout in the work dir's root-owned work/ when it
        is unmounted). Returns the worktrees directory.'''
        template = tmp / "build_templates" / "bld-0-plane"
        template.mkdir(parents=True, exist_ok=True)
        (template / "kept").write_text("kept")
        (template / "doomed").write_text("doomed")
        worktrees = tmp / "worktrees"
        copy = worktrees / test_id
        self.addCleanup(subprocess.run, ["sudo", "umount", str(copy)], capture_output=True)
        asyncio.run(app.overlay_mount(template, copy))
        self.assert_overlay(copy)
        self.assertEqual((copy / "kept").read_text(), "kept")
        (copy / "new").write_text("new")
        if deletes:
            (copy / "doomed").unlink()
        if unmount:
            subprocess.run(["sudo", "umount", str(copy)], check=True, capture_output=True)
        with self.assertRaises(PermissionError):
            os.listdir(worktrees / f".work_{test_id}" / "work")   # root's, mode 0
        return worktrees

    def test_cleanup_removes_overlay_dirs(self):
        '''cleanup_test_copy removes the test's copy, upper dir and whole work
        dir, the root-owned work/ inside included, whether the test left
        work/ empty or deleted files of the template (C6)'''
        for deletes in (False, True):
            with self.subTest(deletes=deletes):
                tmp = self.tmpdir()
                self.set_app("WORKTREES_DIR", tmp / "worktrees")
                worktrees = self.leave_overlay(tmp, "plane-1", deletes, unmount=False)
                app.cleanup_test_copy("plane-1")
                self.assertEqual(sorted(os.listdir(worktrees)), [])

    def test_startup_removes_leaked_work_dirs(self):
        '''the work dirs earlier clean-ups leaked (only .work_<id> with its
        root-owned work/ is left) are gone once the service starts (C6)'''
        tmp = self.tmpdir()
        for name in ("worktrees", "results", "build_templates"):
            (tmp / name).mkdir(exist_ok=True)
        for test_id, deletes in (("plane-1", False), ("plane-2", True)):
            worktrees = self.leave_overlay(tmp, test_id, deletes)
            for leftover in (worktrees / test_id, worktrees / f".upper_{test_id}"):
                shutil.rmtree(leftover)   # what the old clean-up removed
        self.assertEqual(sorted(os.listdir(worktrees)), [".work_plane-1", ".work_plane-2"])
        for name, value in (("WORKTREES_DIR", worktrees), ("RESULTS_DIR", tmp / "results"),
                            ("BUILD_TEMPLATES_DIR", tmp / "nothing"), ("ARDUPILOT_DIR", tmp / "no-repo"),
                            ("tests", {}), ("build_cache", {}), ("template_cache", {})):
            self.set_app(name, value)
        asyncio.run(app.startup())
        self.assertEqual(sorted(os.listdir(worktrees)), [])

    def test_template_configured_without_submodule_updates(self):
        '''a build template is configured with --no-submodule-update, so no
        waf build in a test's copy runs git on the git metadata every copy of
        the commit shares (R3)'''
        tmp = self.tmpdir()
        commands = []

        async def run_cmd(cmd, *args, **kwargs):
            commands.append(cmd)
            return 0, ""
        self.set_app("run_cmd", run_cmd)
        self.set_app("BUILD_TEMPLATES_DIR", tmp / "build_templates")
        self.set_app("build_cache", {})
        self.set_app("_build_failures", {})
        asyncio.run(app.get_or_create_build_template(COMMIT, "Plane", [], [], tmp / "templates" / "tpl-0"))
        self.assertIn(["python3", "./waf", "configure", "--board", "sitl", "--no-submodule-update"], commands)

    def test_startup_drops_templates_with_submodule_updates(self):
        '''the service drops the build templates configured with submodule
        updates, and any it cannot tell, when it starts: their copies' waf
        builds would run git on the shared metadata (R3). A build/c4che that
        is not UTF-8 is one it cannot tell (WP8 hostile fix, round 1).'''
        tmp = self.tmpdir()
        for name in ("worktrees", "results"):
            (tmp / name).mkdir()
        templates = {"bld-1111111111111111-plane": b"SUBMODULE_UPDATE = True\n",
                     "bld-2222222222222222-plane": b"SUBMODULE_UPDATE = False\n",
                     "bld-3333333333333333-plane": None,
                     "bld-4444444444444444-plane": b"SUBMODULE_UPDATE = False\n# \xff\n"}
        self.set_app("CLEAN_HOME", tmp / "clean-home")
        for name, cache in templates.items():
            c4che = tmp / "build_templates" / name / "build" / "c4che"
            c4che.mkdir(parents=True)
            if cache is not None:
                (c4che / "sitl_cache.py").write_bytes(b"BOARD = 'sitl'\n" + cache)
            self.write_lock(tmp / "build_templates" / name, dict(CLEAN_ENV, HOME=str(tmp / "clean-home")))
        for name, value in (("WORKTREES_DIR", tmp / "worktrees"), ("RESULTS_DIR", tmp / "results"),
                            ("BUILD_TEMPLATES_DIR", tmp / "build_templates"), ("ARDUPILOT_DIR", tmp / "no-repo"),
                            ("tests", {}), ("build_cache", {}), ("template_cache", {})):
            self.set_app(name, value)
        asyncio.run(app.startup())
        self.assertEqual(sorted(app.build_cache), ["2222222222222222"])
        self.assertEqual(os.listdir(tmp / "build_templates"), ["bld-2222222222222222-plane"])

    def test_namespace_failure_names_step(self):
        '''a step of the test's namespace fails: the test never starts, is an
        ERROR (not a verdict), and its log names the step and its errno (R1).
        The bind fails for real (the template is gone); unshare is made to fail
        with EPERM, as it does in a container without SYS_ADMIN.'''
        real_cdll = ctypes.CDLL

        def failing_unshare_libc(*args, **kwargs):
            def unshare(flags):
                ctypes.set_errno(errno.EPERM)
                return -1
            return types.SimpleNamespace(unshare=unshare, mount=real_cdll(*args, **kwargs).mount)

        cases = (("bind", "bld-gone-plane", real_cdll, "bind: [Errno 2] No such file or directory"),
                 ("unshare", "bld-0-plane", failing_unshare_libc, "unshare: [Errno 1] Operation not permitted"))
        for step, name, cdll, why in cases:
            with self.subTest(step=step):
                tmp = self.tmpdir()
                template = tmp / "build_templates" / name
                if step != "bind":
                    template.mkdir(parents=True)
                wt = tmp / "worktrees" / "plane-1"
                (wt / "Tools" / "autotest").mkdir(parents=True)
                (wt / "Tools" / "autotest" / "autotest.py").write_text('open("ran", "w").close()\n')

                async def copy(*args):
                    return wt
                self.stub_service(tmp, template, copy)
                self.record("plane-1")
                self.addCleanup(setattr, ctypes, "CDLL", real_cdll)
                ctypes.CDLL = cdll
                slots = app.sitl_instance_pool.qsize()
                with self.assertLogs(app.logger, "ERROR"):
                    self.run_tests("plane-1")
                ctypes.CDLL = real_cdll
                test = app.tests["plane-1"]
                self.assertEqual(test["state"], "ERROR")
                self.assertIn(f"\nUnexpected error: cannot start the test in its own namespace, with its copy at "
                              f"{template}: {why}\n", test["log"])
                self.assertFalse((wt / "ran").exists())
                self.assertEqual(app.sitl_instance_pool.qsize(), slots)

    @staticmethod
    def write_lock(template, environ):
        '''the lock file waf leaves at a build template's top, recording
        environ as the environment its configure ran in'''
        (template / LOCK).write_text(f"environ = {environ!r}\nhash = 0\n")

    def test_startup_drops_templates_configured_elsewhere(self):
        '''the service drops the build templates whose configure did not run
        in the clean environment, as waf recorded it, and any it cannot tell,
        when it starts: their builds may have run code from the service
        user's home (WP8 hostile fix). A lock file that is not UTF-8, or whose
        record ast cannot evaluate, is one it cannot tell (WP8 hostile fix,
        round 1).'''
        tmp = self.tmpdir()
        for name in ("worktrees", "results"):
            (tmp / name).mkdir()
        self.set_app("CLEAN_HOME", tmp / "clean-home")
        clean = dict(CLEAN_ENV, HOME=str(tmp / "clean-home"))
        service = dict(clean, HOME="/home/ardupilot", PYTHONPATH="/data/shared-ardupilot/Tools/autotest")
        templates = {"bld-1111111111111111-plane": clean, "bld-2222222222222222-plane": service,
                     "bld-3333333333333333-plane": dict(clean, MAVLINK_DIALECT="common"),
                     "bld-4444444444444444-plane": None,
                     "bld-5555555555555555-plane": b"environ = {'HOME': '\xff'}\n",
                     "bld-6666666666666666-plane": b"environ = {[]: 1}\n"}
        for name, environ in templates.items():
            c4che = tmp / "build_templates" / name / "build" / "c4che"
            c4che.mkdir(parents=True)
            (c4che / "sitl_cache.py").write_text("BOARD = 'sitl'\nSUBMODULE_UPDATE = False\n")
            if isinstance(environ, bytes):
                (tmp / "build_templates" / name / LOCK).write_bytes(environ)
            elif environ is not None:
                self.write_lock(tmp / "build_templates" / name, environ)
        for name, value in (("WORKTREES_DIR", tmp / "worktrees"), ("RESULTS_DIR", tmp / "results"),
                            ("BUILD_TEMPLATES_DIR", tmp / "build_templates"), ("ARDUPILOT_DIR", tmp / "no-repo"),
                            ("tests", {}), ("build_cache", {}), ("template_cache", {})):
            self.set_app(name, value)
        asyncio.run(app.startup())
        self.assertEqual(sorted(app.build_cache), ["1111111111111111"])
        self.assertEqual(os.listdir(tmp / "build_templates"), ["bld-1111111111111111-plane"])

    def use_clean_environment(self, tmp):
        '''until the test ends, the clean environment's home is in tmp, and
        its git config is ROOT_EMPTY_GITCONFIG'''
        self.set_app("CLEAN_HOME", tmp / "clean-home")
        self.set_app("CLEAN_GITCONFIG", ROOT_EMPTY_GITCONFIG)

    @staticmethod
    def clean_env(tmp):
        '''the whole environment of a process started in the clean
        environment that use_clean_environment(tmp) sets up'''
        return dict(CLEAN_ENV, HOME=str(tmp / "clean-home"), GIT_CONFIG_GLOBAL=ROOT_EMPTY_GITCONFIG)

    def service_environment(self, tmp):
        '''the service's environment as on the hostile replica: its user's
        home holds a planted ~/.pymavlink/mavextra.py, and variables point
        Python and pymavlink at other files. Returns the plant's marker file
        and the variables.'''
        home = tmp / "service-home"
        (home / ".pymavlink").mkdir(parents=True)
        marker = tmp / "plant-markers"
        (home / ".pymavlink" / "mavextra.py").write_text(PLANTED_MAVEXTRA % {"marker": str(marker)})
        variables = {"HOME": str(home), "PYTHONPATH": str(tmp / "shared" / "Tools" / "autotest"),
                     "PYTHONSTARTUP": str(home / ".pythonrc.py"), "MAVLINK_DIALECT": "common",
                     "XDG_CONFIG_HOME": str(home / ".config"), "XDG_CACHE_HOME": str(home / ".cache")}
        environment = mock.patch.dict(os.environ, variables)
        environment.start()
        self.addCleanup(environment.stop)
        return marker, variables

    def commit_repo(self, tmp, records):
        '''the service's shared repository: one commit, whose waf is
        RECORDING_WAF, with the suite listing's Tools/autotest stand-ins and
        a submodule whose store is in the repository's .git/modules, as the
        replica's are. The repository's post-checkout hook and the submodule
        store's are RECORDING_HOOK. Returns the repository and the commit.'''
        git = ["git", "-c", "user.name=test", "-c", "user.email=test@example.com",
               "-c", "protocol.file.allow=always", "-c", "init.defaultBranch=main"]

        def run(cwd, *args):
            return subprocess.run(git + list(args), cwd=cwd, check=True, capture_output=True, text=True).stdout

        sub, repo = tmp / "sub", tmp / "repo"
        for path in (sub, repo):
            path.mkdir()
            run(path, "init", "-q")
        (sub / "file").write_text("sub")
        run(sub, "add", "file")
        run(sub, "commit", "-qm", "sub")
        (repo / "Tools" / "autotest").mkdir(parents=True)
        (repo / "waf").write_text(RECORDING_WAF % {"records": str(records)})
        (repo / "Tools" / "autotest" / "autotest.py").write_text(LISTING_AUTOTEST)
        (repo / "Tools" / "autotest" / "vehicle_test_suite.py").write_text(LISTING_VEHICLE_TEST_SUITE)
        run(repo, "add", ".")
        run(repo, "submodule", "add", "-q", str(sub), "modules/sub")
        run(repo, "commit", "-qm", "repo")
        for hooks in (repo / ".git" / "hooks", repo / ".git" / "modules" / "modules" / "sub" / "hooks"):
            (hooks / "post-checkout").write_text(RECORDING_HOOK % {"records": str(records)})
            (hooks / "post-checkout").chmod(0o755)
        return repo, run(repo, "rev-parse", "HEAD").strip()

    def record_started(self):
        '''every process the service starts from now until the test ends, as
        (command, the environment it is given; None: the service's own)'''
        started = []
        real = asyncio.create_subprocess_exec

        async def recording(*cmd, **kwargs):
            started.append((list(cmd), kwargs.get("env")))
            return await real(*cmd, **kwargs)
        self.addCleanup(setattr, asyncio, "create_subprocess_exec", real)
        asyncio.create_subprocess_exec = recording
        return started

    def build_commit(self, tmp):
        '''in the service_environment, the service makes commit_repo's
        commit's source template, then its build template for Plane. Returns
        the source template, the records of its processes (name: what it
        recorded), the processes the service started, the plant's marker, and
        the service's variables.'''
        records = tmp / "records"
        for path in (records, tmp / "templates", tmp / "build_templates"):   # as ensure_repo makes them
            path.mkdir()
        repo, commit = self.commit_repo(tmp, records)
        marker, variables = self.service_environment(tmp)
        for name, value in (("ARDUPILOT_DIR", repo), ("TEMPLATES_DIR", tmp / "templates"),
                            ("BUILD_TEMPLATES_DIR", tmp / "build_templates"), ("template_cache", {}),
                            ("build_cache", {}), ("_build_failures", {})):
            self.set_app(name, value)
        self.use_clean_environment(tmp)
        started = self.record_started()

        async def build():
            template = await app.get_or_create_template(commit)
            await app.get_or_create_build_template(commit, "Plane", [], [], template)
            return template
        template = asyncio.run(build())
        seen = {path.name: json.loads(path.read_text()) for path in records.iterdir()}
        return template, seen, started, marker, variables

    def test_build_processes_see_clean_environment(self):
        '''the processes that make a commit's templates see the clean
        environment: git's checkouts (the template's, its submodule's) and
        waf's configure and build see the clean home as HOME and
        PYTHONNOUSERSITE=1, and none of the service's variables. Every process
        the service starts for them is given exactly that environment. The
        clean home is the service's own, read-only and still empty (WP8
        hostile fix).'''
        tmp = self.tmpdir()
        template, seen, started, marker, variables = self.build_commit(tmp)
        home = str(tmp / "clean-home")
        checkouts = {record["cwd"]: record["environ"] for name, record in seen.items() if name.startswith("git-")}
        self.assertEqual(sorted(checkouts), [str(template), str(template / "modules" / "sub")])
        processes = dict(checkouts, configure=seen["waf-configure.json"], build=seen["waf-plane.json"])
        for process, environ in processes.items():
            with self.subTest(process=process):
                self.assertEqual((environ.get("HOME"), environ.get("PYTHONNOUSERSITE")), (home, "1"))
                self.assertEqual(sorted(set(environ) & set(variables) - {"HOME"}), [])
        for process in ("configure", "build"):
            self.assertEqual(processes[process], self.clean_env(tmp))
        self.assertEqual([cmd for cmd, env in started if env != self.clean_env(tmp)], [])
        self.assertIn(["python3", "-m", "compileall", "-q", "-j", "4", "Tools/autotest", "libraries/AP_HAL_SITL"],
                      [cmd for cmd, env in started])
        mode = os.lstat(home)
        self.assertEqual((stat.S_ISDIR(mode.st_mode), mode.st_uid, stat.S_IMODE(mode.st_mode), os.listdir(home)),
                         (True, os.getuid(), 0o500, []))

    def test_clean_environment_is_the_default(self):
        '''a process the service starts runs in the clean environment unless
        the call says why it keeps the service's own, so a new call site that
        runs the repository's code cannot inherit the service's environment by
        omission (WP8 hostile fix, round 1)'''
        tmp = self.tmpdir()
        marker, variables = self.service_environment(tmp)
        self.use_clean_environment(tmp)
        show = ["python3", "-c", "import json, os; print(json.dumps(dict(os.environ)))"]
        rc, out = asyncio.run(app.run_cmd(show))
        self.assertEqual((rc, json.loads(out)), (0, self.clean_env(tmp)))
        for reason in (app.SHARED_REPO_GIT, app.SUDO_MOUNT):
            with self.subTest(keep_env=reason):
                rc, out = asyncio.run(app.run_cmd(show, keep_env=reason))
                self.assertEqual((rc, {name: json.loads(out).get(name) for name in variables}), (0, variables))

    def test_clean_spawn_needs_root_gitconfig(self):
        '''nothing starts in the clean environment unless its git config,
        with RT-150's URL rewrites, is a regular file of root's and not a link:
        git runs with a missing GIT_CONFIG_GLOBAL as if it were empty, so RT-150
        would degrade without a word. Missing, the service user's, a link to
        root's file, or a directory of root's, it is refused before anything
        starts, as is a clean home with a file in it. A test whose build is
        refused so is an infrastructure ERROR, not a build FAILURE, and no
        build failure is recorded (WP8 hostile fix, round 1).'''
        self.assertEqual(app.CLEAN_GITCONFIG, CLEAN_ENV["GIT_CONFIG_GLOBAL"])
        tmp = self.tmpdir()
        self.use_clean_environment(tmp)
        mine, link = tmp / "gitconfig", tmp / "link"
        mine.write_text("")
        link.symlink_to(ROOT_EMPTY_GITCONFIG)
        started = self.record_started()
        for name, path in (("missing", tmp / "missing"), ("the service user's", mine), ("a link to root's", link),
                           ("a directory of root's", Path("/etc"))):
            with self.subTest(gitconfig=name):
                self.set_app("CLEAN_GITCONFIG", str(path))
                with self.assertRaisesRegex(Exception, "^" + re.escape(f"{path}, the git config with RT-150's URL")):
                    asyncio.run(app.run_cmd(["true"]))
        self.set_app("CLEAN_GITCONFIG", ROOT_EMPTY_GITCONFIG)
        self.assertEqual(asyncio.run(app.run_cmd(["true"])), (0, ""))
        home = tmp / "clean-home"
        home.chmod(0o700)
        (home / ".pymavlink").mkdir()
        with self.assertRaisesRegex(Exception, "^" + re.escape(f"{home}, the HOME of the repository's code, is not empty")):
            asyncio.run(app.run_cmd(["true"]))
        home.chmod(0o700)
        (home / ".pymavlink").rmdir()
        self.assertEqual(started, [(["true"], self.clean_env(tmp))])
        # a test whose build template is to be made: the build's first step is refused
        self.set_app("CLEAN_GITCONFIG", str(tmp / "missing"))
        build = app.get_or_create_build_template

        async def copy(*args):
            raise AssertionError("the test got a copy")
        self.stub_service(tmp, tmp / "unused", copy)
        for name, value in (("get_or_create_build_template", build), ("BUILD_TEMPLATES_DIR", tmp / "build_templates"),
                            ("build_cache", {}), ("_build_failures", {})):
            self.set_app(name, value)
        self.record("plane-1")
        with self.assertLogs(app.logger, "ERROR"):
            self.run_tests("plane-1")
        test = app.tests["plane-1"]
        self.assertEqual(test["state"], "ERROR")
        self.assertIn(f"\nUnexpected error: {tmp / 'missing'}, the git config with RT-150's URL rewrites", test["log"])
        self.assertEqual(app._build_failures, {})

    def test_gitconfig_mode(self):
        '''the git config with RT-150's URL rewrites must also be writable by
        root alone and readable by the service user: root's file at mode 0600,
        0640, 0664 or 0666 is refused, and at 0644 accepted. Git in the clean
        environment skips a file it cannot read without a word, and a file its
        group or others can write could lose its rewrites. The file's lstat is
        made up: root's regular file, at each mode (WP8 hostile fix, follow-up
        2).'''
        self.set_app("CLEAN_GITCONFIG", ROOT_EMPTY_GITCONFIG)
        real = os.lstat(ROOT_EMPTY_GITCONFIG)
        prefix = "^" + re.escape(f"{ROOT_EMPTY_GITCONFIG}, the git config with RT-150's URL rewrites")
        for mode, refused in ((0o600, True), (0o640, True), (0o664, True), (0o666, True), (0o644, False)):
            with self.subTest(mode=oct(mode)):
                found = os.stat_result((stat.S_IFREG | mode, *real[1:4], 0, 0, *real[6:10]))
                with mock.patch.object(app.os, "lstat", lambda path, found=found: found):
                    if refused:
                        with self.assertRaisesRegex(Exception, prefix):
                            app._check_clean_gitconfig()
                    else:
                        app._check_clean_gitconfig()

    def test_gitconfig_directory(self):
        '''the git config's own directory must be root's and writable by root
        alone, or the service user could replace the file between the check
        and git's read: a directory its group or others can write, or one of
        another user's, is refused, and root's 0755 directory is accepted. The
        directory's stat is made up (WP8 hostile fix, follow-up 2, fix round
        2).'''
        self.set_app("CLEAN_GITCONFIG", ROOT_EMPTY_GITCONFIG)
        parent = os.path.dirname(ROOT_EMPTY_GITCONFIG)
        real, real_stat = os.stat(parent), os.stat
        prefix = "^" + re.escape(f"{ROOT_EMPTY_GITCONFIG}, the git config with RT-150's URL rewrites")
        for mode, uid, refused in ((0o775, 0, True), (0o757, 0, True), (0o755, 999, True), (0o755, 0, False)):
            with self.subTest(mode=oct(mode), uid=uid):
                held = os.stat_result((stat.S_IFDIR | mode, *real[1:4], uid, 0, *real[6:10]))

                def fake(path, *args, held=held, **kwargs):
                    return held if os.fspath(path) == parent else real_stat(path, *args, **kwargs)
                with mock.patch.object(app.os, "stat", fake):
                    if refused:
                        with self.assertRaisesRegex(Exception, prefix):
                            app._check_clean_gitconfig()
                    else:
                        app._check_clean_gitconfig()

    def test_shared_repo_git_needs_root_gitconfig(self):
        '''git on the shared repo keeps the service's environment, and reads
        RT-150's URL rewrites from the same root file as its system config
        (GIT_CONFIG_SYSTEM), and through its global config's include; git runs
        as if a missing system config, or a missing include, were empty. So it
        starts only on the clean environment's check: a missing git config,
        the service user's, or a link to root's file is refused before
        anything starts, and root's file is accepted. sudo mount and umount
        run no git and are not checked (WP8 hostile fix, follow-up).'''
        tmp = self.tmpdir()
        mine, link = tmp / "gitconfig", tmp / "link"
        mine.write_text("")
        link.symlink_to(ROOT_EMPTY_GITCONFIG)
        started = self.record_started()
        for name, path in (("missing", tmp / "missing"), ("the service user's", mine), ("a link to root's", link)):
            with self.subTest(gitconfig=name):
                self.set_app("CLEAN_GITCONFIG", str(path))
                with self.assertRaisesRegex(Exception, "^" + re.escape(f"{path}, the git config with RT-150's URL")):
                    asyncio.run(app.run_cmd(["true"], keep_env=app.SHARED_REPO_GIT))
                self.assertEqual(asyncio.run(app.run_cmd(["true"], keep_env=app.SUDO_MOUNT)), (0, ""))
        self.set_app("CLEAN_GITCONFIG", ROOT_EMPTY_GITCONFIG)
        self.assertEqual(asyncio.run(app.run_cmd(["true"], keep_env=app.SHARED_REPO_GIT)), (0, ""))
        sudo = dict(os.environ, PATH=app.SYSTEM_PATH)
        git = dict(sudo, GIT_CONFIG_SYSTEM=ROOT_EMPTY_GITCONFIG)
        self.assertEqual(started, [(["true"], sudo)] * 3 + [(["true"], git)])

    def test_service_tools_resolve_from_the_system(self):
        '''git on the shared repo and sudo mount run from the system's own
        directories, never through the shared repo's Tools/autotest, which
        comes first on the service's PATH: a `git` and a `sudo` planted first
        on it are not run, by run_cmd or by the clean-up's subprocess.run
        (WP8 hostile fix, final round).'''
        tmp = self.tmpdir()
        planted, marker = tmp / "Tools" / "autotest", tmp / "planted-ran"
        planted.mkdir(parents=True)
        for name in ("git", "sudo"):
            (planted / name).write_text(f"#!/bin/sh\necho {name} >> {marker}\n")
            (planted / name).chmod(0o755)
        self.set_app("CLEAN_GITCONFIG", ROOT_EMPTY_GITCONFIG)
        environment = mock.patch.dict(os.environ, {"PATH": f"{planted}:{os.environ['PATH']}"})
        environment.start()
        self.addCleanup(environment.stop)
        rc, git = asyncio.run(app.run_cmd(["git", "--version"], keep_env=app.SHARED_REPO_GIT))
        rc, sudo = asyncio.run(app.run_cmd(["sudo", "-V"], keep_env=app.SUDO_MOUNT))
        cleanup = subprocess.run(["sudo", "-V"], env=app._spawn_env(app.SUDO_MOUNT), capture_output=True, text=True)
        self.assertEqual(self.markers(marker), "")
        # run_cmd merges stderr, where sudo warns first when the container's hostname does not resolve
        self.assertTrue(git.startswith("git version "), git)
        self.assertIn("\nSudo version ", "\n" + sudo)
        self.assertTrue(cleanup.stdout.startswith("Sudo version "), cleanup.stdout)

    def test_shared_repo_git_loads_gitconfig(self):
        '''git on the shared repo reads the git config with RT-150's URL
        rewrites as its system config, so it rewrites a jack7169 URL to the
        dead path even when the service user's ~/.gitconfig has lost its
        include of that file. Real git with no network: only git's file transport is
        allowed, so an https URL left as is would be refused, never fetched.
        The git config is the test's own file, so its check is passed over
        (WP8 hostile fix, follow-up 2).'''
        tmp = self.tmpdir()
        home = tmp / "home"
        home.mkdir()
        (home / ".gitconfig").write_text("[user]\n\tname = no include here\n")
        config = tmp / "gitconfig"
        config.write_text('[url "file:///nonexistent/blocked-by-RT-150/"]\n\tinsteadOf = https://github.com/jack7169/\n')
        self.set_app("CLEAN_GITCONFIG", str(config))
        self.set_app("_check_clean_gitconfig", lambda: None)
        environment = mock.patch.dict(os.environ, {"HOME": str(home), "XDG_CONFIG_HOME": str(home / ".config"),
                                                   "GIT_CONFIG_NOSYSTEM": "1", "GIT_ALLOW_PROTOCOL": "file"})
        environment.start()
        self.addCleanup(environment.stop)
        rc, out = asyncio.run(app.run_cmd(["git", "ls-remote", "https://github.com/jack7169/other"],
                                          keep_env=app.SHARED_REPO_GIT))
        self.assertNotEqual(rc, 0)
        self.assertIn("'/nonexistent/blocked-by-RT-150/other' does not appear to be a git repository", out)

    @staticmethod
    def nested_submodules(tmp):
        '''stores of three repositories: outer has a submodule at a jack7169
        URL (middle), which has one at another (inner, depth 2). Also a scratch
        git config with RT-150-style rewrites, mapping the jack7169 account to
        the stores and allowing git's file transport for submodules, and a
        scratch home whose ~/.gitconfig has no include. Returns outer, the git
        config, the home and the file depth 2 checks out.'''
        git = ["git", "-c", "user.name=test", "-c", "user.email=test@example.com", "-c", "init.defaultBranch=main"]

        def run(cwd, *args):
            return subprocess.run(git + list(args), cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()

        stores = tmp / "stores"
        for name in ("inner", "middle", "outer"):
            (stores / name).mkdir(parents=True)
            run(stores / name, "init", "-q")
        (stores / "inner" / "inner.txt").write_text("depth 2")
        run(stores / "inner", "add", "inner.txt")
        run(stores / "inner", "commit", "-qm", "inner")
        for parent, child in (("middle", "inner"), ("outer", "middle")):
            sha = run(stores / child, "rev-parse", "HEAD")
            (stores / parent / ".gitmodules").write_text(
                f'[submodule "{child}"]\n\tpath = {child}\n\turl = https://github.com/jack7169/{child}\n')
            run(stores / parent, "update-index", "--add", "--cacheinfo", f"160000,{sha},{child}")
            run(stores / parent, "add", ".gitmodules")
            run(stores / parent, "commit", "-qm", parent)
        config = tmp / "gitconfig"
        config.write_text(f'[url "file://{stores}/"]\n\tinsteadOf = https://github.com/jack7169/\n'
                          '[protocol "file"]\n\tallow = always\n')
        home = tmp / "home"
        home.mkdir()
        (home / ".gitconfig").write_text("[user]\n\tname = no include here\n")
        return stores / "outer", config, home, stores / "outer" / "middle" / "inner" / "inner.txt"

    def test_shared_repo_git_rewrites_nested_submodules(self):
        '''git on the shared repo keeps RT-150's URL rewrites through
        submodule recursion: `submodule update --init --recursive` checks out
        a submodule at a jack7169 URL whose own submodule, at depth 2, is at
        another, both rewritten to local stores, with no include in
        ~/.gitconfig. git-submodule clears GIT_CONFIG_COUNT before it recurses.
        Real git with no network: only git's file transport is allowed, so a
        URL left as https would be refused, never fetched. The git config is
        the test's own file, so its check is passed over (WP8 hostile fix,
        follow-up 2, fix round 2).'''
        tmp = self.tmpdir()
        repo, config, home, deepest = self.nested_submodules(tmp)
        self.set_app("CLEAN_GITCONFIG", str(config))
        self.set_app("_check_clean_gitconfig", lambda: None)
        environment = mock.patch.dict(os.environ, {"HOME": str(home), "XDG_CONFIG_HOME": str(home / ".config"),
                                                   "GIT_ALLOW_PROTOCOL": "file"})
        environment.start()
        self.addCleanup(environment.stop)
        rc, out = asyncio.run(app.run_cmd(["git", "submodule", "update", "--init", "--recursive"], cwd=repo,
                                          keep_env=app.SHARED_REPO_GIT))
        self.assertEqual((rc, deepest.exists()), (0, True), out)

    def test_clean_env_git_rewrites_nested_submodules(self):
        '''the clean environment's git config, GIT_CONFIG_GLOBAL, survives
        submodule recursion: git-submodule clears only what `git rev-parse
        --local-env-vars` lists, and GIT_CONFIG_GLOBAL is not on that list.
        So the same depth-2 checkout works in it. Only git's file transport
        is allowed here too (WP8 hostile fix, follow-up 2, fix round 2).'''
        tmp = self.tmpdir()
        repo, config, home, deepest = self.nested_submodules(tmp)
        self.set_app("CLEAN_HOME", tmp / "clean-home")
        self.set_app("CLEAN_GITCONFIG", str(config))
        self.set_app("_check_clean_gitconfig", lambda: None)
        clean = app._clean_env
        self.set_app("_clean_env", lambda: {**clean(), "GIT_ALLOW_PROTOCOL": "file"})
        rc, out = asyncio.run(app.run_cmd(["git", "submodule", "update", "--init", "--recursive"], cwd=repo))
        self.assertEqual((rc, deepest.exists()), (0, True), out)

    def test_test_process_has_no_user_site(self):
        '''a test's own process starts with PYTHONNOUSERSITE=1: its Python
        would otherwise run the .pth files and usercustomize in the service
        user's user site-packages before its autotest.py re-execs under
        harness_env. A usercustomize planted there leaves no marker (WP8
        hostile fix, round 1).'''
        tmp = self.tmpdir()
        marker, variables = self.service_environment(tmp)
        site = Path(variables["HOME"], ".local", "lib", f"python{sys.version_info[0]}.{sys.version_info[1]}",
                    "site-packages")
        site.mkdir(parents=True)
        (site / "usercustomize.py").write_text(PLANTED_MAVEXTRA % {"marker": str(marker)})
        wt = tmp / "worktrees" / "plane-1"
        (wt / "Tools" / "autotest").mkdir(parents=True)
        (wt / "Tools" / "autotest" / "autotest.py").write_text(USER_SITE_AUTOTEST)
        template = tmp / "build_templates" / "bld-0-plane"
        template.mkdir(parents=True)

        async def copy(*args):
            return wt
        self.stub_service(tmp, template, copy)
        self.record("plane-1")
        self.run_tests("plane-1")
        self.assertEqual(self.markers(marker), "")
        self.assertEqual(self.seen(app.tests["plane-1"]), {"PYTHONNOUSERSITE": "1", "flag": 1})
        subprocess.run([sys.executable, "-c", "pass"], check=True)      # the plant is live
        self.assertEqual(self.markers(marker), "['-c']\n")

    @staticmethod
    def markers(marker):
        '''the programs that loaded the plant, one per line'''
        return marker.read_text() if marker.exists() else ""

    def test_build_does_not_import_home_plant(self):
        '''a ~/.pymavlink/mavextra.py planted in the service user's home is
        not imported by a commit's build, whose waf imports dronecan and so
        pymavlink, which loads it from $HOME. The plant is live: a process in
        the service's environment that imports dronecan loads it (WP8 hostile
        fix).'''
        tmp = self.tmpdir()
        template, seen, started, marker, variables = self.build_commit(tmp)
        self.assertEqual(sorted(name for name in seen if name.startswith("waf-")),
                         ["waf-configure.json", "waf-plane.json"])
        self.assertEqual(self.markers(marker), "")
        subprocess.run([sys.executable, "-c", "import dronecan"], check=True)
        self.assertEqual(self.markers(marker), "['-c']\n")

    def test_suite_listing_does_not_import_home_plant(self):
        '''the service's suite listing, which runs the shared repository's
        autotest.py and so pymavlink, is given the clean environment and does
        not import a ~/.pymavlink/mavextra.py planted in the service user's
        home (WP8 hostile fix)'''
        tmp = self.tmpdir()
        records = tmp / "records"
        records.mkdir()
        repo, commit = self.commit_repo(tmp, records)
        marker, variables = self.service_environment(tmp)
        self.set_app("ARDUPILOT_DIR", repo)
        self.use_clean_environment(tmp)
        started = self.record_started()

        async def listing():
            return (await app._get_subtests("Plane"), await app.list_test_vehicles(), await app.list_test_suites())
        self.assertEqual(asyncio.run(listing()), (["Fake"], {"vehicles": ["Plane"]}, {"suites": ["test.Plane"]}))
        self.assertEqual(self.markers(marker), "")
        self.assertEqual([env for cmd, env in started], [self.clean_env(tmp)] * 3)


if __name__ == "__main__":
    unittest.main()

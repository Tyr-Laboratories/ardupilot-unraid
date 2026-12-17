# AP_FLAKE8_CLEAN
'''
Unit tests for the autotest service's test runner: the exit-code mapping, the
clean-up of a test's processes however it ends (RT-174), and the test's copy
at its build template's path, so that waf builds in it (WP8a).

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
import shutil
import signal
import subprocess
import tempfile
import time
import types
import unittest
from pathlib import Path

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
        builds would run git on the shared metadata (R3)'''
        tmp = self.tmpdir()
        for name in ("worktrees", "results"):
            (tmp / name).mkdir()
        templates = {"bld-1111111111111111-plane": "SUBMODULE_UPDATE = True\n",
                     "bld-2222222222222222-plane": "SUBMODULE_UPDATE = False\n",
                     "bld-3333333333333333-plane": None}
        for name, cache in templates.items():
            c4che = tmp / "build_templates" / name / "build" / "c4che"
            c4che.mkdir(parents=True)
            if cache is not None:
                (c4che / "sitl_cache.py").write_text(f"BOARD = 'sitl'\n{cache}")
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


if __name__ == "__main__":
    unittest.main()

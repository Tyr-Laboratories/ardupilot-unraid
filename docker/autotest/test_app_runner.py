# AP_FLAKE8_CLEAN
'''
Unit tests for the autotest service's test runner: the exit-code mapping and
the clean-up of a test's processes however it ends (RT-174).

Run them from the repository root with the image's python3, which has the
service's dependencies, under an init that reaps orphans:

docker run --rm --init --entrypoint python3 -v "$PWD/docker/autotest:/t:ro" \
    -w /t ap-build-local:latest -m unittest test_app_runner
'''
import asyncio
import os
import shutil
import signal
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

import app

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
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        test_id, commit = "plane-1", "0" * 40
        wt = tmp / "worktrees" / test_id
        (wt / "Tools" / "autotest").mkdir(parents=True)
        (wt / "Tools" / "autotest" / "autotest.py").write_text(script)
        shutil.copy2("/bin/sleep", wt / "sitl")

        def returning(value):
            async def fake(*args, **kwargs):
                return value
            return fake

        # no git, templates, builds or overlay mounts: the runner gets wt as the test's copy
        self.set_app("WORKTREES_DIR", tmp / "worktrees")
        self.set_app("RESULTS_DIR", tmp / "results")
        self.set_app("tests", {test_id: {
            "test_id": test_id, "batch_id": None, "vehicle": "Plane", "test": "test.Plane.Fake",
            "remote": "tyr-laboratories", "ref": "main", "commit": commit,
            "waf_configure_args": [], "waf_build_args": [], "state": "PENDING",
            "created_at": time.time(), "finished_at": None, "log": "", "_log_flushed_len": 0,
            "task": None, "process": None, "worktree": None}})
        self.set_app("ensure_repo", returning(None))
        self.set_app("commit_is_local", returning((True, commit)))
        self.set_app("get_or_create_template", returning(tmp))
        self.set_app("get_or_create_build_template", returning(tmp))
        self.set_app("create_test_copy", returning(wt))
        self.set_app("collect_artifacts", lambda *args: None)
        self.set_app("cleanup_test_copy", lambda *args: None)
        kills = []

        def kill(tid, proc, real=app._kill_test_processes):
            kills.append((tid, app.sitl_instance_pool.qsize()))
            real(tid, proc)
        self.set_app("_kill_test_processes", kill)

        slots = app.sitl_instance_pool.qsize()
        asyncio.run(app.run_test_async(test_id, "Plane", "test.Plane.Fake", "tyr-laboratories", "main",
                                       [], [], commit=commit))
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


if __name__ == "__main__":
    unittest.main()

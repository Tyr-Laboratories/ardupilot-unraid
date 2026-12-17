# AP_FLAKE8_CLEAN
'''
Unit tests for the autotest service's test runner: the exit-code mapping and
the clean-up of a finished or cancelled test's processes (RT-174).

Run them from the repository root with the image's python3, which has the
service's dependencies, under an init that reaps orphans:

docker run --rm --init --entrypoint python3 -v "$PWD/docker/autotest:/t:ro" \
    -w /t ap-build-local:latest -m unittest test_app_runner
'''
import os
import shutil
import signal
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

import app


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
        deadline = time.monotonic() + 10
        while True:
            try:
                os.kill(g, 0)
            except ProcessLookupError:
                break
            self.assertLess(time.monotonic(), deadline, f"pid {g} still alive")
            time.sleep(0.1)
        self.assertIsNone(s.poll())

        app._kill_test_processes("plane-1", p)
        self.assertIsNone(s.poll())


if __name__ == "__main__":
    unittest.main()

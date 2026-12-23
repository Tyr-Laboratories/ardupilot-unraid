# AP_FLAKE8_CLEAN
'''
Unit tests for replica.py, against a fake autotest API on 127.0.0.1 and a
fake docker that runs replica.py's `docker exec <container> sh -c <script>`
scripts on the host with /data/ mapped to a temporary directory.

    python3 -m unittest discover -s docker/local/determinism/tests -t docker/local/determinism
'''

import contextlib
import http.server
import io
import json
import os
import shutil
import subprocess
import tempfile
import threading
import unittest
from unittest import mock

import replica
from tests import gitenv

A, B = "test.Plane.A", "test.Plane.B"
SHA = "a" * 40
UPDATE_OK = "Fetch tyr-laboratories: OK\nCheckout tyr-laboratories/fcpm/x: OK\nSubmodules: OK\nHEAD: 0123456 x"

FAKE_DOCKER = '''#!/bin/sh
echo "$2" >> "{root}/docker.log"
exec sh -c "$(printf '%s' "$5" | sed 's#/data/#{root}/#g')"
'''


class FakeAPI(http.server.ThreadingHTTPServer):
    '''The parts of the replica's REST API that replica.py uses. Logs every
    request as (method, path below /autotest/api/, JSON body or None).'''

    def __init__(self):
        super().__init__(("127.0.0.1", 0), FakeHandler)
        self.url = f"http://127.0.0.1:{self.server_port}/autotest/api/"
        self.requests = []
        self.status = []
        self.status_default = {"running_count": 0, "repo_exists": True}
        self.update_output = UPDATE_OK
        self.tests = []
        self.batch_ids = []
        self.extra_batch_ids = []

    def posts(self):
        return [(path, body) for method, path, body in self.requests if method == "POST"]


class FakeHandler(http.server.BaseHTTPRequestHandler):

    def log_message(self, *args):
        pass

    def _reply(self, obj):
        data = json.dumps(obj).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        api, path = self.server, self.path.removeprefix("/autotest/api/")
        api.requests.append(("GET", path, None))
        if path == "status":
            self._reply(api.status.pop(0) if api.status else api.status_default)
        elif path == "batches":
            self._reply([{"batch_id": b} for b in api.batch_ids + api.extra_batch_ids])
        elif path.startswith("batches/"):
            self._reply({"batch_id": path.split("/", 1)[1], "complete": True, "tests": api.tests})
        else:
            self.send_error(404)

    def do_POST(self):
        api, path = self.server, self.path.removeprefix("/autotest/api/")
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        api.requests.append(("POST", path, body))
        if path == "git/update":
            self._reply({"status": "ok", "output": api.update_output})
        elif path == "tests/batch":
            batch_id = body.get("batch_id") or "b1"
            api.batch_ids.append(batch_id)
            self._reply({"batch_id": batch_id, "submitted": [], "count": 2})
        else:
            self.send_error(404)


def files_under(top):
    return sorted(os.path.relpath(os.path.join(d, name), top)
                  for d, _, names in os.walk(top) for name in names)


def read(path):
    with open(path, encoding="utf-8") as f:
        return f.read()


class ReplicaTest(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp)
        self.api = FakeAPI()
        threading.Thread(target=self.api.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
        self.addCleanup(self.api.server_close)
        self.addCleanup(self.api.shutdown)
        docker = os.path.join(self.tmp, "docker")
        with open(docker, "w") as f:
            f.write(FAKE_DOCKER.format(root=self.tmp))
        os.chmod(docker, 0o755)
        for name, value in (("API", self.api.url), ("DOCKER", docker), ("POLL_S", 0.05)):
            patcher = mock.patch.object(replica, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def main(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = replica.main(list(argv))
        return rc, out.getvalue(), err.getvalue()

    def write(self, relpath, data=b"x"):
        path = os.path.join(self.tmp, relpath)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as f:
            f.write(data)

    def make_results(self):
        '''The service's results directories for A (plane-1) and B (plane-2).'''
        self.write("autotest-results/plane-1/test.log", b"log A")
        self.write("autotest-results/plane-1/meta.json", b"{}")
        self.write("autotest-results/plane-1/ArduPlane-A.txt", b"buildlog A")
        self.write("autotest-results/plane-1/dataflash/00000001.BIN", b"\xa3\x95BIN")
        self.write("autotest-results/plane-2/test.log", b"log B")

    def test_run_wait_states(self):
        self.api.tests = [{"test": B, "state": "FAILURE", "test_id": "plane-2"},
                          {"test": A, "state": "SUCCESS", "test_id": "plane-1"}]
        rc, out, err = self.main("run", "--vehicle", "Plane", "--tests", f"{A},{B}",
                                 "--ref", "fcpm/x", "--commit", SHA, "--wait")
        self.assertEqual(rc, 1)
        self.assertEqual(out, f"{A}\tSUCCESS\n{B}\tFAILURE\n")
        self.assertEqual(err, "replica.py: batch b1 submitted (2 tests)\n")
        self.assertEqual(self.api.posts(), [("tests/batch", {
            "vehicle": "Plane", "tests": [A, B], "remote": "tyr-laboratories",
            "ref": "fcpm/x", "commit": SHA})])

    def test_run_wait_worktrees_gone(self):
        worktree = os.path.join(self.tmp, "autotest-workdir", "worktrees", "plane-1")
        os.makedirs(worktree)
        self.api.tests = [{"test": A, "state": "SUCCESS", "test_id": "plane-1"}]
        timer = threading.Timer(0.3, shutil.rmtree, (worktree,))
        timer.start()
        self.addCleanup(timer.cancel)
        rc, out, _ = self.main("--container", "c1", "run", "--vehicle", "Plane", "--tests", A,
                               "--ref", SHA, "--commit", SHA, "--batch-id", "bX", "--wait")
        self.assertEqual(rc, 0)
        self.assertFalse(os.path.exists(worktree), "returned before the worktree was gone")
        self.assertEqual(out, f"{A}\tSUCCESS\n")
        body = self.api.posts()[0][1]
        self.assertEqual((body["ref"], body["batch_id"]), (SHA, "bX"))
        containers = read(os.path.join(self.tmp, "docker.log")).split()
        self.assertGreater(len(containers), 1)
        self.assertEqual(set(containers), {"c1"})

    def test_usage_errors(self):
        for tests, commit in ((A, "abc1234"), ("test.Plane", SHA)):
            with self.subTest(tests=tests, commit=commit):
                rc, _, _ = self.main("run", "--vehicle", "Plane", "--tests", tests,
                                     "--ref", "fcpm/x", "--commit", commit)
                self.assertEqual(rc, 2)
        self.assertEqual(self.api.posts(), [])

    def test_update(self):
        rc, out, _ = self.main("update")
        self.assertEqual(rc, 0)
        self.assertIn("Fetch tyr-laboratories: OK", out)
        self.assertEqual(self.api.posts(), [("git/update", {
            "remote_name": "tyr-laboratories", "ref": "fcpm/determinism-fix-20261216"})])
        self.api.update_output = "Fetch tyr-laboratories: FAILED\nfatal: couldn't find remote ref\nHEAD: 0123456 x"
        rc, _, _ = self.main("update")
        self.assertEqual(rc, 1)

    def test_fetch_layout(self):
        self.make_results()
        self.api.tests = [{"test": A, "state": "SUCCESS", "test_id": "plane-1"},
                          {"test": B, "state": "ERROR", "test_id": "plane-2"}]
        dest = os.path.join(self.tmp, "o")
        rc, _, _ = self.main("fetch", "b1", "--dest", dest)
        self.assertEqual(rc, 0)
        self.assertEqual(sorted(os.listdir(dest)), ["Plane.A", "Plane.B", "verdicts.tsv"])
        self.assertEqual(files_under(os.path.join(dest, "Plane.A")),
                         ["ArduPlane-A.txt", "dataflash/00000001.BIN", "meta.json", "test.log"])
        with open(os.path.join(dest, "Plane.A", "dataflash", "00000001.BIN"), "rb") as f:
            self.assertEqual(f.read(), b"\xa3\x95BIN")
        self.assertEqual(read(os.path.join(dest, "verdicts.tsv")),
                         f"{A}\tSUCCESS\tplane-1\n{B}\tERROR\tplane-2\n")
        os.remove(os.path.join(self.tmp, "autotest-results", "plane-2", "test.log"))
        rc, _, _ = self.main("fetch", "b1", "--dest", os.path.join(self.tmp, "o2"))
        self.assertEqual(rc, 1)

    def test_desktop(self):
        fetched = os.path.join(self.tmp, "fetched")
        self.write("fetched/Plane.A/test.log", b"log A")
        self.write("fetched/Plane.A/dataflash/00000001.BIN", b"1" * 10)
        self.write("fetched/Plane.A/dataflash/00000002.BIN", b"2" * 20)
        self.write("fetched/Plane.B/test.log", b"log B")
        self.write("fetched/verdicts.tsv", f"{A}\tSUCCESS\tplane-1\n{B}\tFAILURE\tplane-2\n".encode())
        desk = os.path.join(self.tmp, "desk")
        lane1 = os.path.join(desk, "lane1")
        rc, _, _ = self.main("desktop", fetched, lane1, "--lane", "first lane")
        self.assertEqual(rc, 0)
        self.assertEqual(os.path.getsize(os.path.join(lane1, "GREEN", "Plane.A.BIN")), 20)
        self.assertEqual(read(os.path.join(lane1, "GREEN", "Plane.A.txt")), "log A")
        self.assertEqual(read(os.path.join(lane1, "RED", "Plane.B.txt")), "log B")
        self.assertFalse(os.path.exists(os.path.join(lane1, "RED", "Plane.B.BIN")))
        self.assertEqual(sorted(os.listdir(lane1)), ["GREEN", "RED"])
        readme = os.path.join(desk, "README.md")
        for text in ("## lane1", "first lane", "GREEN 1, RED 1"):
            self.assertIn(text, read(readme))
        rc, _, _ = self.main("desktop", fetched, os.path.join(desk, "lane2"), "--lane", "second lane")
        self.assertEqual(rc, 0)
        self.assertIn("## lane1", read(readme))
        self.assertIn("## lane2", read(readme))
        # equal-size BINs: the later name wins; a test without test.log gets no .txt
        self.write("tie/Plane.C/dataflash/00000003.BIN", b"3" * 5)
        self.write("tie/Plane.C/dataflash/00000004.BIN", b"4" * 5)
        tie = os.path.join(self.tmp, "tie-desk")
        self.assertEqual(replica.desktop_export(os.path.join(self.tmp, "tie"), {"Plane.C": "ERROR"}, tie), (0, 1))
        self.assertEqual(sorted(os.listdir(os.path.join(tie, "RED"))), ["Plane.C.BIN"])
        self.assertEqual(read(os.path.join(tie, "RED", "Plane.C.BIN")), "4" * 5)

    def test_check(self):
        runs, desk = os.path.join(self.tmp, "runs"), os.path.join(self.tmp, "desk")
        env = mock.patch.dict(os.environ, {"DETFIX_RUNS": runs, "DETFIX_DESK": desk})
        env.start()
        self.addCleanup(env.stop)
        self.make_results()
        self.api.tests = [{"test": A, "state": "SUCCESS", "test_id": "plane-1"},
                          {"test": B, "state": "FAILURE", "test_id": "plane-2"}]
        check = ("check", "--tests", f"{A},{B}", "--lane", "slice", "--commit", SHA)
        rc, out, _ = self.main(*check)
        self.assertEqual(rc, 1)
        self.assertEqual(out, f"{A}\tSUCCESS\n{B}\tFAILURE\ndelivered: {desk}/chk-aaaaaaaaaa-1\n")
        self.assertEqual([path for path, _ in self.api.posts()], ["git/update", "tests/batch"])
        self.assertEqual(self.api.posts()[1][1]["batch_id"], "chk-aaaaaaaaaa-1")
        self.assertIn("slice", read(os.path.join(desk, "README.md")))
        self.assertTrue(os.path.isfile(os.path.join(runs, "chk-aaaaaaaaaa-1", "Plane.A", "test.log")))
        self.assertTrue(os.path.isfile(os.path.join(desk, "chk-aaaaaaaaaa-1", "GREEN", "Plane.A.BIN")))
        self.main(*check)
        self.assertEqual(self.api.posts()[-1][1]["batch_id"], "chk-aaaaaaaaaa-2")
        self.api.extra_batch_ids = ["chk-aaaaaaaaaa-5"]
        self.main(*check)
        self.assertEqual(self.api.posts()[-1][1]["batch_id"], "chk-aaaaaaaaaa-6")
        os.makedirs(os.path.join(runs, "chk-aaaaaaaaaa-9"))   # a local directory the service does not list
        self.main(*check)
        self.assertEqual(self.api.posts()[-1][1]["batch_id"], "chk-aaaaaaaaaa-10")
        # I3 (RT-191): with no DETFIX_DESK, check delivers into the repo folder's deliveries, never the Desktop
        self.assertEqual(replica.DEFAULT_DESK, "/Users/jforbes/Documents/Development.nosync/ardupilot-starnav-extpos/"
                                               ".claude/fc-pm-artifacts/determinism-fix/deliveries")
        self.assertNotIn("Desktop", replica.DEFAULT_DESK)
        fallback = os.path.join(self.tmp, "default-desk")
        with mock.patch.dict(os.environ), mock.patch.object(replica, "DEFAULT_DESK", fallback):
            del os.environ["DETFIX_DESK"]
            rc, out, _ = self.main(*check)
        self.assertTrue(out.endswith(f"delivered: {fallback}/chk-aaaaaaaaaa-11\n"), out)
        self.assertTrue(os.path.isfile(os.path.join(fallback, "chk-aaaaaaaaaa-11", "GREEN", "Plane.A.BIN")))
        self.assertFalse(os.path.exists(os.path.join(desk, "chk-aaaaaaaaaa-11")))

    def test_git_env(self):
        # Item 11: git_env drops every variable `git rev-parse --local-env-vars` prints, which are the ones that
        # make git use another repository, and nothing else: git's config isolation, PATH and the tools' own
        # variables stay. The list is checked against the installed git, so a newer git's additions fail here
        printed = subprocess.run(["git", "rev-parse", "--local-env-vars"], check=True, stdout=subprocess.PIPE,
                                 text=True, env=gitenv.git_env()).stdout.split()
        self.assertIn("GIT_DIR", printed)
        self.assertLessEqual(set(printed), set(replica.LOCAL_GIT_ENV))
        kept = {"GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1", "GIT_ALLOW_PROTOCOL": "file",
                "PATH": "/usr/bin", "HOME": "/h", "DETFIX_WORKTREE": "/w"}
        env = {**dict.fromkeys(replica.LOCAL_GIT_ENV, "/decoy"), **kept}
        self.assertEqual(replica.git_env(env), kept)
        self.assertEqual(len(env), len(replica.LOCAL_GIT_ENV) + len(kept))     # the caller's dict is not changed
        with mock.patch.dict(os.environ, {"GIT_DIR": "/decoy", "GIT_PREFIX": "x/", "GIT_CONFIG_GLOBAL": "/dev/null"}):
            self.assertNotIn("GIT_DIR", replica.git_env())
            self.assertNotIn("GIT_PREFIX", replica.git_env())
            self.assertEqual(replica.git_env()["GIT_CONFIG_GLOBAL"], "/dev/null")

    def test_worktree_head_ignores_inherited_git_environment(self):
        # Item 11: `check` stamps its batch with the worktree's HEAD. With GIT_DIR naming another repository it must
        # still be the worktree's, not the other's
        worktree, other = os.path.join(self.tmp, "worktree"), os.path.join(self.tmp, "other")
        sha = gitenv.make_tools_repo(worktree)
        gitenv.make_tools_repo(other)
        gitenv.git(other, "commit", "-q", "--allow-empty", "-m", "later")
        self.assertNotEqual(gitenv.git(other, "rev-parse", "HEAD"), sha)
        with mock.patch.dict(os.environ, {"DETFIX_WORKTREE": worktree, "GIT_DIR": os.path.join(other, ".git"),
                                          "GIT_WORK_TREE": other}):
            self.assertEqual(replica._worktree_head(), sha)

    def test_wait_ready(self):
        self.api.status = [{"repo_exists": False}, {"repo_exists": False}]
        rc, _, _ = self.main("update")
        self.assertEqual(rc, 0)
        self.assertEqual([(method, path) for method, path, _ in self.api.requests],
                         [("GET", "status")] * 3 + [("POST", "git/update")])
        del self.api.requests[:]
        self.api.status_default = {"repo_exists": False}
        with mock.patch.object(replica, "READY_S", 0.2):
            rc, _, err = self.main("update")
        self.assertEqual(rc, 1)
        self.assertEqual(err, "replica.py: service not ready\n")
        self.assertEqual(self.api.posts(), [])


if __name__ == "__main__":
    unittest.main()

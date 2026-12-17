# AP_FLAKE8_CLEAN
'''
Unit tests for proof.py, on the host with the standard library only. The
run-flow tests put a fake host (FakeHost: docker and replica.py) behind
proof._run and serve the replica's status from test_replica's FakeAPI, so
nothing here touches a replica.

    python3 -m unittest discover -s docker/local/determinism/tests -t docker/local/determinism -p test_proof.py
'''

import contextlib
import dataclasses
import io
import itertools
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

import compare
import proof
from tests.test_compare import ID, IMG, MANIFEST, make_run
from tests.test_replica import FakeAPI

SHA = "51a967c59be0c79f84ffec4d3e5bd2ba8641116a"
MAIN = "/Users/jforbes/Documents/Development.nosync/ardupilot-starnav-extpos"
API = "http://127.0.0.1:8000/autotest/api/"
A, B, C, D, E = "test.Plane.A", "test.QuadPlane.B", "test.Plane.C", "test.Plane.D", "test.Plane.E"
WARM = "test.Plane.GetCapabilities"
GOOD = ("SUCCESS", ID + "\n", {"00000001.BIN": b"g"})
BUILD_ERROR = "x\nBuild error: Build failed: Command timed out\n"


def read(path):
    with open(path, encoding="utf-8") as f:
        return f.read()


def write(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(data)


class FakeHost:
    '''docker and replica.py as proof._run calls them. results maps a test to
    (the service's STATE, its test.log text or None for none, {BIN name:
    bytes}); "replica.py fetch" writes them in replica.py's fetch layout.
    calls and envs log every command and the environment it was given.'''

    def __init__(self, results):
        self.reset(results)

    def reset(self, results):
        self.results = dict(results)
        self.calls, self.envs, self.batches = [], [], {}
        self.nano, self.cpu_max, self.aslr = "0", "max 100000", "2\n"
        self.stress = False
        self.start_stress = True         # docker exec -d really starts the stress
        self.recreate_restores = True    # docker compose up --force-recreate drops the quota
        self.images = {"ap-build-local": IMG}
        self.manifests = {"ap-build-local": MANIFEST}

    def __call__(self, argv, **kwargs):
        self.calls.append(list(argv))
        self.envs.append(kwargs.get("env"))
        if list(argv[:2]) == [sys.executable, proof.REPLICA]:
            return self.replica(list(argv[6:]))
        assert argv[0] == proof.DOCKER, argv
        return self.docker(list(argv[1:]))

    @staticmethod
    def done(rc=0, out=""):
        return subprocess.CompletedProcess([], rc, out)

    def replica(self, cmd):
        if cmd[0] == "run":
            test, batch = cmd[cmd.index("--tests") + 1], cmd[cmd.index("--batch-id") + 1]
            self.batches[batch] = test
            state = self.results[test][0]
            return self.done(0 if state == "SUCCESS" else 1, f"{test}\t{state}\n")
        assert cmd[0] == "fetch" and cmd[2] == "--dest", cmd
        dest, test = cmd[3], self.batches[cmd[1]]
        state, log, bins = self.results[test]
        os.makedirs(dest, exist_ok=True)
        if log is not None:
            test_dir = os.path.join(dest, test[len("test."):])
            write(os.path.join(test_dir, "test.log"), log.encode())
            for name, data in bins.items():
                write(os.path.join(test_dir, "dataflash", name), data)
        with open(os.path.join(dest, "verdicts.tsv"), "w", encoding="utf-8") as f:
            f.write(f"{test}\t{state}\tplane-{test.rsplit('.', 1)[1].lower()}\n")
        return self.done(0 if log is not None else 1)

    def docker(self, cmd):
        if cmd[0] == "compose":
            assert self.envs[-1] and self.envs[-1].get("EXTPOS_REPO"), "docker compose without EXTPOS_REPO"
            if self.recreate_restores:
                self.nano, self.cpu_max = "0", "max 100000"
            return self.done()
        if cmd[0] == "inspect":
            return self.done(0, (self.nano if cmd[2] == "{{.HostConfig.NanoCpus}}" else self.images[cmd[3]]) + "\n")
        if cmd[0] == "update":
            cpus = int(cmd[2])
            self.nano, self.cpu_max = str(cpus * 1000000000), f"{cpus * 100000} 100000"
            return self.done()
        assert cmd[0] == "exec", cmd
        if cmd[1] == "-d":
            assert cmd[3:5] == ["sh", "-c"] and "detfix-stress" in cmd[5], cmd
            self.stress = self.start_stress
            return self.done()
        container, args = cmd[1], cmd[2:]
        if args == ["pgrep", "-f", "detfix-stress"]:
            return self.done(0 if self.stress else 1)
        if args == ["pkill", "-f", "detfix-stress"]:
            rc, self.stress = (0 if self.stress else 1), False
            return self.done(rc)
        if args == ["cat", "/proc/sys/kernel/randomize_va_space"]:
            return self.done(0, self.aslr)
        if args == ["cat", "/sys/fs/cgroup/cpu.max"]:
            return self.done(0, self.cpu_max + "\n")
        if args == ["sha256sum", "/etc/ardupilot/image-manifest.txt"]:
            return self.done(0, f"{self.manifests[container]}  /etc/ardupilot/image-manifest.txt\n")
        raise AssertionError(f"unexpected docker command: {cmd}")

    def run_indices(self):
        '''Where each "replica.py run" is in calls.'''
        return [n for n, c in enumerate(self.calls) if c[:2] == [sys.executable, proof.REPLICA] and c[6] == "run"]

    def replica_runs(self):
        '''The test of each "replica.py run", in order.'''
        return [self.calls[n][self.calls[n].index("--tests") + 1] for n in self.run_indices()]

    def index(self, prefix):
        '''Where the first command starting with prefix (after docker) is in calls.'''
        return next(n for n, c in enumerate(self.calls) if c[1:1 + len(prefix)] == prefix)


class ProofTest(unittest.TestCase):

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = tmp.name

    def test_final_state(self):
        cases = [
            (("SUCCESS", ""), "SUCCESS"),
            (("FAILURE", ""), "FAILURE"),
            (("FAILURE", BUILD_ERROR), "LOST"),     # H12: a wall-clock build timeout is never a verdict
            (("ERROR", "x\nInfrastructure error (exit code 3)\n"), "ERROR"),
            (("ERROR", "x\nInfrastructure error (exit code -9)\n"), "ERROR"),
            (("ERROR", "Unexpected error: boom"), "LOST"),
            (("CANCELLED", ""), "LOST"),
            (("TESTING", ""), "LOST"),
        ]
        for args, state in cases:
            self.assertEqual(proof.final_state(*args), state, args)

    def test_returncode(self):
        for rc, state in {0: "SUCCESS", 1: "FAILURE", 2: "FAILURE", 3: "ERROR", -9: "ERROR"}.items():
            self.assertEqual(proof.state_for_returncode(rc), state, rc)

    def test_build_key(self):
        # the replica's template key for Plane with no waf arguments (build_cache_key, app.py)
        self.assertEqual(proof.build_key("51a967c59be0c79f84ffec4d3e5bd2ba8641116a"), "ead7c3970cd00df4")
        self.assertEqual(proof.build_key("74c45fc973e12f10e8c74ca0111c9965d91e7efa"), "54b6f0b43db4e58a")

    def test_profiles(self):
        # H42: the three profiles' values; the key set is not asserted (T25c adds two)
        self.assertEqual(proof.PROFILES["quiet"], proof.Profile("quiet", 4, False, None, API, "ap-build-local"))
        self.assertEqual(proof.PROFILES["saturated"], proof.Profile("saturated", 16, True, None, API, "ap-build-local"))
        self.assertEqual(proof.PROFILES["throttled"], proof.Profile("throttled", 16, False, 2, API, "ap-build-local"))

    def test_window(self):
        tests = [f"test.Plane.T{n:02d}" for n in range(40)]
        lock, seen = threading.Lock(), {"now": 0, "max": 0}
        # the first four tests started must all be in flight at once; the timeout only turns a
        # window that runs fewer at a time into an error instead of a hang (D18)
        barrier = threading.Barrier(4, timeout=120)

        def run_one(test):
            with lock:
                seen["now"] += 1
                seen["max"] = max(seen["max"], seen["now"])
            if test in tests[-4:]:
                barrier.wait()
            time.sleep(0.02)
            with lock:
                seen["now"] -= 1
            return proof.Row(test, "SUCCESS", "b", "t", 0.02)

        rows = proof.run_window(list(reversed(tests)), 4, run_one)
        self.assertEqual([row.test for row in rows], tests)
        self.assertEqual(seen["max"], 4)

    def test_window_error(self):
        # an error in one test stops the window: the tests not yet started never run
        started = []

        def run_one(test):
            started.append(test)
            raise RuntimeError("boom")

        with self.assertRaises(RuntimeError):
            proof.run_window([f"test.Plane.T{n}" for n in range(10)], 1, run_one)
        self.assertEqual(started, ["test.Plane.T0"])

    def test_verdicts_roundtrip(self):
        run = os.path.join(self.tmp, "run")
        os.makedirs(run)
        rows = [proof.Row("test.Plane.B", "LOST", "b2", "", 12.345),
                proof.Row("test.Plane.A", "SUCCESS", "b1", "plane-1", 1.0)]
        proof.write_verdicts(run, rows)
        self.assertEqual(read(os.path.join(run, "verdicts.tsv")),
                         "test\tstate\tbatch\ttest_id\twall_s\n"
                         "test.Plane.A\tSUCCESS\tb1\tplane-1\t1.0\n"
                         "test.Plane.B\tLOST\tb2\t\t12.345\n")
        self.assertEqual(proof.read_verdicts(run), {"test.Plane.A": rows[1], "test.Plane.B": rows[0]})
        made = os.path.join(self.tmp, "made")
        make_run(made, {"test.Plane.A": ("SUCCESS", {}, ID + "\n")})
        self.assertEqual(proof.read_verdicts(made), {"test.Plane.A": proof.Row("test.Plane.A", "SUCCESS", "b1", "t1", 1.0)})
        for bad in ("test\tstate\n", "test\tstate\tbatch\ttest_id\twall_s\ntest.Plane.A\tSUCCESS\tb1\n",
                    "test\tstate\tbatch\ttest_id\twall_s\ntest.Plane.A\tLOST\tb\tt\t1.0\ntest.Plane.A\tLOST\tb\tt\t1.0\n"):
            with open(os.path.join(run, "verdicts.tsv"), "w", encoding="utf-8") as f:
                f.write(bad)
            with self.assertRaises(ValueError, msg=bad):
                proof.read_verdicts(run)

    def test_resume(self):
        done = {t: proof.Row(t, state, "b", "t", 1.0) for t, state in (("A", "SUCCESS"), ("B", "LOST"), ("C", "ERROR"))}
        self.assertEqual(proof.tests_to_run(["A", "B", "C", "D"], done), ["B", "D"])

    def test_aslr(self):
        # H41
        self.assertTrue(proof.aslr_ok("2\n"))
        for text in ("0\n", "1\n", ""):
            self.assertFalse(proof.aslr_ok(text), text)

    def test_compose_env(self):
        # H43
        self.assertEqual(proof.compose_env({"PATH": "/bin"}), {"PATH": "/bin", "EXTPOS_REPO": MAIN})
        self.assertEqual(proof.compose_env({"EXTPOS_REPO": "/x"})["EXTPOS_REPO"], "/x")
        environ = {"EXTPOS_REPO": ""}
        self.assertEqual(proof.compose_env(environ)["EXTPOS_REPO"], MAIN)
        self.assertEqual(environ, {"EXTPOS_REPO": ""})

    def test_desktop(self):
        # H4; thin, since test_replica's test_desktop pins the export rules
        run, desk = os.path.join(self.tmp, "run"), os.path.join(self.tmp, "desk")
        make_run(run, {A: ("SUCCESS", {"00000001.BIN": b"x"}, ID + "\n"), "test.Plane.B": ("FAILURE", {}, ID + "\n")})
        self.assertEqual(proof.desktop(run, os.path.join(desk, "lane1"), "smoke"), (1, 1))
        self.assertTrue(os.path.isfile(os.path.join(desk, "lane1", "GREEN", "Plane.A.BIN")))
        self.assertTrue(os.path.isfile(os.path.join(desk, "lane1", "RED", "Plane.B.txt")))
        readme = os.path.join(desk, "README.md")
        for text in ("## lane1", "smoke", "GREEN 1, RED 1"):
            self.assertIn(text, read(readme))
        self.assertNotIn("warm-up", read(readme))
        # J9: the run's warm-up is delivered too, marked build-only
        write(os.path.join(run, "raw", "w1", "Plane.GetCapabilities", "test.log"), b"warm-up log")
        write(os.path.join(run, "raw", "w1", "Plane.GetCapabilities", "dataflash", "00000001.BIN"), b"w")
        meta = json.loads(read(os.path.join(run, "run.json")))
        meta["warmup"] = {"batch": "w1", "state": "SUCCESS"}
        with open(os.path.join(run, "run.json"), "w", encoding="utf-8") as f:
            json.dump(meta, f)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(proof.main(["desktop", run, os.path.join(desk, "lane2"), "--lane", "smoke"]), 0)
        self.assertTrue(os.path.isfile(os.path.join(desk, "lane2", "WARMUP", "GREEN", "Plane.GetCapabilities.BIN")))
        self.assertEqual(sorted(os.listdir(os.path.join(desk, "lane2", "GREEN"))), ["Plane.A.BIN", "Plane.A.txt"])
        self.assertIn("## lane2", read(readme))
        self.assertIn("warm-up SUCCESS (build only, not a result row)", read(readme))
        self.assertEqual(proof.desktop(run, os.path.join(desk, "lane3"), "smoke"), (1, 1))


class RunTest(unittest.TestCase):
    '''run_profile, restore and the CLI against FakeHost and FakeAPI.'''

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = tmp.name
        self.api = FakeAPI()
        threading.Thread(target=self.api.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
        self.addCleanup(self.api.server_close)
        self.addCleanup(self.api.shutdown)
        stamps = (f"20261216T0000{n:02d}Z" for n in itertools.count(1))
        profiles = {name: dataclasses.replace(p, api=self.api.url) for name, p in proof.PROFILES.items()}
        for patcher in (mock.patch.dict(proof.PROFILES, profiles), mock.patch.object(proof, "CAFFEINATE", ("true",)),
                        mock.patch.object(proof, "_stamp", lambda: next(stamps))):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.host = FakeHost({WARM: GOOD})
        patcher = mock.patch.object(proof, "_run", self.host)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.err = io.StringIO()

    def run_profile(self, profile, out, tests, **kwargs):
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(self.err):
            return proof.run_profile(profile, SHA, "fcpm/x", out, tests, **kwargs)

    def out(self, name):
        return os.path.join(self.tmp, name)

    def test_run_json_identity(self):
        # Task 31 ruling (H40): a run directory written by proof.py records the image ID and the
        # manifest sha256, so two runs from one image and manifest compare without an IDENTITY row
        self.host.results.update({A: ("SUCCESS", ID + "\n", {"00000001.BIN": b"a"}),
                                  B: ("FAILURE", ID + "\nFAILED\n", {"00000001.BIN": b"b"})})
        runs = [self.out("one"), self.out("two")]
        for run in runs:
            self.assertEqual(self.run_profile("quiet", run, [B, A]), 0)
            meta = json.loads(read(os.path.join(run, "run.json")))
            self.assertEqual((meta["image_id"], meta["manifest_sha256"]), (IMG, MANIFEST))
        result = compare.compare_runs(*runs)
        self.assertEqual((result.exit_code, result.rows), (0, [(A, "SAME", ""), (B, "SAME", "")]))

    def test_run_layout(self):
        self.host.results.update({A: ("SUCCESS", ID + "\n", {"00000001.BIN": b"a"}),
                                  B: ("FAILURE", ID + "\nFAILED\n", {"00000001.BIN": b"b"})})
        out = self.out("run")
        self.assertEqual(self.run_profile("quiet", out, [B, A]), 0)
        batch = "quiet-51a967c59b-20261216T000001Z-"
        rows = proof.read_verdicts(out)
        self.assertEqual([(r.test, r.state, r.batch, r.test_id) for r in rows.values()],
                         [(A, "SUCCESS", batch + "0001", "plane-a"), (B, "FAILURE", batch + "0002", "plane-b")])
        self.assertTrue(all(r.wall_s >= 0 for r in rows.values()))
        self.assertEqual(sorted(os.listdir(os.path.join(out, "tests"))), ["Plane.A", "QuadPlane.B"])
        self.assertEqual(read(os.path.join(out, "tests", "QuadPlane.B", "test.log")), ID + "\nFAILED\n")
        warmup = "quiet-51a967c59b-warmup-20261216T000001Z"
        self.assertEqual(sorted(os.listdir(os.path.join(out, "raw"))), sorted([warmup, batch + "0001", batch + "0002"]))
        self.assertEqual(os.listdir(os.path.join(out, "raw", batch + "0001")), ["verdicts.tsv"])
        self.assertTrue(os.path.isfile(os.path.join(out, "raw", warmup, "Plane.GetCapabilities", "dataflash", "00000001.BIN")))
        meta = json.loads(read(os.path.join(out, "run.json")))
        self.assertEqual(sorted(meta), sorted(["label", "profile", "commit", "ref", "api", "container", "image_id",
                                               "manifest_sha256", "aslr", "warmup", "concurrency", "stress", "cpus",
                                               "started_utc", "finished_utc", "tests"]))
        self.assertEqual({k: meta[k] for k in ("label", "profile", "commit", "ref", "container", "aslr", "warmup",
                                               "concurrency", "stress", "cpus", "tests")},
                         {"label": "quiet-51a967c59b", "profile": "quiet", "commit": SHA, "ref": "fcpm/x",
                          "container": "ap-build-local", "aslr": 2, "warmup": {"batch": warmup, "state": "SUCCESS"},
                          "concurrency": 4, "stress": False, "cpus": None, "tests": [A, B]})
        self.assertTrue(meta["finished_utc"])
        # the warm-up runs first, at the commit, as Plane; quiet applies no load
        runs = self.host.replica_runs()
        self.assertEqual((runs[0], sorted(runs[1:])), (WARM, [A, B]))
        first = next(c for c in self.host.calls if c[:2] == [sys.executable, proof.REPLICA])
        self.assertEqual(first[2:], ["--api", self.api.url, "--container", "ap-build-local", "run", "--vehicle", "Plane",
                                     "--tests", WARM, "--ref", "fcpm/x", "--commit", SHA, "--batch-id", warmup, "--wait"])
        self.assertFalse([c for c in self.host.calls if c[1:2] == ["update"] or c[1:3] == ["exec", "-d"]])

    def test_run_refused(self):
        # every failed precondition exits 2 before any row, and the replica runs nothing
        def busy(host, api):
            api.status_default = {"running_count": 1, "repo_exists": True}

        cases = {
            "busy": busy,
            "quota": lambda host, api: setattr(host, "nano", "2000000000"),
            "stress": lambda host, api: setattr(host, "stress", True),
            "aslr": lambda host, api: setattr(host, "aslr", "0\n"),
        }
        for name, setup in cases.items():
            with self.subTest(name):
                self.host.reset({WARM: GOOD, A: GOOD})
                self.api.status_default = {"running_count": 0, "repo_exists": True}
                setup(self.host, self.api)
                out = self.out(name)
                self.assertEqual(self.run_profile("quiet", out, [A]), 2)
                self.assertFalse(os.path.exists(os.path.join(out, "run.json")))
                self.assertEqual(self.host.replica_runs(), [])
        # H12: a warm-up without a verdict (here a build error) stops the run before any test
        self.host.reset({WARM: ("FAILURE", BUILD_ERROR, {}), A: GOOD})
        self.api.status_default = {"running_count": 0, "repo_exists": True}
        out = self.out("warmup")
        self.assertEqual(self.run_profile("quiet", out, [A]), 2)
        self.assertEqual(self.host.replica_runs(), [WARM])
        self.assertFalse(os.path.exists(os.path.join(out, "run.json")))
        self.assertIn("docker restart ap-build-local", self.err.getvalue())
        # the same command can then run the same --out
        self.host.results[WARM] = GOOD
        self.assertEqual(self.run_profile("quiet", out, [A]), 0)
        # bad arguments, a started run without --resume, and a --resume with nothing to resume
        for name, tests, kwargs in (("short", [A], {"commit": "51a967c59b"}), ("dup", [A, A], {}),
                                    ("copter", ["test.Copter.X"], {}), ("empty", [], {}), ("started", [A], {"out": out}),
                                    ("nothing", [A], {"resume": True, "out": self.out("absent")})):
            with self.subTest(name):
                calls = len(self.host.calls)
                with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                    rc = proof.run_profile("quiet", kwargs.get("commit", SHA), "fcpm/x", kwargs.get("out", self.out(name)),
                                           tests, resume=kwargs.get("resume", False))
                self.assertEqual((rc, len(self.host.calls)), (2, calls))

    def test_run_saturated(self):
        # E2: the stress starts after the unloaded warm-up and is gone afterwards
        self.host.results[A] = GOOD
        self.assertEqual(self.run_profile("saturated", self.out("sat"), [A]), 0)
        warmup_run, first_test = self.host.run_indices()
        stress = self.host.index(["exec", "-d", "ap-build-local", "sh", "-c"])
        self.assertLess(warmup_run, stress)
        self.assertLess(stress, first_test)
        self.assertLess(first_test, self.host.index(["exec", "ap-build-local", "pkill", "-f", "detfix-stress"]))
        self.assertFalse(self.host.stress)
        meta = json.loads(read(os.path.join(self.out("sat"), "run.json")))
        self.assertEqual((meta["concurrency"], meta["stress"], meta["cpus"]), (16, True, None))
        # a stress that was not running at the end makes the run exit 1, with every row a verdict
        self.host.start_stress = False
        self.assertEqual(self.run_profile("saturated", self.out("sat2"), [A]), 1)
        self.assertEqual([r.state for r in proof.read_verdicts(self.out("sat2")).values()], ["SUCCESS"])

    def test_run_throttled(self):
        self.host.results[A] = GOOD
        self.assertEqual(self.run_profile("throttled", self.out("thr"), [A]), 0)
        runs = self.host.run_indices()
        update = self.host.index(["update", "--cpus", "2", "ap-build-local"])
        compose = self.host.index(["compose"])
        self.assertLess(runs[0], update)
        self.assertLess(update, runs[1])
        self.assertLess(runs[1], compose)
        self.assertEqual(self.host.calls[compose][1:],
                         ["compose", "-f", proof.COMPOSE, "up", "-d", "--force-recreate", "--no-build"])
        self.assertEqual(self.host.envs[compose]["EXTPOS_REPO"], os.environ.get("EXTPOS_REPO") or MAIN)
        # the quota is checked gone after the recreate
        checks = [c[1:] for c in self.host.calls[compose + 1:]]
        self.assertIn(["inspect", "-f", "{{.HostConfig.NanoCpus}}", "ap-build-local"], checks)
        self.assertIn(["exec", "ap-build-local", "cat", "/sys/fs/cgroup/cpu.max"], checks)
        self.assertEqual((self.host.nano, self.host.cpu_max), ("0", "max 100000"))
        # a quota the recreate does not remove makes the run exit 1, with every row a verdict
        self.host.recreate_restores = False
        self.assertEqual(self.run_profile("throttled", self.out("thr2"), [A]), 1)
        self.assertEqual([r.state for r in proof.read_verdicts(self.out("thr2")).values()], ["SUCCESS"])

    def test_run_lost_and_resume(self):
        self.host.results.update({
            A: GOOD,
            B: ("FAILURE", ID + "\n" + BUILD_ERROR, {}),
            C: ("ERROR", ID + "\nUnexpected error: boom\n", {"00000001.BIN": b"c"}),
            D: ("TESTING", ID + "\n", {}),
            E: ("ERROR", None, {}),
        })
        out = self.out("run")
        self.assertEqual(self.run_profile("quiet", out, [A, B, C, D, E]), 1)
        first = proof.read_verdicts(out)
        self.assertEqual({t: r.state for t, r in first.items()}, {A: "SUCCESS", B: "LOST", C: "LOST", D: "LOST", E: "LOST"})
        started = json.loads(read(os.path.join(out, "run.json")))["started_utc"]
        # a resume on another image is refused (H40) and changes nothing
        self.host.images["ap-build-local"] = "sha256:" + "e" * 64
        self.assertEqual(self.run_profile("quiet", out, [A, B, C, D, E], resume=True), 2)
        self.assertEqual(proof.read_verdicts(out), first)
        self.host.images["ap-build-local"] = IMG
        # as is a resume of another commit's run
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(proof.run_profile("quiet", "7" * 40, "fcpm/x", out, [A, B, C, D, E], resume=True), 2)
        # --resume reruns only the LOST tests, never a verdict
        self.host.results.update({
            B: ("FAILURE", ID + "\nFAILED\n", {"00000001.BIN": b"b"}),
            C: ("ERROR", ID + "\nInfrastructure error (exit code 3)\n", {"00000001.BIN": b"c2"}),
            D: GOOD,
            E: GOOD,
        })
        del self.host.calls[:]
        self.assertEqual(self.run_profile("quiet", out, [A, B, C, D, E], resume=True), 0)
        runs = self.host.replica_runs()
        self.assertEqual((runs[0], sorted(runs[1:])), (WARM, [C, D, E, B]))
        final = proof.read_verdicts(out)
        self.assertEqual({t: r.state for t, r in final.items()},
                         {A: "SUCCESS", B: "FAILURE", C: "ERROR", D: "SUCCESS", E: "SUCCESS"})
        self.assertEqual(final[A], first[A])
        # each first attempt's files went back to its own batch; tests/ holds the current rows
        shelved = os.path.join(out, "raw", first[C].batch, "Plane.C", "dataflash", "00000001.BIN")
        self.assertEqual(read(shelved), "c")
        self.assertEqual(read(os.path.join(out, "tests", "Plane.C", "dataflash", "00000001.BIN")), "c2")
        meta = json.loads(read(os.path.join(out, "run.json")))
        self.assertEqual(meta["started_utc"], started)
        self.assertEqual(meta["warmup"]["batch"], "quiet-51a967c59b-warmup-20261216T000002Z")
        # nothing left to resume: no replica command at all
        del self.host.calls[:]
        self.assertEqual(self.run_profile("quiet", out, [A, B, C, D, E], resume=True), 0)
        self.assertEqual(self.host.calls, [])

    def test_cli_run(self):
        self.host.results.update({A: GOOD, B: GOOD})
        tests_file = self.out("tests.txt")
        with open(tests_file, "w", encoding="utf-8") as f:
            f.write(f"{A}\n\n{B}\n")
        out = self.out("cli")
        argv = ["run", "--profile", "quiet", "--commit", SHA, "--ref", "fcpm/x", "--out", out]
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(proof.main(argv + ["--tests-from", tests_file]), 0)
            self.assertEqual(sorted(proof.read_verdicts(out)), [A, B])
            self.assertEqual(proof.main(argv[:-1] + [self.out("cli2")]), 2)     # no --tests-from: no default set
            self.assertEqual(proof.main(["run", "--profile", "loud", "--commit", SHA, "--ref", "r", "--out", self.out("x"),
                                         "--tests-from", tests_file]), 2)
            self.assertEqual(proof.main(argv + ["--tests-from", tests_file, "--resume"]), 0)

    def test_restore(self):
        # restore stops the stress and recreates the container only while a quota is left
        self.host.stress, self.host.nano, self.host.cpu_max = True, "2000000000", "200000 100000"
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(proof.main(["restore"]), 0)
        self.assertEqual((self.host.stress, self.host.nano, self.host.cpu_max), (False, "0", "max 100000"))
        self.assertEqual(len([c for c in self.host.calls if c[1:2] == ["compose"]]), 1)
        del self.host.calls[:]
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(proof.main(["restore"]), 0)
        self.assertFalse([c for c in self.host.calls if c[1:2] == ["compose"]])
        self.host.nano, self.host.recreate_restores = "2000000000", False
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(proof.main(["restore"]), 1)


if __name__ == "__main__":
    unittest.main()

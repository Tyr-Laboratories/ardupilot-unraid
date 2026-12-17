# AP_FLAKE8_CLEAN
'''
Unit tests for gate.py and proof.py's tests command, on the host with the
standard library only. The replicas, their runs and the enumeration container
are fakes; compare.py and git run for real.

    python3 -m unittest discover -s docker/local/determinism/tests -t docker/local/determinism -p test_gate.py
'''

import contextlib
import io
import json
import os
import subprocess
import tarfile
import tempfile
import unittest
from unittest import mock

import compare
import gate
import proof
import replica
from tests.test_compare import ID, make_run

SAMPLE = ["test.Plane.GetCapabilities", "test.Plane.ThrottleFailsafe", "test.Plane.FRSkyD",
          "test.Plane.FRSkyPassThroughStatustext", "test.Plane.LTM", "test.Plane.MSP_DJI", "test.Plane.HIGH_LATENCY2",
          "test.Plane.SagetechMXS", "test.Plane.TakeoffTakeoff3", "test.Plane.WatchdogHome", "test.Plane.RebootPersistence",
          "test.Plane.Logging", "test.Plane.ScriptStats", "test.Plane.LoggedNamedValueFloat", "test.Plane.MAVFTP",
          "test.Plane.Parameters", "test.Plane.CPUFailsafe", "test.Plane.RunMissionScript", "test.Plane.ExtWindNaNFuzz",
          "test.Plane.DeterministicLuaOrder", "test.QuadPlane.VTOLQuicktune", "test.QuadPlane.Ship",
          "test.QuadPlane.ShipLanding"]
SHA = "51a967c59be0c79f84ffec4d3e5bd2ba8641116a"
A, B = "test.Plane.A", "test.Plane.B"
DET_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LOCAL_API, HOSTILE_API = "http://127.0.0.1:8000/autotest/api/", "http://127.0.0.1:8001/autotest/api/"
IDENTITY = ("sha256:" + "d" * 64, "b" * 64)
OMIT = object()      # a run.json key the fake run leaves out
# the scratch repo's git runs without the developer's global or system config (gpg signing, hooks)
GIT_ENV = {"GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1"}


def read(path):
    with open(path, encoding="utf-8") as f:
        return f.read()


def rows(**states):
    return {f"test.Plane.{t}": proof.Row(f"test.Plane.{t}", state, "b", "t", 1.0) for t, state in states.items()}


class GateTest(unittest.TestCase):

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = tmp.name

    def test_sample(self):
        self.assertEqual(gate.load_sample(os.path.join(DET_DIR, "gate-sample.txt")), SAMPLE)
        self.assertEqual(len(set(SAMPLE)), 23)
        for text in (f"{A}\n{A}\n", "Plane.A\n", "\n"):
            path = os.path.join(self.tmp, "bad.txt")
            with open(path, "w", encoding="utf-8") as f:
                f.write(text)
            with self.assertRaises(ValueError, msg=text):
                gate.load_sample(path)

    def test_decision(self):
        good = rows(A="SUCCESS", B="FAILURE")
        exits, loads = {"saturated": 0, "hostile": 0}, {"saturated": [], "hostile": []}
        self.assertEqual(gate.gate_decision(0, good, good, [], exits, loads), (True, []))
        self.assertEqual(gate.gate_decision(1, good, good, [], exits, loads), (False, ["verdicts or BINs differ"]))
        self.assertEqual(gate.gate_decision(2, good, good, [], exits, loads), (False, ["cannot compare: identity mismatch"]))
        self.assertEqual(gate.gate_decision(0, rows(A="ERROR", B="FAILURE"), good, [], exits, loads),
                         (False, ["ERROR in saturated: test.Plane.A"]))
        self.assertEqual(gate.gate_decision(0, good, rows(A="LOST", B="FAILURE"), [], exits, loads),
                         (False, ["LOST in hostile: test.Plane.A"]))
        self.assertEqual(gate.gate_decision(0, good, good, ["['Tools/autotest/autotest.py']"], exits, loads),
                         (False, ["pymavlink plant executed: ['Tools/autotest/autotest.py']"]))
        self.assertEqual(gate.gate_decision(0, good, good, [], dict(exits, hostile=1), dict(loads, saturated=["x"])),
                         (False, ["the hostile run exited 1", "load problem in saturated: x"]))
        # G1: the runs' exits and load problems are required, for each profile: a caller cannot skip those checks
        with self.assertRaises(TypeError):
            gate.gate_decision(0, good, good, [])
        for name, args in (("exits", ({"saturated": 0}, loads)), ("load problems", (exits, {"hostile": []}))):
            with self.subTest(name), self.assertRaises(KeyError):
                gate.gate_decision(0, good, good, [], *args)

    def test_run_and_deliver(self):
        # J7, J8: a run that exits 0 or 1 is delivered as it lands; exit 2 made no rows
        calls = []

        def desktop(out, dest, lane):
            calls.append((out, dest, lane))
            return 1, 0

        for rc in (0, 1, 2):
            del calls[:]
            seen = []

            def run_profile(*args):
                seen.append(args)
                return rc

            self.assertEqual(gate.run_and_deliver("saturated", SHA, "r", "/o/sat", [A], "/d/g-{profile}", "gate, {profile}",
                                                  run_profile=run_profile, desktop=desktop), rc)
            self.assertEqual(seen, [("saturated", SHA, "r", "/o/sat", [A])])
            self.assertEqual(calls, [("/o/sat", "/d/g-saturated", "gate, saturated")] if rc < 2 else [], rc)
        del calls[:]
        self.assertEqual(gate.run_and_deliver("saturated", SHA, "r", "/o/sat", [A], None, None,
                                              run_profile=lambda *args: 0, desktop=desktop), 0)
        self.assertEqual(calls, [])


class GateMainTest(unittest.TestCase):
    '''gate.py's command against fake replicas, enumeration and runs; the comparison is compare.py's.'''

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = tmp.name
        self.reset()
        for target, name, value in ((replica, "wait_ready", self.wait_ready), (replica, "git_update", self.git_update),
                                    (proof, "container_identity", lambda container: self.identities[container]),
                                    (proof, "list_tests", lambda commit: list(self.listed)),
                                    (proof, "_check_user_site_plant", self.check_user_site_plant),
                                    (proof, "run_profile", self.run_profile), (proof, "desktop", self.desktop)):
            patcher = mock.patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def reset(self):
        '''Both replicas up on one image, every sample test at the commit, runs that agree; a fresh --out.'''
        self.down, self.listed, self.update_rc = set(), list(SAMPLE), {}
        self.identities = {"ap-build-local": IDENTITY, "ap-build-hostile": IDENTITY}
        self.events, self.violations, self.run_rc, self.hostile_bin = [], [], {}, b"x"
        self.load_problems, self.raises, self.plant_cannot_fire = {}, {}, False
        self.out, self.desk = tempfile.mkdtemp(dir=self.tmp), os.path.join(self.tmp, "desk")

    def wait_ready(self, api, timeout=120):
        self.events.append(("ready", api))
        if api in self.down:
            raise RuntimeError("service not ready")

    def check_user_site_plant(self, p):
        self.events.append(("user-site", p.container))
        if self.plant_cannot_fire:
            raise proof.Refused(f"{p.container}: the user-site plant cannot fire: {proof.USER_SITE}/usercustomize.py "
                                f"is missing")

    def git_update(self, api, ref):
        self.events.append(("update", api, ref))
        rc = self.update_rc.get(api, 0)
        return rc, "Fetch tyr-laboratories: " + ("FAILED" if rc else "OK")

    def run_profile(self, profile, commit, ref, out, tests):
        self.events.append(("run", profile, commit, ref, out, list(tests)))
        if profile in self.raises:
            raise self.raises[profile]
        rc = self.run_rc.get(profile, 0)
        if rc < 2:
            bin_data = self.hostile_bin if profile == "hostile" else b"x"
            make_run(out, {t: ("SUCCESS", {"00000001.BIN": bin_data}, ID + "\n") for t in tests})
            meta = json.loads(read(os.path.join(out, "run.json")))
            meta["finished_utc"] = "2026-12-16T00:00:00Z"
            if self.load_problems.get(profile, []) is not OMIT:
                meta["load_problems"] = self.load_problems.get(profile, [])
            if profile == "hostile" and self.violations is not OMIT:
                meta["plant_violations"] = self.violations
            with open(os.path.join(out, "run.json"), "w", encoding="utf-8") as f:
                json.dump(meta, f)
        return rc

    def desktop(self, out, dest, lane):
        self.events.append(("desktop", out, dest, lane))
        return len(SAMPLE), 0

    def gate(self):
        out, err = io.StringIO(), io.StringIO()
        argv = ["--commit", SHA, "--ref", "fcpm/x", "--out", self.out,
                "--desk", os.path.join(self.desk, "gate-{profile}"), "--lane", "gate, {profile}"]
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = gate.main(argv)
        return rc, out.getvalue(), err.getvalue()

    def kinds(self):
        return [e[0] for e in self.events]

    def test_pass(self):
        rc, out, _ = self.gate()
        self.assertEqual((rc, out.splitlines()[-1]), (0, "GATE: PASS"))
        self.assertEqual(out.count("GATE:"), 1)
        sat, hos = os.path.join(self.out, "saturated"), os.path.join(self.out, "hostile")
        self.assertEqual(self.events, [
            ("ready", LOCAL_API), ("ready", HOSTILE_API), ("user-site", "ap-build-hostile"),
            ("update", LOCAL_API, "fcpm/x"), ("update", HOSTILE_API, "fcpm/x"),
            ("run", "saturated", SHA, "fcpm/x", sat, SAMPLE),
            ("desktop", sat, os.path.join(self.desk, "gate-saturated"), "gate, saturated"),
            ("run", "hostile", SHA, "fcpm/x", hos, SAMPLE),
            ("desktop", hos, os.path.join(self.desk, "gate-hostile"), "gate, hostile")])
        self.assertTrue(read(os.path.join(self.out, "compare.txt")).endswith("SUMMARY tests=23 same=23 different=0\n"))

    def test_fail(self):
        # each FAIL names its reason, and both runs are still delivered
        self.violations = ["['x.py']"]
        rc, out, _ = self.gate()
        self.assertEqual((rc, out.splitlines()[-1]), (1, "GATE: FAIL: pymavlink plant executed: ['x.py']"))
        self.assertEqual(self.kinds().count("desktop"), 2)
        self.reset()
        self.hostile_bin = b"y"
        rc, out, _ = self.gate()
        self.assertEqual((rc, out.splitlines()[-1]), (1, "GATE: FAIL: verdicts or BINs differ"))
        # Task 31 ruling: a comparison that raises is "cannot compare"
        self.reset()
        with mock.patch.object(compare, "compare_runs", side_effect=ValueError("boom")):
            rc, out, _ = self.gate()
        self.assertEqual((rc, out.splitlines()[-1]), (1, "GATE: FAIL: cannot compare: identity mismatch"))

    def test_cannot_run(self):
        # exit 2 and no GATE line: the hostile replica down, on another image or manifest (H40), a sample test missing
        # at the commit, or a failed update; none of them runs anything
        cases = [
            ("hostile down", lambda: self.down.add(HOSTILE_API)),
            ("other image", lambda: self.identities.update({"ap-build-hostile": ("sha256:" + "e" * 64, "b" * 64)})),
            ("other manifest", lambda: self.identities.update({"ap-build-hostile": (IDENTITY[0], "c" * 64)})),
            ("missing test", lambda: self.listed.remove("test.Plane.DeterministicLuaOrder")),
            ("update failed", lambda: self.update_rc.update({HOSTILE_API: 1})),
        ]
        for name, setup in cases:
            with self.subTest(name):
                self.reset()
                setup()
                rc, out, err = self.gate()
                self.assertEqual(rc, 2)
                self.assertNotIn("GATE:", out)
                self.assertNotIn("run", self.kinds())
                if name == "missing test":
                    self.assertIn("test.Plane.DeterministicLuaOrder", err)
                    self.assertNotIn("update", self.kinds())
        # a run that makes no rows stops the gate there; a saturated run that made rows is still delivered
        for profile, delivered in (("saturated", 0), ("hostile", 1)):
            with self.subTest(profile):
                self.reset()
                self.run_rc = {profile: 2}
                rc, out, _ = self.gate()
                self.assertEqual((rc, "GATE:" in out, self.kinds().count("desktop")), (2, False, delivered))
        # --desk and --lane go together
        self.reset()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(gate.main(["--commit", SHA, "--ref", "r", "--out", self.out, "--desk", "/d"]), 2)
        self.assertEqual(self.events, [])
        # minor 1: templates that do not format are refused before anything runs, and an unexpected error is a
        # one-line exit 2, never a traceback
        for name, extra in (("stray brace", ["--desk", "/d/g-{profile", "--lane", "x"]),
                            ("unknown field", ["--desk", "/d/g-{profile}", "--lane", "{nope}"])):
            with self.subTest(name):
                self.reset()
                err = io.StringIO()
                with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
                    self.assertEqual(gate.main(["--commit", SHA, "--ref", "r", "--out", self.out] + extra), 2)
                self.assertEqual((self.events, len(err.getvalue().splitlines())), ([], 1))
        with self.subTest("unexpected error"):
            self.reset()
            self.raises = {"hostile": KeyError("boom")}
            rc, out, err = self.gate()
            self.assertEqual((rc, "GATE:" in out, "Traceback" in err), (2, False, False))
            self.assertEqual(err.splitlines()[-1], "gate.py: KeyError: 'boom'")

    def test_user_site_plant_cannot_fire(self):
        # WP8 hostile fix, follow-up: the gate asks proof.py's own check up front whether the hostile replica's
        # user-site plant can fire. When it cannot, the gate exits 2 with one line before anything runs (no update,
        # no profile), since every hostile run would pass the plant check
        self.plant_cannot_fire = True
        rc, out, err = self.gate()
        self.assertEqual((rc, "GATE:" in out), (2, False))
        self.assertEqual(err.splitlines(), [f"gate.py: ap-build-hostile: the user-site plant cannot fire: "
                                            f"{proof.USER_SITE}/usercustomize.py is missing"])
        self.assertEqual(self.events, [("ready", LOCAL_API), ("ready", HOSTILE_API), ("user-site", "ap-build-hostile")])

    def test_unloaded(self):
        # A2 Important 1: a run that exited 1, or that recorded a load problem, fails the gate (and is still
        # delivered), whatever its rows and the comparison say
        for profile in ("saturated", "hostile"):
            with self.subTest(profile, cause="exit 1"):
                self.reset()
                self.run_rc = {profile: 1}
                rc, out, _ = self.gate()
                self.assertEqual((rc, out.splitlines()[-1]), (1, f"GATE: FAIL: the {profile} run exited 1"))
                self.assertEqual(self.kinds().count("desktop"), 2)
            with self.subTest(profile, cause="load problem"):
                self.reset()
                problem = "ap-build-local: the stress was not running at the end of the run"
                self.load_problems = {profile: [problem]}
                rc, out, _ = self.gate()
                self.assertEqual((rc, out.splitlines()[-1]), (1, f"GATE: FAIL: load problem in {profile}: {problem}"))

    def test_load_record(self):
        # G1: a run without a usable load record fails the gate: no load_problems, one that is not a list, or a
        # run.json that cannot be read
        for profile in ("saturated", "hostile"):
            for name, problems, expected in (("no record", OMIT, "no load record in run.json"),
                                             ("not a list", "x", "no load record in run.json")):
                with self.subTest(profile, record=name):
                    self.reset()
                    self.load_problems = {profile: problems}
                    rc, out, _ = self.gate()
                    self.assertEqual((rc, out.splitlines()[-1]), (1, f"GATE: FAIL: load problem in {profile}: {expected}"))
            with self.subTest(profile, record="unreadable run.json"):
                self.reset()
                original = self.run_profile

                def broken(run_profile, commit, ref, out, tests, broken_profile=profile):
                    rc = original(run_profile, commit, ref, out, tests)
                    if run_profile == broken_profile:
                        with open(os.path.join(out, "run.json"), "w", encoding="utf-8") as f:
                            f.write("{")
                    return rc

                with mock.patch.object(proof, "run_profile", broken):
                    rc, out, _ = self.gate()
                self.assertEqual(rc, 1)
                self.assertIn(f"load problem in {profile}: no load record: ", out.splitlines()[-1])

    def test_plant_record(self):
        # minor 4: a hostile run without a usable plant record fails the gate
        for name, violations, expected in (("no record", OMIT, "no plant record in run.json"),
                                           ("not a list", "x", "no plant record in run.json")):
            with self.subTest(name):
                self.reset()
                self.violations = violations
                rc, out, _ = self.gate()
                self.assertEqual((rc, out.splitlines()[-1]), (1, f"GATE: FAIL: pymavlink plant executed: {expected}"))
        with self.subTest("unreadable run.json"):
            self.reset()
            original = self.run_profile

            def broken(profile, commit, ref, out, tests):
                rc = original(profile, commit, ref, out, tests)
                if profile == "hostile":
                    with open(os.path.join(out, "run.json"), "w", encoding="utf-8") as f:
                        f.write("{")
                return rc

            with mock.patch.object(proof, "run_profile", broken):
                rc, out, _ = self.gate()
            self.assertEqual(rc, 1)
            self.assertIn("pymavlink plant executed: no plant record: ", out.splitlines()[-1])


class TestsCommandTest(unittest.TestCase):
    '''proof.py tests: a real git archive of a scratch repo's Tools/, a fake enumeration container.'''

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = tmp.name
        self.repo = os.path.join(self.tmp, "repo")
        os.makedirs(os.path.join(self.repo, "Tools", "autotest"))
        with open(os.path.join(self.repo, "Tools", "autotest", "autotest.py"), "w", encoding="utf-8") as f:
            f.write("# stub\n")
        git = ["git", "-C", self.repo, "-c", "user.name=test", "-c", "user.email=test@example.invalid"]
        env = {**os.environ, **GIT_ENV}
        for args in (["init", "-q"], ["add", "Tools"], ["commit", "-q", "-m", "stub"]):
            subprocess.run(git + args, check=True, env=env)
        self.sha = subprocess.run(git + ["rev-parse", "HEAD"], check=True, stdout=subprocess.PIPE, text=True,
                                  env=env).stdout.strip()
        patcher = mock.patch.dict(os.environ, {"DETFIX_WORKTREE": self.repo, **GIT_ENV})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.listing, self.calls = "test.QuadPlane.B\ntest.Plane.C\ntest.Plane.A\n", []
        patcher = mock.patch.object(proof, "_run", self.fake_run)
        patcher.start()
        self.addCleanup(patcher.stop)

    def fake_run(self, argv, **kwargs):
        archive = kwargs["stdin"].read()
        self.calls.append((list(argv), tarfile.open(fileobj=io.BytesIO(archive)).getnames() if archive else []))
        return subprocess.CompletedProcess(argv, 0, self.listing)

    def list_into(self, commit, out):
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            return proof.main(["tests", "--commit", commit, "--out", out])

    def test_tests(self):
        out = os.path.join(self.tmp, "tests.txt")
        self.assertEqual(self.list_into(self.sha, out), 0)
        self.assertEqual(read(out), "test.Plane.A\ntest.Plane.C\ntest.QuadPlane.B\n")
        argv, names = self.calls[0]
        self.assertEqual(argv, [proof.DOCKER, "run", "--rm", "-i", "--network", "none", "-v",
                                os.path.join(DET_DIR, "enum") + ":/e:ro", "--entrypoint", "bash", "ap-build-local:latest",
                                "-c", "mkdir -p /tmp/t && cd /tmp/t && tar -xf - && python3 /e/list_tests.py Plane QuadPlane"])
        self.assertIn("Tools/autotest/autotest.py", names)
        # a listing with anything but test names, an unknown commit, or a bad --commit: no file
        self.listing = "Warning: noise\ntest.Plane.A\n"
        self.assertEqual(self.list_into(self.sha, os.path.join(self.tmp, "noise.txt")), 1)
        self.listing = "test.Plane.A\n"
        self.assertEqual(self.list_into("f" * 40, os.path.join(self.tmp, "unknown.txt")), 1)
        self.assertEqual(self.list_into("abc", os.path.join(self.tmp, "short.txt")), 2)
        self.assertEqual(sorted(os.listdir(self.tmp)), ["repo", "tests.txt"])


if __name__ == "__main__":
    unittest.main()

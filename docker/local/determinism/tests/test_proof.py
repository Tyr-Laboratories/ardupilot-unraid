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
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

import compare
import gate
import proof
from tests.test_compare import ID, IMG, MANIFEST, make_run
from tests.test_replica import FakeAPI

SHA = "51a967c59be0c79f84ffec4d3e5bd2ba8641116a"
MAIN = "/Users/jforbes/Documents/Development.nosync/ardupilot-starnav-extpos"
API = "http://127.0.0.1:8000/autotest/api/"
A, B, C, D, E = "test.Plane.A", "test.QuadPlane.B", "test.Plane.C", "test.Plane.D", "test.Plane.E"
WARM = "test.Plane.GetCapabilities"
GOOD = ("SUCCESS", ID + "\n", {"00000001.BIN": b"g"})
# the warm-up's log reports the replica's SITL pool, as the service writes it
WARM_GOOD = ("SUCCESS", ID + "\n=== Waiting for SITL instance (16/16 free) ===\n", {"00000001.BIN": b"g"})
BUILD_ERROR = "x\nBuild error: Build failed: Command timed out\n"
HOSTILE = "ap-build-hostile"
HOSTILE_PROFILE = "hostile"
PLANTED = "['Tools/autotest/autotest.py', 'test.Plane.A']"     # a marker that autotest loaded the plant
# where the hostile replica's compose file mounts its user-site plant: the service user's user site-packages
USER_SITE = "/home/ardupilot/.local/lib/python3.10/site-packages"
SMOKE = ["test.Plane.GetCapabilities", "test.Plane.ThrottleFailsafe", "test.Plane.ExtWindNaNFuzz", "test.Plane.ScriptStats",
         "test.Plane.DeterministicLuaOrder", "test.Plane.MAVFTP", "test.Plane.WatchdogHome", "test.QuadPlane.InitialMode"]
DET_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def read(path):
    with open(path, encoding="utf-8") as f:
        return f.read()


def lost(batches):
    """The lost-evidence violation for this many unstored batches, as a regex."""
    return (r"^plant evidence lost: /tmp/hostile-plant-run\.[0-9a-f]{32} not found on ap-build-hostile, so its /tmp was "
            rf"emptied or cleared after the sentinel was written; the markers of {batches} batches \(warm-ups and tests\) "
            r"were never stored$")


UNVERIFIABLE = ("plant evidence unverifiable: the sentinel check failed ({}), so whether ap-build-hostile's /tmp kept "
                "the markers of {} batches (warm-ups and tests) is unknown")


class BreakOnce(io.StringIO):
    """A stderr whose first write holding trigger raises BrokenPipeError (a dead tee), then works."""

    def __init__(self, trigger):
        super().__init__()
        self.trigger, self.fired = trigger, False

    def write(self, text):
        if not self.fired and self.trigger in text:
            self.fired = True
            raise BrokenPipeError(32, "Broken pipe")
        return super().write(text)


def write(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(data)


def set_meta(run, **values):
    '''Change keys of run/run.json.'''
    with open(os.path.join(run, "run.json"), encoding="utf-8") as f:
        meta = json.load(f)
    meta.update(values)
    with open(os.path.join(run, "run.json"), "w", encoding="utf-8") as f:
        json.dump(meta, f)


def meta_of(run):
    return json.loads(read(os.path.join(run, "run.json")))


def drop_meta(run, *keys):
    '''Remove keys from run/run.json.'''
    meta = meta_of(run)
    for key in keys:
        meta.pop(key, None)
    with open(os.path.join(run, "run.json"), "w", encoding="utf-8") as f:
        json.dump(meta, f)


class FakeAwake:
    '''caffeinate's Popen, recording how it is stopped.'''

    def __init__(self):
        self.calls = []

    def terminate(self):
        self.calls.append("terminate")

    def wait(self, timeout=None):
        self.calls.append("wait")
        return 0


class FakeHost:
    '''docker and replica.py as proof._run calls them. results maps a test to
    (the service's STATE, its test.log text or None for none, {BIN name:
    bytes}); "replica.py fetch" writes them in replica.py's fetch layout.
    calls and envs log every command and the environment it was given.
    markers holds each container's /tmp/hostile-plant-mavextra.* lines,
    sentinels its /tmp/hostile-plant-run.* files, and plants the line a
    test's replica run adds to the hostile replica's. user_sites maps a
    container to what its service user's Python reports: (its user site,
    whether usercustomize.py is there), (USER_SITE, True) by default, or an
    exit status.
    othercpu maps a test to what run_one.sh leaves in /out: (rc or None,
    test.log, {BIN name: bytes}, native-sitl.txt text or None,
    wrapped-sitl.txt text or None).'''

    def __init__(self, results):
        self.reset(results)

    def reset(self, results):
        self.results = dict(results)
        self.calls, self.envs, self.batches = [], [], {}
        self.nano, self.cpu_max, self.aslr = "0", "max 100000", "2\n"
        self.stress, self.nproc = False, 8
        self.start_stress = True         # docker exec -d really starts the stress
        self.kill_stress_on = set()      # the stress dies while these tests run
        self.kill_quota_on = set()       # the quota is removed (a recreate from another shell) while these run
        self.crash_on = set()            # replica.py fetch of these tests raises
        self.update_rc, self.quota_applies = 0, True
        self.recreate_restores = True    # docker compose up --force-recreate drops the quota
        self.images = {"ap-build-local": IMG, HOSTILE: IMG}
        self.manifests = {"ap-build-local": MANIFEST, HOSTILE: MANIFEST}
        self.latest = (IMG, MANIFEST)    # ap-build-local:latest's ID and manifest sha256
        self.markers, self.plants, self.markers_readable = {}, {}, True
        self.sentinels, self.read_raises = {}, None     # read_raises: what the plant read raises
        self.sentinel_fails = None       # what the sentinel check raises, or the exit status it gives
        self.state_fails = None          # what the stress check before a run raises, or docker's exit status
        self.stop_fails = None           # the same for the stress stop at the end of a run
        self.wipe_on = set()             # the hostile replica's /tmp is emptied right after these tests run
        self.templates, self.othercpu = set(), {}
        self.user_sites = {}

    def clear(self):
        del self.calls[:], self.envs[:]

    def __call__(self, argv, **kwargs):
        self.calls.append(list(argv))
        self.envs.append(kwargs.get("env"))
        if list(argv[:2]) == [sys.executable, proof.REPLICA]:
            return self.replica(list(argv[6:]), argv[5])
        assert argv[0] == proof.DOCKER, argv
        return self.docker(list(argv[1:]))

    @staticmethod
    def done(rc=0, out=""):
        return subprocess.CompletedProcess([], rc, out)

    def replica(self, cmd, container):
        if cmd[0] == "run":
            test, batch = cmd[cmd.index("--tests") + 1], cmd[cmd.index("--batch-id") + 1]
            self.batches[batch] = test
            if container == HOSTILE and test in self.plants:
                self.markers.setdefault(HOSTILE, []).append(self.plants[test])
            if test in self.wipe_on:
                self.wipe(container)
            if test in self.kill_stress_on:
                self.stress = False
            if test in self.kill_quota_on:
                self.nano, self.cpu_max = "0", "max 100000"
            state = self.results[test][0]
            return self.done(0 if state == "SUCCESS" else 1, f"{test}\t{state}\n")
        assert cmd[0] == "fetch" and cmd[2] == "--dest", cmd
        dest, test = cmd[3], self.batches[cmd[1]]
        if test in self.crash_on:
            raise OSError(f"fetch of {test} failed")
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
        if cmd[0] == "image":
            assert cmd[1:] == ["inspect", "-f", "{{.Id}}", "ap-build-local:latest"], cmd
            return self.done(0, self.latest[0] + "\n")
        if cmd[0] == "run":
            if cmd[1:4] == ["--rm", "--entrypoint", "sha256sum"]:
                assert cmd[4:] == ["ap-build-local:latest", "/etc/ardupilot/image-manifest.txt"], cmd
                return self.done(0, f"{self.latest[1]}  /etc/ardupilot/image-manifest.txt\n")
            return self.run_one(cmd)
        if cmd[0] == "update":
            cpus = int(cmd[2])
            if self.update_rc == 0:
                self.nano = str(cpus * 1000000000)
                if self.quota_applies:
                    self.cpu_max = f"{cpus * 100000} 100000"
            return self.done(self.update_rc)
        assert cmd[0] == "exec", cmd
        if cmd[1] == "-d":
            assert cmd[3:5] == ["sh", "-c"] and "detfix-stress" in cmd[5], cmd
            self.stress = self.start_stress
            return self.done()
        if cmd[1] == "--user":
            assert cmd[2] == "ardupilot" and cmd[4:7] == ["python3", "-s", "-c"] and len(cmd) == 8, cmd
            answer = self.user_sites.get(cmd[3], (USER_SITE, True))
            return self.done(answer) if isinstance(answer, int) else self.done(0, json.dumps(answer) + "\n")
        container, args = cmd[1], cmd[2:]
        if args == ["sh", "-c", proof.STRESS_STATE]:
            if isinstance(self.state_fails, BaseException):
                raise self.state_fails
            if self.state_fails is not None:
                return self.done(self.state_fails)
            return self.done(0, "running\n" if self.stress else "none\n")
        if args == ["sh", "-c", proof.STRESS_STOP]:
            if isinstance(self.stop_fails, BaseException):
                raise self.stop_fails
            if self.stop_fails is not None:
                return self.done(self.stop_fails)
            word, self.stress = ("stopped" if self.stress else "none"), False
            return self.done(0, word + "\n")
        if args == ["pgrep", "-c", "-f", "done detfix-stress"]:
            return self.done(0 if self.stress else 1, f"{self.nproc if self.stress else 0}\n")
        if args == ["nproc"]:
            return self.done(0, f"{self.nproc}\n")
        if args == ["cat", "/proc/sys/kernel/randomize_va_space"]:
            return self.done(0, self.aslr)
        if args == ["cat", "/sys/fs/cgroup/cpu.max"]:
            return self.done(0, self.cpu_max + "\n")
        if args == ["sha256sum", "/etc/ardupilot/image-manifest.txt"]:
            return self.done(0, f"{self.manifests[container]}  /etc/ardupilot/image-manifest.txt\n")
        if args == ["sh", "-c", proof.PLANT_CLEAR]:
            self.wipe(container)
            return self.done()
        if args == ["sh", "-c", proof.PLANT_READ]:
            if self.read_raises is not None:
                raise self.read_raises
            return self.done(0, "".join(self.markers.get(container, []))) if self.markers_readable else self.done(1)
        if args[0] == "touch" and len(args) == 2 and args[1].startswith(proof.SENTINELS):
            self.sentinels.setdefault(container, set()).add(args[1])
            return self.done()
        if args[:4] == ["sh", "-c", proof.SENTINEL_CHECK, "sh"] and len(args) == 5:
            if isinstance(self.sentinel_fails, BaseException):
                raise self.sentinel_fails
            if self.sentinel_fails is not None:
                return self.done(self.sentinel_fails)
            return self.done(0, "present\n" if args[4] in self.sentinels.get(container, set()) else "absent\n")
        if args[:2] == ["test", "-x"]:
            return self.done(0 if args[2] in self.templates else 1)
        raise AssertionError(f"unexpected docker command: {cmd}")

    def wipe(self, container):
        '''A stop and start of container, or another run's clear: no marker or sentinel is left in its /tmp.'''
        self.markers[container], self.sentinels[container] = [], set()

    def run_one(self, cmd):
        '''docker run ... run_one.sh TEMPLATE TEST WRAPPER ...: write what the script leaves in /out.'''
        out = next(v[:-len(":/out")] for v in cmd if v.endswith(":/out"))
        rc, log, bins, native, wrapped = self.othercpu[cmd[cmd.index("/det/run_one.sh") + 2]]
        write(os.path.join(out, "test.log"), log.encode())
        if rc is not None:
            write(os.path.join(out, "rc"), f"{rc}\n".encode())
        if native is not None:
            write(os.path.join(out, "native-sitl.txt"), native.encode())
        if wrapped is not None:
            write(os.path.join(out, "wrapped-sitl.txt"), wrapped.encode())
        for name, data in bins.items():
            write(os.path.join(out, "dataflash", name), data)
        return self.done()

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

    def test_profiles_extra(self):
        # T25c's two profiles
        self.assertEqual(proof.PROFILES["hostile"],
                         proof.Profile("hostile", 16, False, None, "http://127.0.0.1:8001/autotest/api/", HOSTILE))
        self.assertEqual(proof.PROFILES["othercpu"],
                         proof.Profile("othercpu", 4, False, None, API, "ap-build-local", wrapper="qemu-aarch64 -cpu max"))

    def test_smoke_subset(self):
        # othercpu's default test set
        self.assertEqual(proof.SMOKE_SUBSET, SMOKE)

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

    def test_window_stop(self):
        # A1 Important 3: once a test fails no test starts. T0 is still running when T1 fails, and it
        # finishes only once the window has stopped; T2..T9 never start, at any thread switch interval
        tests = [f"test.Plane.T{n}" for n in range(10)]
        interval = sys.getswitchinterval()
        self.addCleanup(sys.setswitchinterval, interval)
        for switch in (1e-6, interval, 0.05):
            sys.setswitchinterval(switch)
            stop, started, lock = threading.Event(), [], threading.Lock()

            def run_one(test):
                with lock:
                    started.append(test)
                if test == tests[0]:
                    if not stop.wait(120):      # a hang guard only (D18)
                        raise AssertionError("the window never stopped")
                    return proof.Row(test, "SUCCESS", "b", "t", 0.0)
                raise RuntimeError("boom " + test)

            with self.assertRaisesRegex(RuntimeError, "boom test.Plane.T1"):
                proof.run_window(tests, 2, run_one, stop=stop)
            self.assertEqual(sorted(started), tests[:2], switch)

    def test_plant_read(self):
        # minor j: the read loop gives every marker line (an append-mode file can hold several), and names an
        # empty marker file and one it cannot read; every one is a violation, the suite listing's included
        markers = os.path.join(self.tmp, "markers")
        os.makedirs(markers)
        prefix = os.path.join(markers, "hostile-plant-mavextra.")
        for pid, text in ((11, "['-c', 'Plane']\n['x.py']\n"), (12, ""), (13, "['y.py']"), (15, " \n")):
            write(prefix + str(pid), text.encode())
        os.makedirs(prefix + "14")          # N5: a marker no user can read, root included
        script = proof.PLANT_READ.replace("/tmp/hostile-plant-mavextra.", prefix)
        self.assertNotEqual(script, proof.PLANT_READ)
        proc = subprocess.run(["sh", "-c", script], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(sorted(proc.stdout.splitlines()), sorted([
            "['-c', 'Plane']", "['x.py']", "empty marker " + prefix + "12", "['y.py']",
            "unreadable marker " + prefix + "14", "empty marker " + prefix + "15"]))
        self.assertEqual(sorted(proof.plant_violations(proc.stdout.splitlines())), sorted([
            "['-c', 'Plane']", "['x.py']", "empty marker " + prefix + "12", "['y.py']",
            "unreadable marker " + prefix + "14", "empty marker " + prefix + "15"]))

    def test_user_site_plant(self):
        # WP8 hostile fix, round 1: hostile/user-site/usercustomize.py, as the user site-packages of a Python
        # program, leaves the plant check's marker (the program's argv) when the program starts, and none with
        # PYTHONNOUSERSITE=1. Its marker path is moved under the test's directory
        base = os.path.join(self.tmp, "userbase")
        env = {name: value for name, value in os.environ.items() if name != "PYTHONNOUSERSITE"}
        env["PYTHONUSERBASE"] = base
        site = subprocess.run([sys.executable, "-c", "import site; print(site.getusersitepackages())"], env=env,
                              stdout=subprocess.PIPE, text=True, check=True).stdout.strip()
        self.assertTrue(site.startswith(base + os.sep), site)
        os.makedirs(site)
        prefix = os.path.join(self.tmp, "hostile-plant-mavextra.")
        plant = read(os.path.join(DET_DIR, "hostile", "user-site", "usercustomize.py"))
        self.assertEqual(plant.count(proof.MARKERS), 1)
        write(os.path.join(site, "usercustomize.py"), plant.replace(proof.MARKERS, prefix).encode())
        subprocess.run([sys.executable, "-c", "pass", "loaded"], env=env, check=True)
        subprocess.run([sys.executable, "-c", "pass", "not loaded"], env=dict(env, PYTHONNOUSERSITE="1"), check=True)
        markers = sorted(name for name in os.listdir(self.tmp) if name.startswith("hostile-plant-mavextra."))
        self.assertEqual([read(os.path.join(self.tmp, name)) for name in markers], ["['-c', 'loaded']\n"])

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
        # A1 Important 1 and minor c: a run that has not finished (no finished_utc), one without a windows record
        # (F3), or whose run.json cannot be read, is refused: exit 2, one line, nothing written
        for name, setup in (("unfinished", lambda: None),
                            ("no windows record", lambda: set_meta(run, finished_utc="2026-12-16T00:00:00Z")),
                            ("unreadable", lambda: write(os.path.join(run, "run.json"), b"{"))):
            setup()
            err = io.StringIO()
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
                self.assertEqual(proof.main(["desktop", run, os.path.join(desk, "lane0"), "--lane", "smoke"]), 2, name)
            self.assertEqual(len(err.getvalue().splitlines()), 1, name)
            self.assertFalse(os.path.exists(desk), name)
        make_run(run, {A: ("SUCCESS", {"00000001.BIN": b"x"}, ID + "\n"), "test.Plane.B": ("FAILURE", {}, ID + "\n")})
        set_meta(run, finished_utc="2026-12-16T00:00:00Z", windows=[])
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
        self.assertNotIn("load problems", read(readme))
        # A1 Important 2: a run's recorded load problems go into its lane
        set_meta(run, load_problems=["ap-build-local: the stress was not running at the end of the run (pkill exit 1)"])
        proof.desktop(run, os.path.join(desk, "lane4"), "smoke")
        self.assertIn("load problems: ap-build-local: the stress was not running at the end of the run (pkill exit 1)",
                      read(readme).split("## lane4", 1)[1])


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
        self.host = FakeHost({WARM: WARM_GOOD})
        patcher = mock.patch.object(proof, "_run", self.host)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.err = io.StringIO()

    def run_profile(self, profile, out, tests, **kwargs):
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(self.err):
            return proof.run_profile(profile, SHA, "fcpm/x", out, tests, **kwargs)

    def out(self, name):
        return os.path.join(self.tmp, name)

    def killed_after_window(self, profile, out, tests, after="run_window", **kwargs):
        '''run_profile, then the run directory and the fake host's stress rewound to how they stood when its
        window ended (or proof's function after returned or raised), its rows all landed or one raised: what a
        SIGKILL right then leaves (nothing after it ran). Returns what run_profile returned or raised.'''
        snapshot, stress, real = out + ".at-kill", [], getattr(proof, after)

        def then_snapshot(*args, **kw):
            try:
                return real(*args, **kw)
            finally:
                shutil.copytree(out, snapshot)
                stress.append(self.host.stress)

        with mock.patch.object(proof, after, then_snapshot):
            try:
                result = self.run_profile(profile, out, tests, **kwargs)
            except Exception as e:
                result = e
        shutil.rmtree(out)
        os.rename(snapshot, out)
        self.host.stress = stress[0]
        return result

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
                                               "load_problems", "started_utc", "finished_utc", "tests", "windows"]))
        self.assertEqual(meta["load_problems"], [])
        self.assertEqual(meta["windows"], [{"stamp": "20261216T000001Z", "rows": meta["windows"][0]["rows"],
                                            "end_check": "done", "load_problems": []}])
        self.assertEqual(sorted(meta["windows"][0]["rows"]), [A, B])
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
                self.host.reset({WARM: WARM_GOOD, A: GOOD})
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
        self.host.results[WARM] = WARM_GOOD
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
        self.assertLess(first_test, self.host.index(["exec", "ap-build-local", "sh", "-c", proof.STRESS_STOP]))
        self.assertFalse(self.host.stress)
        meta = json.loads(read(os.path.join(self.out("sat"), "run.json")))
        self.assertEqual((meta["concurrency"], meta["stress"], meta["cpus"]), (16, True, None))
        # a stress that died during the run makes the run exit 1, with every row a verdict
        self.host.kill_stress_on = {A}
        self.assertEqual(self.run_profile("saturated", self.out("sat2"), [A]), 1)
        self.assertEqual([r.state for r in proof.read_verdicts(self.out("sat2")).values()], ["SUCCESS"])
        self.assertEqual(meta_of(self.out("sat2"))["load_problems"],
                         ["ap-build-local: the stress was not running at the end of the run (pkill exit 1)"])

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
        # O1: a quota removed while the rows ran (here by a recreate from another shell) is a load problem
        self.host.nano, self.host.cpu_max, self.host.recreate_restores = "0", "max 100000", True
        self.host.kill_quota_on = {A}
        self.assertEqual(self.run_profile("throttled", self.out("thr3"), [A]), 1)
        self.assertEqual(meta_of(self.out("thr3"))["load_problems"],
                         ["ap-build-local: the quota was not in place at the end of the run (cpu.max 'max 100000')"])

    def test_stress_check_before_run(self):
        # O1: docker's own failures exit 1 with nothing printed, as pgrep finding no process does. The container
        # now reports the stress state in a word, so a failed check before a run is no "no stress": the run is
        # refused (exit 2, one line, nothing run)
        self.host.results[A] = GOOD
        self.host.state_fails = 1
        err = io.StringIO()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
            self.assertEqual(proof.run_profile("quiet", SHA, "fcpm/x", self.out("start"), [A]), 2)
        self.assertEqual(err.getvalue().splitlines(),
                         ["proof.py: ap-build-local: could not verify that no stress is running: docker exec: exit 1"])
        self.assertEqual(self.host.replica_runs(), [])

    def test_stress_check_at_end(self):
        # O1: at the end of a run, a failed stress check is a load problem naming its cause, so the run exits 1:
        # quiet, whose whole end check it is, and saturated, where it is not "the stress was not running"
        self.host.results[A] = GOOD
        for profile in ("quiet", "saturated"):
            with self.subTest(profile):
                self.host.stop_fails, self.host.stress = 1, False
                out = self.out(profile)
                self.assertEqual(self.run_profile(profile, out, [A]), 1)
                self.assertEqual(meta_of(out)["load_problems"], [
                    "ap-build-local: could not verify the stress state at the end of the run: docker exec: exit 1"])

    def test_restore_unverifiable(self):
        # O1: restore does not claim the stress gone when the stop could not be checked
        self.host.stress, self.host.stop_fails = True, 1
        err = io.StringIO()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
            self.assertEqual(proof.main(["restore"]), 1)
        self.assertIn("proof.py: ap-build-local: could not verify the stress state: docker exec: exit 1", err.getvalue())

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

    def test_resume_end_checks(self):
        # A1 Important 1: every exit is what run.json records, a --resume with nothing to run included
        self.host.results[A] = GOOD
        out = self.out("sat")
        self.assertEqual(self.run_profile("saturated", out, [A]), 0)
        # a recorded load problem keeps the run failed, and a finished run needs no replica command
        set_meta(out, load_problems=["ap-build-local: the stress was not running at the end of the run (pkill exit 1)"])
        self.host.clear()
        self.assertEqual(self.run_profile("saturated", out, [A], resume=True), 1)
        self.assertEqual(self.host.calls, [])
        # N2: the end check ran (it removed the stress and found nothing), then the invocation stopped before
        # finished_utc: the no-op resume repeats no check, so it records no false problem
        set_meta(out, load_problems=[], finished_utc=None)
        self.host.clear()
        self.assertEqual(self.run_profile("saturated", out, [A], resume=True), 0)
        self.assertEqual(meta_of(out)["load_problems"], [])
        self.assertTrue(meta_of(out)["finished_utc"])
        self.assertFalse([c for c in self.host.calls if proof.STRESS_STOP in c])
        # N3: a run killed after its last row (its end check never ran): its rows' load is unverified, so the
        # run exits 1 and says why. What removing the killed invocation's load finds (here nothing, as
        # proof.py restore ran first) is not held against the run: its window is unverified already
        out = self.out("killed")
        self.killed_after_window("saturated", out, [A])
        self.assertEqual((meta_of(out)["finished_utc"], meta_of(out)["windows"][0]["end_check"]), (None, None))
        self.assertTrue(self.host.stress)
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(proof.main(["restore"]), 0)
        self.assertEqual(self.run_profile("saturated", out, [A], resume=True), 1)
        stamp = meta_of(out)["windows"][0]["stamp"]
        self.assertEqual(meta_of(out)["load_problems"],
                         [f"load unverified for 1 rows run by an interrupted window ({stamp})"])
        self.assertEqual(meta_of(out)["windows"][0]["end_check"], "unverified")
        self.assertTrue(meta_of(out)["finished_utc"])
        # a window killed before any row landed leaves no row unverified; A is in it from its batch's start (N1)
        out = self.out("early")
        self.host.crash_on = {A}
        self.assertIsInstance(self.killed_after_window("saturated", out, [A]), OSError)
        self.host.crash_on = set()
        self.assertEqual(meta_of(out)["windows"][0]["rows"], [A])
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(proof.main(["restore"]), 0)        # the killed invocation left its stress running
        self.assertEqual(self.run_profile("saturated", out, [A], resume=True), 0)
        self.assertEqual(meta_of(out)["load_problems"], [])
        # a run.json without a valid windows record is never resumed: what its end checks found is unknown
        for windows in (None, [{"stamp": stamp, "rows": [A], "end_check": "maybe"}]):
            set_meta(out, windows=windows, finished_utc=None)
            self.host.clear()
            self.assertEqual(self.run_profile("saturated", out, [A], resume=True), 2, windows)
            self.assertEqual(self.host.calls, [])

    def test_windows_record_checked(self):
        # PE: a resumed run.json whose windows record is malformed is refused, one line and exit 2, before any
        # replica command: each window has exactly a window's keys, a string stamp, distinct rows that are the
        # run's tests, a known end_check and load_problems of strings
        self.host.results[A] = GOOD
        out = self.out("sat")
        self.assertEqual(self.run_profile("saturated", out, [A]), 0)
        good = meta_of(out)["windows"][0]
        bad = {
            "no end_check (PE)": {k: v for k, v in good.items() if k != "end_check"},
            "an unknown end_check": dict(good, end_check="maybe"),
            "an extra key": dict(good, plants=None),
            "a row not in the run": dict(good, rows=[A, "test.Plane.Nope"]),
            "a row twice": dict(good, rows=[A, A]),
            "a row not a string": dict(good, rows=[[A]]),
            "load_problems not strings": dict(good, load_problems=[1]),
            "a stamp not a string": dict(good, stamp=None),
            "not an object": [A],
        }
        for name, window in bad.items():
            with self.subTest(name):
                set_meta(out, windows=[window], finished_utc=None)
                self.host.clear()
                err = io.StringIO()
                with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
                    self.assertEqual(proof.run_profile("saturated", SHA, "fcpm/x", out, [A], resume=True), 2)
                self.assertEqual(len(err.getvalue().splitlines()), 1, err.getvalue())
                self.assertEqual(self.host.calls, [])
        set_meta(out, windows=[good])
        self.assertEqual(self.run_profile("saturated", out, [A], resume=True), 0)

    def test_interrupted_window(self):
        # N3: an invocation killed after its window, whose stress died while its rows ran, leaves no sign of it,
        # and the resume's own load passes its check; the killed window's rows are unverified, so it exits 1
        self.host.results.update({A: GOOD, B: ("FAILURE", ID + "\n" + BUILD_ERROR, {})})
        self.host.kill_stress_on = {A}
        out = self.out("sat")
        self.killed_after_window("saturated", out, [A, B])
        self.assertFalse(self.host.stress)
        self.host.kill_stress_on, self.host.results[B] = set(), GOOD
        self.assertEqual(self.run_profile("saturated", out, [A, B], resume=True), 1)
        windows = meta_of(out)["windows"]
        self.assertEqual(meta_of(out)["load_problems"],    # B was LOST, so it ran again: A is the unverified row
                         [f"load unverified for 1 rows run by an interrupted window ({windows[0]['stamp']})"])
        self.assertEqual([(sorted(w["rows"]), w["end_check"], w["load_problems"]) for w in windows],
                         [([A, B], "unverified", []), ([B], "done", [])])
        self.assertEqual({t: r.state for t, r in proof.read_verdicts(out).items()}, {A: "SUCCESS", B: "SUCCESS"})

    def test_window_record_first(self):
        # N3: a row is in its window's record before it is in verdicts.tsv, so whenever a SIGKILL lands, no
        # verdict is outside the record of a window
        self.host.results.update({A: GOOD, B: GOOD, C: GOOD})
        out, real, states = self.out("q"), proof._write_atomic, []

        def write_then_check(path, text):
            real(path, text)
            if os.path.exists(os.path.join(out, "verdicts.tsv")) and os.path.exists(os.path.join(out, "run.json")):
                states.append(set(proof.read_verdicts(out)) <= {t for w in meta_of(out)["windows"] for t in w["rows"]})

        with mock.patch.object(proof, "_write_atomic", write_then_check):
            self.assertEqual(self.run_profile("quiet", out, [A, B, C]), 0)
        self.assertEqual(sorted(proof.read_verdicts(out)), [A, C, B])
        self.assertGreater(len(states), 6)
        self.assertTrue(all(states), states)

    def test_noop_resume_busy(self):
        # N4: a no-op resume finishes nothing while another run uses the replica: exit 2, no command, and the
        # stress running there (here the killed invocation's, as another run's would be) is left alone
        self.host.results[A] = GOOD
        out = self.out("sat")
        self.killed_after_window("saturated", out, [A])
        self.api.status_default = {"running_count": 1, "repo_exists": True}
        self.host.clear()
        self.assertEqual(self.run_profile("saturated", out, [A], resume=True), 2)
        self.assertEqual(self.host.calls, [])
        self.assertTrue(self.host.stress)
        self.assertEqual((meta_of(out)["finished_utc"], meta_of(out)["windows"][0]["end_check"]), (None, None))
        self.api.status_default = {"running_count": 0, "repo_exists": True}
        self.assertEqual(self.run_profile("saturated", out, [A], resume=True), 1)
        self.assertFalse(self.host.stress)

    def test_load_problems_persist(self):
        # A1 Important 2: a load problem found by one invocation is kept by the next
        self.host.results.update({A: GOOD, B: ("FAILURE", ID + "\n" + BUILD_ERROR, {})})
        self.host.kill_stress_on = {A}
        out = self.out("sat")
        self.assertEqual(self.run_profile("saturated", out, [A, B]), 1)
        problems = meta_of(out)["load_problems"]
        self.assertEqual(len(problems), 1)
        self.assertIn("the stress was not running at the end of the run", problems[0])
        # the resume reruns B under a healthy stress; A ran unloaded, so the run stays failed
        self.host.kill_stress_on, self.host.results[B] = set(), GOOD
        self.assertEqual(self.run_profile("saturated", out, [A, B], resume=True), 1)
        self.assertEqual(meta_of(out)["load_problems"], problems)
        self.assertEqual({t: r.state for t, r in proof.read_verdicts(out).items()}, {A: "SUCCESS", B: "SUCCESS"})

    def test_run_load_checked(self):
        # minors a and e: a load that is not there once applied, or fails to apply, is removed and the run
        # exits 2 before any row; nothing of it is held against the run
        self.host.results[A] = GOOD
        self.host.start_stress = False        # docker exec -d returns 0, but no stress worker runs
        out = self.out("sat")
        with mock.patch.object(proof, "LOAD_CHECK_S", 0):
            self.assertEqual(self.run_profile("saturated", out, [A]), 2)
        self.assertEqual(self.host.replica_runs(), [WARM])
        self.assertIn(["exec", "ap-build-local", "sh", "-c", proof.STRESS_STOP], [c[1:] for c in self.host.calls])
        self.host.start_stress = True
        self.assertEqual(self.run_profile("saturated", out, [A], resume=True), 0)
        for name, values in (("quota not read back", {"quota_applies": False}), ("update fails", {"update_rc": 1})):
            with self.subTest(name):
                self.host.reset({WARM: WARM_GOOD, A: GOOD})
                for key, value in values.items():
                    setattr(self.host, key, value)
                self.assertEqual(self.run_profile("throttled", self.out(name), [A]), 2)
                self.assertEqual(self.host.replica_runs(), [WARM])
                self.assertEqual(len([c for c in self.host.calls if c[1:2] == ["compose"]]), 1)
                self.assertEqual((self.host.nano, self.host.cpu_max), ("0", "max 100000"))

    def test_run_slots(self):
        # minor b: a profile that runs 16 at a time needs the replica to report 16 usable SITL slots
        self.host.results.update({A: GOOD, WARM: ("SUCCESS", ID + "\n=== Waiting for SITL instance (13/13 free) ===\n", {})})
        self.assertEqual(self.run_profile("saturated", self.out("sat"), [A]), 2)
        self.assertEqual(self.host.replica_runs(), [WARM])
        self.assertFalse([c for c in self.host.calls if c[1:3] == ["exec", "-d"]])
        self.assertEqual(self.run_profile("quiet", self.out("quiet"), [A]), 0)      # 4 at a time needs no more
        self.host.results[WARM] = GOOD                                               # no report is no evidence
        self.assertEqual(self.run_profile("throttled", self.out("thr"), [A]), 2)
        # the recreate pins MAX_SITL_INSTANCES=19, whatever the shell's value
        self.host.results[WARM] = WARM_GOOD
        self.host.clear()
        with mock.patch.dict(os.environ, {"MAX_SITL_INSTANCES": "16"}):
            self.assertEqual(self.run_profile("throttled", self.out("thr2"), [A]), 0)
        self.assertEqual(self.host.envs[self.host.index(["compose"])]["MAX_SITL_INSTANCES"], "19")

    def test_run_crash(self):
        # minors d and e: caffeinate is reaped; an unexpected error stops the run with exit 3, its load removed,
        # and the unfinished run is never delivered
        self.host.results.update({A: GOOD, B: GOOD})
        tests_file = self.out("tests.txt")
        with open(tests_file, "w", encoding="utf-8") as f:
            f.write(f"{A}\n{B}\n")
        argv = ["run", "--profile", "saturated", "--commit", SHA, "--ref", "fcpm/x", "--tests-from", tests_file, "--out"]
        for name, crash, rc in (("normal", set(), 0), ("crash", {B}, 3)):
            with self.subTest(name):
                awake = FakeAwake()
                self.host.crash_on = crash
                with mock.patch.object(proof, "_keep_awake", lambda: awake), \
                        contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                    self.assertEqual(proof.main(argv + [self.out(name)]), rc)
                self.assertEqual(awake.calls, ["terminate", "wait"])
                self.assertFalse(self.host.stress)
        self.assertIsNone(meta_of(self.out("crash"))["finished_utc"])
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(proof.main(["desktop", self.out("crash"), self.out("desk/crash"), "--lane", "x"]), 2)
        self.assertFalse(os.path.exists(self.out("desk")))

    def test_plants(self):
        # nothing may load the plant, the service's suite listing (python3 -c <snippet> <vehicle>) included
        self.assertEqual(proof.plant_violations(["['-c', 'Plane']\n", "['Tools/autotest/autotest.py', 'test.Plane.X']\n"]),
                         ["['-c', 'Plane']", "['Tools/autotest/autotest.py', 'test.Plane.X']"])
        self.host.results.update({A: GOOD, B: GOOD})
        # H40: the hostile replica must run the local replica's image and manifest
        self.host.images[HOSTILE] = "sha256:" + "e" * 64
        self.assertEqual(self.run_profile("hostile", self.out("h0"), [A, B]), 2)
        self.assertEqual(self.host.replica_runs(), [])
        self.host.images[HOSTILE] = IMG
        # a marker from before the run is cleared first; the markers are read after the last test, and a run
        # that left none passes
        self.host.markers[HOSTILE] = ["['old']\n"]
        out = self.out("h1")
        self.assertEqual(self.run_profile("hostile", out, [A, B]), 0)
        self.assertEqual(read(os.path.join(out, "plant-markers.txt")), "")
        self.assertEqual(json.loads(read(os.path.join(out, "run.json")))["plant_violations"], [])
        runs = self.host.run_indices()
        self.assertEqual(self.host.calls[runs[0]][2:6], ["--api", self.api.url, "--container", HOSTILE])
        clear = "rm -f /tmp/hostile-plant-mavextra.* /tmp/hostile-plant-run.*"
        self.assertLess(self.host.index(["exec", HOSTILE, "sh", "-c", clear]), self.host.index(["exec", HOSTILE, "touch"]))
        self.assertLess(self.host.index(["exec", HOSTILE, "touch"]), runs[0])        # N1: before the warm-up
        self.assertLess(runs[-1], self.host.index(["exec", HOSTILE, "sh", "-c", proof.PLANT_READ]))
        # a plant that a test ran makes the run exit 1 and is recorded; the rows stay verdicts
        self.host.plants = {B: "['Tools/autotest/autotest.py', 'test.QuadPlane.B']\n"}
        out = self.out("h2")
        self.assertEqual(self.run_profile("hostile", out, [A, B]), 1)
        self.assertEqual(meta_of(out)["plant_violations"], ["['Tools/autotest/autotest.py', 'test.QuadPlane.B']"])
        self.assertEqual({t: r.state for t, r in proof.read_verdicts(out).items()}, {A: "SUCCESS", B: "SUCCESS"})
        # A1 Important 1: its --resume with nothing to run still exits 1, with no replica command
        self.host.clear()
        self.assertEqual(self.run_profile("hostile", out, [A, B], resume=True), 1)
        self.assertEqual(self.host.calls, [])
        # A1 Important 2: its delivery names the violation in the lane
        proof.desktop(out, self.out("desk/h2"), "hostile smoke")
        self.assertIn("plant violations: ['Tools/autotest/autotest.py', 'test.QuadPlane.B']", read(self.out("desk/README.md")))
        # A1 Important 2: a resume merges its reading with the run's earlier ones, even after a restart emptied /tmp
        self.host.plants, self.host.results[B] = {A: "['x.py']\n"}, ("FAILURE", BUILD_ERROR, {})
        out = self.out("h3")
        self.assertEqual(self.run_profile("hostile", out, [A, B]), 1)
        self.host.wipe(HOSTILE)
        self.host.plants, self.host.results[B] = {}, GOOD
        self.assertEqual(self.run_profile("hostile", out, [A, B], resume=True), 1)
        self.assertEqual(meta_of(out)["plant_violations"], ["['x.py']"])
        self.assertEqual(read(os.path.join(out, "plant-markers.txt")), "['x.py']\n")
        # A1 Important 1: a run killed after its last row (its markers never read) has them read by a --resume with
        # nothing to run, its sentinel showing /tmp still holds them
        self.host.plants = {A: "['y.py']\n"}
        out = self.out("h5")
        self.killed_after_window("hostile", out, [A])
        self.assertNotIn("plant_violations", meta_of(out))
        self.assertEqual(self.run_profile("hostile", out, [A], resume=True), 1)
        self.assertEqual(meta_of(out)["plant_violations"], ["['y.py']"])
        self.assertEqual(meta_of(out)["windows"][0]["plants"], "read")
        # and a finished hostile run with no plant record fails: plant_violations must be present and empty
        drop_meta(out, "plant_violations")
        self.assertEqual(self.run_profile("hostile", out, [A], resume=True), 1)
        # markers that cannot be read fail the run (exit 1), never pass it; the run stays unfinished until a resume
        # reads its window (I1), and is then delivered with the failed read named
        self.host.markers_readable = False
        out = self.out("h4")
        self.assertEqual(self.run_profile("hostile", out, [A]), 1)
        self.assertEqual(len(meta_of(out)["plant_violations"]), 1)
        self.host.markers_readable = True
        self.assertEqual(self.run_profile("hostile", out, [A], resume=True), 1)
        proof.desktop(out, self.out("desk/h4"), "hostile smoke")
        self.assertIn("plant violations: plant markers not read: docker exec ap-build-hostile: exit 1",
                      read(self.out("desk/README.md")).split("## h4", 1)[1])

    def test_user_site_plant_can_fire(self):
        # WP8 hostile fix, round 1: a hostile run starts only if its user-site plant can fire. The service user's
        # Python (asked with -s, so that asking cannot load the plant) must read its user site from where the
        # compose file mounts the plant, and usercustomize.py must be there. Otherwise the run is refused before
        # anything runs (exit 2, one line): a plant that cannot fire would pass any run
        self.assertIn(f"- ./user-site:{USER_SITE}:ro\n", read(os.path.join(DET_DIR, "hostile", "docker-compose.hostile.yml")))
        self.host.results.update({A: GOOD, B: GOOD})
        other = USER_SITE.replace("python3.10", "python3.12")
        for name, answer, why in (
                ("another Python", [other, True], f"the service user's Python reads its user site from {other}"),
                ("the plant missing", [USER_SITE, False], f"{USER_SITE}/usercustomize.py is missing"),
                ("the query failed", 125, "could not ask the service user's Python for its user site: exit 125")):
            with self.subTest(name):
                self.host.clear()
                self.host.user_sites[HOSTILE], self.err = answer, io.StringIO()
                self.assertEqual(self.run_profile("hostile", self.out(name), [A, B]), 2)
                lines = self.err.getvalue().splitlines()
                self.assertEqual(len(lines), 1, lines)
                self.assertRegex(lines[0], f"^proof.py: {HOSTILE}: .*{re.escape(why)}")
                self.assertEqual(self.host.replica_runs(), [])
                self.assertNotIn(["exec", HOSTILE, "sh", "-c", proof.PLANT_CLEAR], [c[1:] for c in self.host.calls])
        self.host.clear()
        self.host.user_sites[HOSTILE] = [USER_SITE, True]
        self.assertEqual(self.run_profile("hostile", self.out("fires"), [A, B]), 0)
        asked = [n for n, c in enumerate(self.host.calls) if c[1:4] == ["exec", "--user", "ardupilot"]]
        self.assertEqual([self.host.calls[n][4:8] for n in asked], [[HOSTILE, "python3", "-s", "-c"]])
        self.assertLess(asked[0], self.host.run_indices()[0])          # before the warm-up

    def test_listing_marker_is_violation(self):
        # WP8 hostile fix: the service's suite listings run in its clean environment, as its builds do, so no
        # service process may load the plant. A marker of the listing's `python3 -c <snippet> <vehicle>`, which the
        # plant check used to pass, is a violation like any other: recorded and printed, and the run exits 1
        self.assertEqual(proof.plant_violations(["['-c', 'Plane']\n"]), ["['-c', 'Plane']"])
        self.host.results.update({A: GOOD, B: GOOD})
        self.host.plants = {A: "['-c', 'Plane']\n"}
        out = self.out("listing")
        self.assertEqual(self.run_profile("hostile", out, [A, B]), 1)
        self.assertEqual(meta_of(out)["plant_violations"], ["['-c', 'Plane']"])
        self.assertEqual(read(os.path.join(out, "plant-markers.txt")), "['-c', 'Plane']\n")
        self.assertIn("proof.py: hostile plant executed: ['-c', 'Plane']\n", self.err.getvalue())
        self.assertEqual({t: r.state for t, r in proof.read_verdicts(out).items()}, {A: "SUCCESS", B: "SUCCESS"})

    def main(self, argv):
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            return proof.main(argv)

    def lane(self, out, name):
        """Deliver out as lane name; that lane's README.md text."""
        self.assertEqual(self.main(["desktop", out, self.out(f"desk/{name}"), "--lane", name]), 0)
        return read(self.out("desk/README.md")).split(f"## {name}\n", 1)[1].split("\n## ", 1)[0]

    def hostile_a_then_b(self):
        """A hostile run of A and B one at a time, A first: its argv for an --out."""
        patcher = mock.patch.dict(proof.PROFILES, {HOSTILE_PROFILE: dataclasses.replace(
            proof.PROFILES[HOSTILE_PROFILE], concurrency=1)})
        patcher.start()
        self.addCleanup(patcher.stop)
        tests_file = self.out("tests.txt")
        with open(tests_file, "w", encoding="utf-8") as f:
            f.write(f"{A}\n{B}\n")
        self.host.results.update({A: GOOD, B: GOOD})
        return lambda out: ["run", "--profile", HOSTILE_PROFILE, "--commit", SHA, "--ref", "fcpm/x",
                            "--tests-from", tests_file, "--out", out]

    def test_plant_evidence_exit3(self):
        # N1: /tmp is a tmpfs that a stop and start (Task 39 Step 3) or another run's clear empties. The probe:
        # A plants a violation, B's fetch raises (exit 3), then /tmp is emptied. The window's end read A's
        # marker first, so the resume fails with it
        argv = self.hostile_a_then_b()
        self.host.plants, self.host.crash_on = {A: PLANTED + "\n"}, {B}
        out = self.out("probe")
        self.assertEqual(self.main(argv(out)), 3)
        self.assertEqual(meta_of(out)["plant_violations"], [PLANTED])
        self.host.wipe(HOSTILE)
        self.host.plants, self.host.crash_on = {}, set()
        self.assertEqual(self.main(argv(out) + ["--resume"]), 1)
        self.assertEqual(meta_of(out)["plant_violations"], [PLANTED])
        self.assertIn("plant violations: " + PLANTED, self.lane(out, "probe"))
        # exit 3 whose end-of-window reading raised too: that reading is a violation at once, like a non-zero
        # exit; after /tmp is emptied, the window's markers (warm-up, A and B) are lost, a second one
        not_read = "plant markers not read: docker exec ap-build-hostile: OSError: docker exec of the plant read failed"
        self.host.plants, self.host.crash_on = {A: PLANTED + "\n"}, {B}
        self.host.read_raises = OSError("docker exec of the plant read failed")
        out = self.out("exit3")
        self.assertEqual(self.main(argv(out)), 3)
        self.assertEqual(meta_of(out)["plant_violations"], [not_read])
        self.host.wipe(HOSTILE)
        self.host.plants, self.host.crash_on, self.host.read_raises = {}, set(), None
        self.assertEqual(self.main(argv(out) + ["--resume"]), 1)
        violations = meta_of(out)["plant_violations"]
        self.assertEqual((len(violations), violations[0]), (2, not_read))
        self.assertRegex(violations[1], lost(3))
        self.assertEqual([w["plants"] for w in meta_of(out)["windows"]], ["lost", "read"])
        self.assertIn("plant violations: " + "; ".join(violations), self.lane(out, "exit3"))
        # PB: the same with no row landed (A's fetch raises): A's batch is in the window from its start
        self.host.plants, self.host.crash_on = {A: PLANTED + "\n"}, {A}
        self.host.read_raises = OSError("docker exec of the plant read failed")
        out = self.out("pb")
        self.assertEqual(self.main(argv(out)), 3)
        self.assertEqual((meta_of(out)["plant_violations"], meta_of(out)["windows"][0]["rows"]), ([not_read], [A]))
        self.host.wipe(HOSTILE)
        self.host.plants, self.host.crash_on, self.host.read_raises = {}, set(), None
        self.assertEqual(self.main(argv(out) + ["--resume"]), 1)
        violations = meta_of(out)["plant_violations"]
        self.assertEqual((len(violations), violations[0]), (2, not_read))
        self.assertRegex(violations[1], lost(2))
        self.assertIn("plant violations: " + "; ".join(violations), self.lane(out, "pb"))

    def test_plant_evidence_killed(self):
        # N1: a signal kill (nothing after the window runs: no reading), then /tmp emptied: the same
        argv = self.hostile_a_then_b()
        self.host.plants, self.host.crash_on = {A: PLANTED + "\n"}, {B}
        out = self.out("killed")
        self.assertIsInstance(self.killed_after_window(HOSTILE_PROFILE, out, [A, B]), OSError)
        self.host.wipe(HOSTILE)
        self.host.plants, self.host.crash_on = {}, set()
        self.assertEqual(self.main(argv(out) + ["--resume"]), 1)
        lost_now = meta_of(out)["plant_violations"]
        self.assertEqual(len(lost_now), 1, lost_now)
        self.assertRegex(lost_now[0], lost(3))
        self.assertIn("plant violations: " + lost_now[0], self.lane(out, "killed"))
        # killed after its last row, then /tmp emptied: the resume with nothing to run finds it too
        self.host.plants = {A: PLANTED + "\n"}
        out = self.out("killed-noop")
        self.assertEqual(self.killed_after_window(HOSTILE_PROFILE, out, [A, B]), 1)
        self.host.wipe(HOSTILE)
        self.host.plants = {}
        self.assertEqual(self.main(argv(out) + ["--resume"]), 1)
        lost_now = meta_of(out)["plant_violations"]
        self.assertEqual(len(lost_now), 1, lost_now)
        self.assertRegex(lost_now[0], lost(3))
        # PA: killed before any row landed (A's batch ran and planted, its fetch raised), then /tmp emptied:
        # A's batch is in the window from its start, so its lost markers fail the run; and so do they when A
        # planted nothing, the case round 2 passed (no marker can prove a batch planted nothing)
        for name, plants in (("pa", {A: PLANTED + "\n"}), ("killed-early", {})):
            with self.subTest(name):
                self.host.plants, self.host.crash_on = plants, {A}
                out = self.out(name)
                self.assertIsInstance(self.killed_after_window(HOSTILE_PROFILE, out, [A, B]), OSError)
                self.assertEqual(meta_of(out)["windows"][0]["rows"], [A])
                self.host.wipe(HOSTILE)
                self.host.plants, self.host.crash_on = {}, set()
                self.assertEqual(self.main(argv(out) + ["--resume"]), 1)
                lost_now = meta_of(out)["plant_violations"]
                self.assertEqual(len(lost_now), 1, lost_now)
                self.assertRegex(lost_now[0], lost(2))
                self.assertEqual(meta_of(out)["load_problems"], [])         # A's row never landed (N3)
                self.assertIn("plant violations: " + lost_now[0], self.lane(out, name))

    def test_plant_evidence_warmup(self):
        # N1: the sentinel is written before the warm-up, so the warm-up's markers are covered too. /tmp emptied
        # right after the warm-up, while the run goes on: the window's end finds the sentinel gone
        argv = self.hostile_a_then_b()
        warm = "['Tools/autotest/autotest.py', 'test.Plane.GetCapabilities']\n"
        self.host.plants, self.host.wipe_on = {WARM: warm}, {WARM}
        out = self.out("wiped")
        self.assertEqual(self.main(argv(out)), 1)
        lost_now = meta_of(out)["plant_violations"]
        self.assertEqual(len(lost_now), 1, lost_now)
        self.assertRegex(lost_now[0], lost(3))
        # killed after the warm-up and the load check, before any row, then /tmp emptied: the window was
        # recorded before its warm-up, so the resume finds the warm-up's markers lost
        self.host.wipe_on = set()
        out = self.out("killed-warm")
        self.killed_after_window(HOSTILE_PROFILE, out, [A, B], after="_verify_load")
        self.assertEqual([(w["rows"], w["end_check"], w["plants"]) for w in meta_of(out)["windows"]], [([], None, None)])
        self.host.wipe(HOSTILE)
        self.host.plants = {}
        self.assertEqual(self.main(argv(out) + ["--resume"]), 1)
        lost_now = meta_of(out)["plant_violations"]
        self.assertEqual(len(lost_now), 1, lost_now)
        self.assertRegex(lost_now[0], lost(1))
        self.assertEqual(meta_of(out)["load_problems"], [])

    def test_plant_evidence_resume_warmup(self):
        # F1: a resume writes the sentinel before its warm-up too. Its warm-up plants a marker and /tmp is
        # emptied right after it, while the resume goes on: the window's end finds the sentinel gone
        argv = self.hostile_a_then_b()
        self.host.results[B] = ("FAILURE", ID + "\n" + BUILD_ERROR, {})
        out = self.out("resume-warm")
        self.assertEqual(self.main(argv(out)), 1)               # B is LOST; the window's markers stored, clean
        warm = "['Tools/autotest/autotest.py', 'test.Plane.GetCapabilities']\n"
        self.host.results[B], self.host.plants, self.host.wipe_on = GOOD, {WARM: warm}, {WARM}
        self.assertEqual(self.main(argv(out) + ["--resume"]), 1)
        violations = meta_of(out)["plant_violations"]
        self.assertEqual(len(violations), 1, violations)
        self.assertRegex(violations[0], lost(2))                # the resume's warm-up and B
        self.assertEqual([w["plants"] for w in meta_of(out)["windows"]], ["read", "lost"])

    def test_plant_read_undecodable(self):
        # F1: a plant read whose output does not decode (a ValueError from the read) is a recorded violation, as
        # a non-zero exit is, and the run exits 1
        argv = self.hostile_a_then_b()
        self.host.read_raises = UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte")
        out = self.out("undecodable")
        self.assertEqual(self.main(argv(out)), 1)
        self.assertEqual(meta_of(out)["plant_violations"], [
            "plant markers not read: docker exec ap-build-hostile: UnicodeDecodeError: 'utf-8' codec can't decode "
            "byte 0xff in position 0: invalid start byte"])

    def test_plant_sentinel_check_fails(self):
        # F2: a sentinel check that ran and found no sentinel records that /tmp was emptied; one that failed (an
        # error raised, or docker's own exit status) records that it failed. Either is a violation: the window is
        # not counted clean, and the run exits 1
        argv = self.hostile_a_then_b()
        # M1: the check itself says present or absent; docker's own failures exit 1 with nothing printed, so its
        # exit status alone never decides "absent"
        for name, setup, expected in (
                ("not found", lambda: self.host.wipe_on.add(B), lost(3)),
                ("raised", lambda: setattr(self.host, "sentinel_fails", OSError("fork failed")),
                 "^" + re.escape(UNVERIFIABLE.format("OSError: fork failed", 3)) + "$"),
                ("docker failed", lambda: setattr(self.host, "sentinel_fails", 125),
                 "^" + re.escape(UNVERIFIABLE.format("exit 125", 3)) + "$"),
                ("docker exit 1, nothing printed", lambda: setattr(self.host, "sentinel_fails", 1),
                 "^" + re.escape(UNVERIFIABLE.format("exit 1", 3)) + "$"),
                ("exit 0, no word", lambda: setattr(self.host, "sentinel_fails", 0),
                 "^" + re.escape(UNVERIFIABLE.format("the check reported ''", 3)) + "$")):
            with self.subTest(name):
                self.host.wipe_on, self.host.sentinel_fails = set(), None
                setup()
                out = self.out(name)
                self.assertEqual(self.main(argv(out)), 1)
                violations = meta_of(out)["plant_violations"]
                self.assertEqual(len(violations), 1, violations)
                self.assertRegex(violations[0], expected)
                self.assertEqual([w["plants"] for w in meta_of(out)["windows"]], ["lost"])
        # and present: the window's markers are stored, and the run passes
        self.host.wipe_on, self.host.sentinel_fails = set(), None
        out = self.out("present")
        self.assertEqual(self.main(argv(out)), 0)
        self.assertEqual((meta_of(out)["plant_violations"], [w["plants"] for w in meta_of(out)["windows"]]), ([], ["read"]))

    def test_plant_evidence_kept(self):
        # N1: a correct run is never refused. Its window's reading (no marker) was stored, then the container
        # restarted: the resume passes, and so does a resume with nothing to run after another restart
        argv = self.hostile_a_then_b()
        self.host.results[B] = ("FAILURE", ID + "\n" + BUILD_ERROR, {})
        out = self.out("restarted")
        self.assertEqual(self.main(argv(out)), 1)               # B is LOST
        self.host.wipe(HOSTILE)
        self.host.results[B], self.host.plants = GOOD, {}
        self.assertEqual(self.main(argv(out) + ["--resume"]), 0)
        self.assertEqual(meta_of(out)["plant_violations"], [])
        set_meta(out, finished_utc=None)
        self.host.wipe(HOSTILE)
        self.assertEqual(self.main(argv(out) + ["--resume"]), 0)
        # a resume refused at its warm-up reads that warm-up's markers before it exits, so a restart after it
        # loses nothing: the next resume passes
        out2 = self.out("refused")
        self.host.results[B] = ("FAILURE", ID + "\n" + BUILD_ERROR, {})
        self.assertEqual(self.main(argv(out2)), 1)
        self.host.results[WARM], self.host.results[B] = ("FAILURE", BUILD_ERROR, {}), GOOD
        self.assertEqual(self.main(argv(out2) + ["--resume"]), 2)
        self.assertEqual([w["plants"] for w in meta_of(out2)["windows"]], ["read", "read"])
        self.host.wipe(HOSTILE)
        self.host.results[WARM] = WARM_GOOD
        self.assertEqual(self.main(argv(out2) + ["--resume"]), 0)

    def test_plant_print_breaks(self):
        # PD: a window's plants and the violations its reading found are written together, before anything
        # is printed, so a stderr that breaks on the violation's line (a dead tee) cannot leave the window read
        # without the violation
        argv = self.hostile_a_then_b()
        self.host.results[B] = ("FAILURE", ID + "\n" + BUILD_ERROR, {})
        out = self.out("pd")
        self.assertEqual(self.main(argv(out)), 1)               # B is LOST; the window's markers stored, clean
        planted_b = PLANTED.replace("Plane.A", "QuadPlane.B")
        self.host.results[B], self.host.plants = GOOD, {B: planted_b + "\n"}
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(BreakOnce("hostile plant executed")):
            self.assertEqual(proof.main(argv(out) + ["--resume"]), 3)
        self.assertEqual(meta_of(out)["plant_violations"], [planted_b])
        self.host.plants = {}
        self.assertEqual(self.main(argv(out) + ["--resume"]), 1)
        self.assertIn("plant violations: " + planted_b, self.lane(out, "pd"))
        # the same where nothing writes run.json after the reading: a killed run's resume with nothing to run
        # reads its window's markers last; they are written before the line that breaks
        self.host.plants = {B: planted_b + "\n"}
        out = self.out("pd-noop")
        self.assertEqual(self.killed_after_window(HOSTILE_PROFILE, out, [A, B]), 1)
        self.host.plants = {}
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(BreakOnce("hostile plant executed")):
            self.assertEqual(proof.main(argv(out) + ["--resume"]), 3)
        self.assertEqual((meta_of(out)["plant_violations"], meta_of(out)["windows"][0]["plants"]), ([planted_b], "read"))

    def test_pending_window_not_delivered(self):
        # F3, probe Q2: a resume killed in its warm-up (which planted) leaves its window pending. The run is not
        # finished until a later invocation ends that window, so desktop refuses it (exit 2, one line, nothing
        # written), and still does with finished_utc set by hand. The next resume records what that warm-up
        # planted, and the delivered lane names it
        argv = self.hostile_a_then_b()
        self.host.results[B] = ("FAILURE", ID + "\n" + BUILD_ERROR, {})
        out = self.out("q2")
        self.assertEqual(self.main(argv(out)), 1)               # finished, B LOST
        finished = meta_of(out)["finished_utc"]
        warm = "['Tools/autotest/autotest.py', 'test.Plane.GetCapabilities']"
        self.host.results[B], self.host.plants = GOOD, {WARM: warm + "\n"}
        self.killed_after_window(HOSTILE_PROFILE, out, [A, B], after="_warmup", resume=True)
        self.assertEqual([(w["rows"], w["end_check"], w["plants"]) for w in meta_of(out)["windows"]],
                         [([A, B], "done", "read"), ([], None, None)])
        self.assertIsNone(meta_of(out)["finished_utc"])
        for name, setup in (("as killed", lambda: None), ("finished_utc set", lambda: set_meta(out, finished_utc=finished))):
            with self.subTest(name):
                setup()
                err = io.StringIO()
                with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
                    self.assertEqual(proof.main(["desktop", out, self.out("desk/q2"), "--lane", "q2"]), 2)
                self.assertEqual(len(err.getvalue().splitlines()), 1, err.getvalue())
                self.assertIn("it has not finished", err.getvalue())
                self.assertFalse(os.path.exists(self.out("desk")))
        self.host.plants = {}
        self.assertEqual(self.main(argv(out) + ["--resume"]), 1)
        self.assertEqual(meta_of(out)["plant_violations"], [warm])
        self.assertIn("plant violations: " + warm, self.lane(out, "q2"))

    def test_refused_resume_stays_finished(self):
        # F3: a resume refused before its first batch, its window then ended with its markers stored, leaves the
        # run as it found it: finished, and deliverable
        argv = self.hostile_a_then_b()
        self.host.results[B] = ("FAILURE", ID + "\n" + BUILD_ERROR, {})
        out = self.out("refused")
        self.assertEqual(self.main(argv(out)), 1)
        finished = meta_of(out)["finished_utc"]
        self.host.results[WARM] = ("FAILURE", BUILD_ERROR, {})           # the resume's warm-up has no verdict
        self.assertEqual(self.main(argv(out) + ["--resume"]), 2)
        self.assertEqual(meta_of(out)["finished_utc"], finished)
        self.assertEqual([(w["rows"], w["end_check"], w["plants"]) for w in meta_of(out)["windows"]],
                         [([A, B], "done", "read"), ([], "done", "read")])
        self.assertIn("GREEN 1, RED 1", self.lane(out, "refused"))
        # but not when that window's reading fails: it stays pending, so the run stays unfinished
        self.host.read_raises = OSError("docker exec of the plant read failed")
        self.assertEqual(self.main(argv(out) + ["--resume"]), 2)
        self.assertEqual((meta_of(out)["finished_utc"], meta_of(out)["windows"][2]["plants"]), (None, None))
        # nor when the resume started a batch and then stopped early (exit 3): the run is unfinished until a
        # resume ends a window that ran every test left
        self.host.read_raises, self.host.results[WARM] = None, WARM_GOOD
        out = self.out("stopped")
        self.assertEqual(self.main(argv(out)), 1)                       # B is LOST
        self.host.results[B], self.host.crash_on = GOOD, {B}
        self.assertEqual(self.main(argv(out) + ["--resume"]), 3)
        self.assertEqual((meta_of(out)["finished_utc"], meta_of(out)["windows"][1]["rows"]), (None, [B]))

    def test_unread_window_resumed(self):
        # I1: finished_utc is set only when no window is pending. The plant read fails at the window's end and
        # again at the finish, the sentinel still there: the run exits 1 unfinished, and desktop refuses it with
        # the --resume hint. A resume with the read working, no rows left, reads the window and finishes: exit 1
        # (the failed read stays a violation), and desktop delivers the lane naming it
        argv = self.hostile_a_then_b()
        undecodable = UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte")
        for name, field, value, violation in (
                ("exit1", "markers_readable", False, "plant markers not read: docker exec ap-build-hostile: exit 1"),
                ("undecodable", "read_raises", undecodable,          # F1 (2)'s read
                 "plant markers not read: docker exec ap-build-hostile: UnicodeDecodeError: 'utf-8' codec can't decode "
                 "byte 0xff in position 0: invalid start byte")):
            with self.subTest(name):
                saved = getattr(self.host, field)
                setattr(self.host, field, value)
                out = self.out(name)
                self.assertEqual(self.main(argv(out)), 1)
                self.assertEqual((meta_of(out)["finished_utc"], [w["plants"] for w in meta_of(out)["windows"]]),
                                 (None, [None]))
                err = io.StringIO()
                with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
                    self.assertEqual(proof.main(["desktop", out, self.out(f"desk/{name}"), "--lane", name]), 2)
                self.assertTrue(err.getvalue().rstrip().endswith("--resume it"), err.getvalue())
                setattr(self.host, field, saved)
                self.assertEqual(self.main(argv(out) + ["--resume"]), 1)
                self.assertTrue(meta_of(out)["finished_utc"])
                self.assertEqual([w["plants"] for w in meta_of(out)["windows"]], ["read"])
                self.assertEqual(meta_of(out)["plant_violations"], [violation])
                self.assertIn("plant violations: " + violation, self.lane(out, name))
        # a run.json that holds a pending window beside a finished_utc (written before this rule) is resolved
        # by a resume with no rows left as well, and then delivered
        self.host.markers_readable = False
        out = self.out("legacy")
        self.assertEqual(self.main(argv(out)), 1)
        set_meta(out, finished_utc="2026-12-16T00:00:00Z")
        self.host.markers_readable = True
        self.assertEqual(self.main(argv(out) + ["--resume"]), 1)
        self.assertEqual([w["plants"] for w in meta_of(out)["windows"]], ["read"])
        self.assertIn("plant violations: plant markers not read", self.lane(out, "legacy"))

    def test_gate_delivers_resumed_run(self):
        # I1: gate.py --desk delivers each run that exits 0 or 1 (J8). Here the hostile run's plant reads fail
        # and it is resumed, the read working, before the gate delivers it: the gate delivers both runs and fails
        # on the failed read (exit 1), not exit 2 through desktop's refusal
        sample = self.out("sample.txt")
        with open(sample, "w", encoding="utf-8") as f:
            f.write(f"{A}\tSUCCESS\n{B}\tSUCCESS\n")
        self.host.results.update({A: GOOD, B: GOOD})
        real = proof.run_profile

        def run_profile(profile, commit, ref, out, tests):
            if profile != HOSTILE_PROFILE:
                return real(profile, commit, ref, out, tests)
            self.host.markers_readable = False
            self.assertEqual(real(profile, commit, ref, out, tests), 1)
            self.host.markers_readable = True
            return real(profile, commit, ref, out, tests, resume=True)

        desk = self.out("desk")
        argv = ["--commit", SHA, "--ref", "fcpm/x", "--out", self.out("gate"), "--sample", sample,
                "--desk", os.path.join(desk, "gate-{profile}"), "--lane", "gate, {profile}"]
        stdout, stderr = io.StringIO(), io.StringIO()
        with mock.patch.object(proof, "list_tests", lambda commit: [A, B]), \
                mock.patch.object(proof, "run_profile", run_profile), \
                contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            rc = gate.main(argv)
        not_read = "plant markers not read: docker exec ap-build-hostile: exit 1"
        self.assertEqual(rc, 1, stderr.getvalue()[-500:])
        self.assertTrue(stdout.getvalue().splitlines()[-1].startswith("GATE: FAIL: "), stdout.getvalue())
        self.assertIn("hostile plant violation: " + not_read, stdout.getvalue().splitlines()[-1])
        self.assertIn("plant violations: " + not_read, read(os.path.join(desk, "README.md")).split("## gate-hostile", 1)[1])

    def test_plant_record_checked(self):
        # N1: a resumed hostile run.json needs its sentinel's name and a valid plants record for each window
        argv = self.hostile_a_then_b()
        out = self.out("run")
        self.assertEqual(self.main(argv(out)), 0)
        good = meta_of(out)
        self.assertRegex(good["plant_sentinel"], r"^[0-9a-f]{32}$")
        self.assertEqual([w["plants"] for w in good["windows"]], ["read"])
        for key, value in (("plant_sentinel", "../x"), ("windows", [dict(good["windows"][0], plants="?")]),
                           ("windows", [{k: v for k, v in good["windows"][0].items() if k != "plants"}])):
            set_meta(out, **dict(good, **{key: value}))
            self.assertEqual(self.main(argv(out) + ["--resume"]), 2, key)
        set_meta(out, **good)
        self.assertEqual(self.main(argv(out) + ["--resume"]), 0)

    def test_native(self):
        lines = ["qemu-aarch64 -cpu max /d/build/sitl/bin/arduplane -w", "/d/build/sitl/bin/arduplane --home x",
                 "build/sitl/bin/arduplane.real -I 3"]
        self.assertEqual(proof.native_sitl(lines), lines[1:])
        # minor h: the watcher's positive evidence, SITL under the wrapper
        others = ["python3 Tools/autotest/autotest.py --sitl-wrapper qemu-aarch64 -cpu max x",
                  "/usr/bin/qemu-aarch64 -cpu max build/sitl/bin/arduplane.real"]
        self.assertEqual([line for line in lines + others if proof.WRAPPED_SITL.match(line)], [lines[0], others[1]])
        # othercpu: the replica builds the commit (the warm-up), then each test runs in a throwaway container
        template = "/data/autotest-workdir/build_templates/bld-ead7c3970cd00df4-plane/build/sitl/bin/arduplane"
        log, wrapped = ID + "\n", lines[0] + "\n"
        self.host.othercpu = {
            "test.Plane.GetCapabilities": (0, log, {"00000001.BIN": b"o"}, "", wrapped),
            "test.Plane.ThrottleFailsafe": (1, log, {"00000001.BIN": b"o"}, "", wrapped),
            "test.Plane.ExtWindNaNFuzz": (3, log, {}, "", wrapped),
            "test.Plane.ScriptStats": (0, log, {}, "build/sitl/bin/arduplane --home x\n", wrapped),   # SITL ran natively
            "test.Plane.DeterministicLuaOrder": (None, log, {}, "", wrapped),                          # no exit status
            "test.Plane.MAVFTP": (0, log, {}, None, wrapped),                                          # no watcher record
            "test.Plane.WatchdogHome": (-9, log, {}, "", wrapped),
            "test.QuadPlane.InitialMode": (0, log, {}, "", ""),                     # SITL never seen under the wrapper
        }
        argv = ["run", "--profile", "othercpu", "--commit", SHA, "--ref", "fcpm/x", "--out"]
        # no template after the warm-up, or a replica not running ap-build-local:latest: exit 2, no test;
        # the image is checked before the warm-up
        for name, latest, templates, warmups in (("no-template", (IMG, MANIFEST), set(), [WARM]),
                                                 ("other-image", ("sha256:" + "e" * 64, MANIFEST), {template}, [])):
            self.host.latest, self.host.templates = latest, templates
            del self.host.calls[:]
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(proof.main(argv + [self.out(name)]), 2, name)
            self.assertFalse([c for c in self.host.calls if "/det/run_one.sh" in c], name)
            self.assertEqual(self.host.replica_runs(), warmups, name)
        self.host.latest = (IMG, MANIFEST)
        out = self.out("oc")
        del self.host.calls[:]
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(proof.main(argv + [out]), 1)      # SMOKE_SUBSET by default; LOST rows exit 1
        rows = proof.read_verdicts(out)
        self.assertEqual([(t, r.state, r.batch, r.test_id) for t, r in rows.items()], [
            ("test.Plane.DeterministicLuaOrder", "LOST", "othercpu", "othercpu-0001"),
            ("test.Plane.ExtWindNaNFuzz", "ERROR", "othercpu", "othercpu-0002"),
            ("test.Plane.GetCapabilities", "SUCCESS", "othercpu", "othercpu-0003"),
            ("test.Plane.MAVFTP", "LOST", "othercpu", "othercpu-0004"),
            ("test.Plane.ScriptStats", "LOST", "othercpu", "othercpu-0005"),
            ("test.Plane.ThrottleFailsafe", "FAILURE", "othercpu", "othercpu-0006"),
            ("test.Plane.WatchdogHome", "ERROR", "othercpu", "othercpu-0007"),
            ("test.QuadPlane.InitialMode", "LOST", "othercpu", "othercpu-0008")])
        self.assertEqual(read(os.path.join(out, "tests", "Plane.GetCapabilities", "dataflash", "00000001.BIN")), "o")
        meta = json.loads(read(os.path.join(out, "run.json")))
        self.assertEqual((meta["image_id"], meta["manifest_sha256"], meta["container"]), (IMG, MANIFEST, "ap-build-local"))
        # the warm-up (on the replica) and the template check come before any test container
        runs = [n for n, c in enumerate(self.host.calls) if "/det/run_one.sh" in c]
        self.assertEqual(self.host.replica_runs(), [WARM])
        self.assertLess(self.host.run_indices()[0], self.host.index(["exec", "ap-build-local", "test", "-x", template]))
        self.assertLess(self.host.index(["exec", "ap-build-local", "test", "-x", template]), runs[0])
        getcap = next(c for c in self.host.calls if "/det/run_one.sh" in c and "test.Plane.GetCapabilities" in c)
        self.assertEqual(getcap, [
            proof.DOCKER, "run", "--rm", "--network", "none", "--cap-add", "SYS_ADMIN",
            "-v", "ap-build-local_autotest-workdir:/w:ro", "-v", "ap-build-local_shared-ardupilot:/data/shared-ardupilot:ro",
            "-v", os.path.join(DET_DIR, "othercpu") + ":/det:ro",
            "-v", os.path.join(os.path.abspath(out), "tests", "Plane.GetCapabilities") + ":/out",
            "--tmpfs", "/data/autotest-workdir/worktrees:rw,exec,size=4g,mode=1777",
            "--entrypoint", "bash", "ap-build-local:latest",
            "/det/run_one.sh", "bld-ead7c3970cd00df4-plane", "test.Plane.GetCapabilities", "qemu-aarch64 -cpu max",
            r"^([^ ]*/)?arduplane(\.real)?( |$)", r"^([^ ]*/)?qemu-aarch64( [^ ]+)* ([^ ]*/)?arduplane(\.real)?( |$)"])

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

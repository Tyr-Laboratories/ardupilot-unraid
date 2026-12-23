# AP_FLAKE8_CLEAN
'''
Unit tests for classify.py, on run directories in the run-dir layout (H39)
written with test_compare's make_run. test_known_patterns_match_their_evidence
also reads the evidence runs of the KNOWN entries in $DETFIX_RUNS (default
replica.DEFAULT_RUNS), and errors without them.

    python3 -m unittest discover -s docker/local/determinism/tests -t docker/local/determinism -p test_classify.py
'''

import contextlib
import io
import json
import os
import re
import tempfile
import unittest

import classify
import proof
import replica
from tests.test_compare import ID, make_run

X = "test.Plane.X"
F = 'FAILED: "X (d)": NotAchievedException(\'Did not get X after 10 sim-seconds\') (see /p)'
F12 = F.replace("10 sim-seconds", "12 sim-seconds")
OTHER = 'FAILED: "X (d)": NotAchievedException(\'Mode is FBWA, not MANUAL\') (see /p)'
FF = [("FAILURE", F), ("FAILURE", F)]
# TerrainRally's terrain progress lines, its terrain failure, and a later failure (arduplane.py, 9830743fcd :7003-7018)
TERRAIN_PENDING = "AT-0021.4: Waiting for terrain data\nAT-0021.5: Terrain pending=3\n"
TERRAIN_FAILED = ('AT-0081.5: FAILED: "TerrainRally (d)": '
                  "NotAchievedException('Did not get correct required terrain') (see /p)")
HIT = 'AT-0120.2: FAILED: "TerrainRally (d)": NotAchievedException(\'hit ground\') (see /p)'
BIN = {"00000001.BIN": b"x"}    # every det and rerun test has this one BIN, so a pair compares SAME (NOBIN ruling)
CTRL = "331c156c7c5a26aa52507e91ec34b019ac169999"
STOCK = "74c45fc973e12f10e8c74ca0111c9965d91e7efa"
UNIVERSE = {"test.Plane.StockOnly"}    # a valid stock universe that holds none of the REDs below
PASSING = [("SUCCESS", ""), ("SUCCESS", "")]
# Root-caused REDs whose free-running control passes, or likely would, by host timing (RT-182), each with the
# failure message of its evidence run (EVIDENCE)
ROOT_CAUSED = {
    "test.Plane.FenceEnableDisableAux": "AutoTestTimeoutException('Failed to DISARM within 60.000000s')",
    "test.Plane.CompassLearnInFlight": "NotAchievedException('parameter COMPASS_OFS_X want=5.000000 got=457.075867')",
    "test.Plane.ExtPosRecordedOriginGPSConfigured":
        "NotAchievedException('recorded origin never loaded with GPS configured but hardware absent (#28)')",
    "test.Plane.DeadreckoningNoAirSpeed":
        "NotAchievedException('GLOBAL_POSITION_INT diverged from simstate by 707.154274m (max=300.000000m')",
    "test.QuadPlane.QAssist": "NotAchievedException('Channel value condition not met')",
}
DRIFT = "NotAchievedException('Drift 36.5m in 2s dropout 3 cycles cycle 1')"     # ExtPosIntermittentData's
BOARD = "det-quiet-9222f279bf"
# The run in $DETFIX_RUNS each KNOWN entry's pattern was taken from: the board, except AUTOTUNE, whose failure changed
# with its repair, and DeadreckoningNoAirSpeed, which first failed after the height-check port
EVIDENCE = dict.fromkeys(["test.Plane." + name for name in (
    "MainFlight", "GuidedAttitudeNoGPS", "SetHomeAltChange", "AutoLandMode", "FenceRetRally", "DO_CHANGE_SPEED",
    "ADSBResumeActionResumeLoiter", "TestRCCamera", "FenceNoFenceReturnPoint", "FenceNoFenceReturnPointInclusion",
    "MAV_CMD_NAV_LOITER_TURNS_zero_turn", "TakeoffTakeoff3", "FenceEnableDisableAux", "ScriptedArmingChecksApplet",
    "PitotBlockage", "Hirth", "MegaSquirt", "Soaring", "CompassLearnInFlight", "ExtPosRecordedOriginGPSConfigured",
    "DO_CHANGE_ALTITUDE", "WindMessageSpeed", "FRSkyPassThroughSensorIDs", "ExtPosIntermittentData",
    "ExtPosTimeoutNoLyingSnap")] + ["test.QuadPlane.QAssist"], BOARD) | {
    "test.Plane.AUTOTUNE": "repair-4cb3df577a-1",
    "test.Plane.DeadreckoningNoAirSpeed": "height-8d516134dd-1",
}
FENCE_RET_RALLY = "AutoTestTimeoutException('Failed to attain Altitude want 615.14, reached 910.49')"
QASSIST_SERVO = "AT-0141.2: SERVO_OUTPUT_RAW.servo5_raw got=1000 gt want=1100\n" * 3
CIRCLING = "AT-{:06.1f}: wait-circling: got-r={} want-r=100 avg-r=92.58 off t=0.59/5 want-a=180.0 got-a=\n"
# The entries that must carry a root-cause log anchor (fix round 1, K1), each with the lines of its evidence log
# (EVIDENCE) that hold the root cause, ahead of its FAILED line
ANCHOR_LOGS = {
    "test.Plane.FenceEnableDisableAux": ("AT-0114.4: AP: Mission: 11 Land\nAT-0117.2: AP: Polygon fence breached\n"
                                         "AT-0117.2: AP: Manual recovery started\n"
                                         "AT-0117.2: AP: Restarted landing via DO_LAND_START: 7\n"),
    "test.Plane.CompassLearnInFlight": ("AT-0039.2: COMPASS_OFS_X is now 1100.000000\n"
                                        "AT-0039.2: Got parameter value (COMPASS_LEARN=3.000000)\n"
                                        "AT-0039.2: Delaying 0.100000 seconds\nAT-0039.2: AP: CompassLearn: Initialised\n"
                                        "AT-0039.2: AP: CompassLearn: Finished\n"),
    "test.Plane.ExtPosRecordedOriginGPSConfigured": ("AT-0003.2:   statustext got=(AHRS: DCM active) want=(using "
                                                     "recorded origin)\nAT-0003.2:   statustext got=(Throttle failsafe "
                                                     "off) want=(using recorded origin)\n"
                                                     "AT-0003.2: Delaying 1.000000 seconds\n"
                                                     "AT-0003.2: AP: EKF3 IMU0 origin set\n"
                                                     "AT-0003.2: AP: EKF3 IMU1 origin set\n"
                                                     "AT-0003.3: AP: Field Elevation Set: 585m\n"),
    "test.Plane.DeadreckoningNoAirSpeed": ("AT-0321.0: Exception caught: GLOBAL_POSITION_INT diverged from simstate by "
                                           "707.154274m (max=300.000000m\nAT-0321.0: AP: AHRS: DCM active\n"
                                           "AT-0321.0: Drained 27 messages from mav (instantly)\n"
                                           "AT-0321.0: AP: AHRS: EKF3 active\nAT-0322.0: set_parameters: ({})\n"),
    "test.Plane.FenceRetRally": "".join(CIRCLING.format(60 + 0.3 * n, 92.59) for n in range(40)),
    # the second angle-assist step passes (its Angle assist and Transition lines); the third, the pitch-up one that is
    # root-caused (it prints "Trying to pitch down hard"), waits 30 s for servo 5 above 1100 and gets no Angle assist
    "test.QuadPlane.QAssist": ("AT-0119.6: Waiting for qassist (angle) to kick in\nAT-0120.9: AP: Angle assist r=0 p=-37\n"
                               "AT-0120.9: AP: Transition started airspeed 28.1\n"
                               "AT-0141.0: Trying to pitch down hard\nAT-0141.1: RC values good\n"
                               "AT-0141.1: Waiting for qassist (angle) to kick in\n"
                               + QASSIST_SERVO),
}
FINAL = "det-quiet-f3b5cb7acd"     # the Step 7 board at the final head
# Each anchored entry's second evidence log: its RED on the final board, where the harness prints some lines in
# another order (fix round 2: t28h's parameter-read fence prints CompassLearnInFlight's STATUSTEXTs first)
FINAL_EVIDENCE = dict.fromkeys(ANCHOR_LOGS, FINAL)
# Every passing run of each anchored test in $DETFIX_RUNS, at either head (control, stock, or the det board before
# the RED appeared): its anchor must not be found in their logs
FINAL_LANES = ["control-quiet-f3b5cb7acd", "control-saturated-f3b5cb7acd", "stock-reds-quiet-f3b5cb7acd",
               "stock-reds-saturated-f3b5cb7acd"]
PASSING_RUNS = {
    "test.Plane.FenceEnableDisableAux": ["control-quiet-9222f279bf", "stock-quiet-74c45fc973",
                                         "stock-quiet-74c45fc973-8d06e41e"] + FINAL_LANES,
    "test.Plane.CompassLearnInFlight": ["control-quiet-9222f279bf", "stock-quiet-74c45fc973",
                                        "stock-quiet-74c45fc973-8d06e41e"] + FINAL_LANES,
    "test.Plane.ExtPosRecordedOriginGPSConfigured": ["control-quiet-9222f279bf", "control-saturated-f3b5cb7acd"],
    "test.Plane.DeadreckoningNoAirSpeed": [BOARD, "height-base-d7a5055dbd-1", "stock-quiet-74c45fc973"] + FINAL_LANES,
    "test.Plane.FenceRetRally": ["stock-quiet-74c45fc973", "stock-quiet-74c45fc973-8d06e41e",
                                 "stock-reds-quiet-f3b5cb7acd", "stock-reds-saturated-f3b5cb7acd"],
    # only the stock lanes pass it: all 5 recorded control runs fail it
    "test.QuadPlane.QAssist": ["stock-quiet-74c45fc973", "stock-quiet-74c45fc973-8d06e41e",
                               "stock-reds-quiet-f3b5cb7acd", "stock-reds-saturated-f3b5cb7acd",
                               "stock-reds-quiet-fed95c2971", "stock-reds-saturated-fed95c2971"],
}
# CompassLearnInFlight's lines after the offset write, in the final board's order (det-quiet-f3b5cb7acd :337-342)
COMPASS_FINAL_ORDER = ("AT-0039.2: COMPASS_OFS_X is now 1100.000000\nAT-0039.2: AP: CompassLearn: Initialised\n"
                       "AT-0039.2: AP: CompassLearn: Finished\nAT-0039.2: Got parameter value (COMPASS_LEARN=3.000000)\n"
                       "AT-0039.2: Delaying 0.100000 seconds\nAT-0039.4: Got parameter value (COMPASS_LEARN=0.000000)\n")


def row(cls):
    return classify.ClassRow("test.Plane.T", "FAILURE", "FAILURE", "FAILURE/FAILURE", "-", cls, "", "", "", "")


def failed(test, message):
    '''test's FAILED line for message, as autotest logs it.'''
    return f'FAILED: "{test.rsplit(".", 1)[1]} (d)": {message} (see /p)'


def root_caused(test, message):
    '''test's log with its root-cause lines (ANCHOR_LOGS, if it has any), then its FAILED line for message.'''
    return ANCHOR_LOGS.get(test, "") + failed(test, message)


def literal(pattern):
    '''The one string pattern matches when it holds only plain characters and backslash-escaped punctuation; None
    when it holds any other construct, so it could match more.'''
    if not re.fullmatch(r"(?:[^\\.^$*+?{}\[\]|()]|\\\W)*", pattern):
        return None
    return re.sub(r"\\(.)", r"\1", pattern)


class ClassifyTest(unittest.TestCase):

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = tmp.name

    def run_dir(self, root, name, rows, bins=BIN, commit=None, image_id=None):
        '''A run directory with one row per (test, state, log text); each log is ID + "\\n" + text, and a text of
        None is no test.log. commit and image_id, when given, go into its run.json.'''
        path = os.path.join(root, name)
        make_run(path, {test: (state, dict(bins), ID + "\n" + (text or "")) for test, state, text in rows})
        for test, _, text in rows:
            if text is None:
                os.remove(os.path.join(path, "tests", test[len("test."):], "test.log"))
        with open(os.path.join(path, "run.json"), encoding="utf-8") as f:
            meta = json.load(f)
        meta.update({k: v for k, v in (("commit", commit), ("image_id", image_id)) if v is not None})
        with open(os.path.join(path, "run.json"), "w", encoding="utf-8") as f:
            json.dump(meta, f)
        return path

    def classify_one(self, test=X, det=("FAILURE", F), rerun=None, ctrl=FF, stock=(), universe=False, bins=BIN):
        '''Classify test, RED in the det run. rerun defaults to det's row; a ctrl or stock entry of None is a
        run without the test.'''
        root = tempfile.mkdtemp(dir=self.tmp)
        det_dir = self.run_dir(root, "det", [(test, *det)], bins)
        rerun_dir = self.run_dir(root, "rerun", [(test, *(rerun or det))], bins)
        ctrl_dirs = [self.run_dir(root, f"ctrl{n}", [] if r is None else [(test, *r)], commit=CTRL)
                     for n, r in enumerate(ctrl)]
        stock_dirs = [self.run_dir(root, f"stock{n}", [] if r is None else [(test, *r)], commit=STOCK)
                      for n, r in enumerate(stock)]
        rows = classify.classify(det_dir, rerun_dir, ctrl_dirs, stock_dirs, UNIVERSE | ({test} if universe else set()))
        self.assertEqual([r.test for r in rows], [test])
        return rows[0]

    def test_cases(self):
        cases = [
            ("ctrl SUCCESS/FAILURE", {"ctrl": [("SUCCESS", ""), ("FAILURE", F)]}, "LAYER-DEFECT"),
            ("ctrl ERROR/ERROR (V23)", {"ctrl": [("ERROR", F), ("ERROR", F)]}, "UNEXPLAINED"),
            ("stock SUCCESS/FAILURE", {"stock": [("SUCCESS", ""), ("FAILURE", F)], "universe": True}, "FORK-BEHAVIOR"),
            ("stock FF, after 12 sim-seconds", {"stock": [("FAILURE", F12), ("FAILURE", F12)], "universe": True},
             "STOCK-ALSO-FAILS"),
            ("stock FF, another message", {"stock": [("FAILURE", OTHER), ("FAILURE", OTHER)], "universe": True},
             "UNEXPLAINED"),
            ("not in the universe", {}, "FORK-ONLY-FAILS"),
            ("det ERROR", {"det": ("ERROR", F)}, "INFRA"),
            ("intentional", {"test": "test.Plane.SpinRealDynamicsDemonstration"}, "INTENTIONAL"),
            ("rerun state differs", {"rerun": ("SUCCESS", F)}, "DET-UNSTABLE"),
            ("known", {"test": "test.Plane.ExtPosIntermittentData",
                       "det": ("FAILURE", failed("test.Plane.ExtPosIntermittentData", DRIFT))}, "TEST-DEFECT"),
            ("ASPB", {"det": ("FAILURE", F + "\nUndocumented message: ASPB"), "stock": [("SUCCESS", ""), ("SUCCESS", "")],
                      "universe": True}, "FORK-DEFECT"),
            # terrain progress lines are not the terrain failure (I1): the normal rules apply
            ("terrain progress", {"det": ("FAILURE", "Terrain pending=12\n" + F),
                                  "stock": [("FAILURE", "Terrain pending=3\n" + F12)] * 2, "universe": True},
             "STOCK-ALSO-FAILS"),
            ("one control run missing", {"ctrl": [("FAILURE", F), None]}, "UNEXPLAINED"),
            # NOBIN ruling (Task 31): no BIN in either run is no evidence that the RED repeats
            ("no BIN in either run", {"bins": {}}, "DET-UNSTABLE"),
            # V23 on the stock side: an ERROR is no result, so one stock result is too few
            ("stock SUCCESS/ERROR", {"stock": [("SUCCESS", ""), ("ERROR", F)], "universe": True}, "UNEXPLAINED"),
            # a LOST row has no verdict either
            ("det LOST", {"det": ("LOST", F)}, "INFRA"),
            # the first class that applies wins
            ("det ERROR, ctrl SUCCESS", {"det": ("ERROR", F), "ctrl": [("SUCCESS", "")] * 2}, "INFRA"),
            ("intentional, ctrl SUCCESS", {"test": "test.Plane.SpinRealDynamicsDemonstration", "ctrl": [("SUCCESS", "")] * 2},
             "INTENTIONAL"),
            # STOCK-ALSO-FAILS needs every stock result to fail the same way
            ("stock FF, one differs", {"stock": [("FAILURE", F12), ("FAILURE", OTHER)], "universe": True}, "UNEXPLAINED"),
            # minor 3: a missing failure message matches nothing, so a stock run without one explains nothing
            ("no failure message anywhere", {"det": ("FAILURE", "no message"), "ctrl": [("FAILURE", "x")] * 2,
                                             "stock": [("FAILURE", "y")] * 2, "universe": True}, "UNEXPLAINED"),
        ]
        for name, kwargs, cls in cases:
            with self.subTest(name):
                self.assertEqual(self.classify_one(**kwargs).cls, cls)

    def test_replica_defect_fails_d3(self):
        # C4 and the ENV ruling (RT-161/162): a RED whose log shows a defect of the replica's own environment (the
        # waf refusal WP8a fixed, the image's pinned pymavlink rejecting the mavlink XML, terrain that never
        # finishes loading) is INFRA, which fails D3, never ENV or STOCK-ALSO-FAILS: not even when every stock run
        # fails the same way, as stock runs on the same replica would
        for defect, red in (("waf refusal", 'The project was not configured: run "waf configure" first!\n' + F),
                            ("pymavlink XML", "Element 'superseded': This element is not expected\n" + F),
                            ("terrain, as logged", TERRAIN_PENDING + TERRAIN_FAILED),
                            ("terrain, its FAILED line alone", TERRAIN_FAILED)):
            for name, kwargs in (("stock fails the same way", {"stock": [("FAILURE", red)] * 2, "universe": True}),
                                 ("stock passes", {"stock": [("SUCCESS", "")] * 2, "universe": True}),
                                 ("a control run passes", {"ctrl": [("SUCCESS", ""), ("FAILURE", red)]}),
                                 ("not a stock test", {})):
                with self.subTest(defect=defect, case=name):
                    r = self.classify_one(det=("FAILURE", red), **kwargs)
                    self.assertEqual(r.cls, "INFRA")
                    self.assertEqual(classify.d2_d3([r]), (True, False))

    def test_no_credit(self):
        # Q1, the Replay operating rule: Replay's free-running control and stock runs panic at --speedup 100 on this
        # host, so no comparison is usable. A deterministic Replay RED is UNEXPLAINED, and D3 fails, whatever the
        # control and stock runs did: never STOCK-ALSO-FAILS, FORK-BEHAVIOR or any class that rests on them
        for name, kwargs in (("control and stock fail the same way", {"stock": FF, "universe": True}),
                             ("a control run passes", {"ctrl": [("SUCCESS", ""), ("FAILURE", F)]}),
                             ("stock passes", {"stock": [("SUCCESS", "")] * 2, "universe": True}),
                             ("not in the stock universe", {})):
            with self.subTest(name):
                r = self.classify_one(test="test.Plane.Replay", **kwargs)
                self.assertEqual(r.cls, "UNEXPLAINED")
                self.assertEqual(r.why, "no comparison credit: " + classify.NO_CREDIT["Plane.Replay"])
                self.assertEqual(classify.d2_d3([r]), (True, False))

    def test_no_credit_green(self):
        # a deterministic GREEN of a NO_CREDIT test is no RED: it gets no row, as before
        root = tempfile.mkdtemp(dir=self.tmp)
        rows = [("test.Plane.Replay", "SUCCESS", ""), (X, "FAILURE", F)]
        det, rerun = self.run_dir(root, "det", rows), self.run_dir(root, "rerun", rows)
        ctrl = [self.run_dir(root, f"ctrl{n}", [(X, "FAILURE", F)], commit=CTRL) for n in range(2)]
        self.assertEqual([r.test for r in classify.classify(det, rerun, ctrl, [], UNIVERSE)], [X])

    def test_terrain_progress_is_no_defect(self):
        # I1: TerrainRally prints "Terrain pending=<n>" for every terrain report, the last one 0, then "Got required
        # terrain". A RED that got past terrain loading is classified by the normal rules, so D2 sees a layer defect
        # in it
        red = TERRAIN_PENDING + "AT-0083.1: Terrain pending=0\nAT-0083.1: Got required terrain\n" + HIT
        for name, kwargs, cls in (("a control run passes", {"ctrl": [("SUCCESS", ""), ("FAILURE", red)]}, "LAYER-DEFECT"),
                                  ("stock fails the same way", {"stock": [("FAILURE", red)] * 2, "universe": True},
                                   "STOCK-ALSO-FAILS"),
                                  ("stock passes", {"stock": [("SUCCESS", "")] * 2, "universe": True}, "FORK-BEHAVIOR"),
                                  ("not a stock test", {}, "FORK-ONLY-FAILS")):
            with self.subTest(name):
                self.assertEqual(self.classify_one(test="test.Plane.TerrainRally", det=("FAILURE", red), **kwargs).cls, cls)

    def test_known_before_control(self):
        # RT-182: a free-running control or stock verdict counts only with a root cause. A root-caused RED that fails
        # with its KNOWN entry's signature gets the entry's class even when a control run passes by host timing, or
        # stock passes, so D2 does not fail on it. The signature is normalized, so other numbers still match
        for test, message in ROOT_CAUSED.items():
            red = root_caused(test, message)
            for name, kwargs in (("both control runs pass", {"ctrl": PASSING}),
                                 ("one control run passes", {"ctrl": [("SUCCESS", ""), ("FAILURE", red)]}),
                                 ("control and stock pass", {"ctrl": PASSING, "stock": PASSING, "universe": True})):
                with self.subTest(test=test, case=name):
                    r = self.classify_one(test=test, det=("FAILURE", red), **kwargs)
                    self.assertEqual((r.cls, r.why), classify.KNOWN[test][:2])
                    self.assertEqual(classify.d2_d3([r]), (True, True))
        drift = failed("test.Plane.ExtPosIntermittentData", DRIFT.replace("36.5m in 2s", "81.0m in 5s"))
        self.assertEqual(self.classify_one(test="test.Plane.ExtPosIntermittentData", det=("FAILURE", drift),
                                           ctrl=PASSING).cls, "TEST-DEFECT")

    def test_known_needs_its_signature(self):
        # An entry applies only while the RED fails with its root-caused signature. The same test failing another
        # way, with a sign its signature does not have, or with no failure message falls through to the rules below
        # KNOWN unchanged, so a new failure is never masked
        drift, compass = "test.Plane.ExtPosIntermittentData", "test.Plane.CompassLearnInFlight"
        other = failed(drift, "NotAchievedException('Mode is FBWA, not MANUAL')")
        negative = root_caused(compass, "NotAchievedException('parameter COMPASS_OFS_X want=5.000000 got=-12.5')")
        one_passes = [("SUCCESS", ""), ("FAILURE", other)]
        cases = [
            ("another message, a control run passes", drift, {"det": ("FAILURE", other), "ctrl": one_passes},
             "LAYER-DEFECT"),
            ("another message, control fails", drift, {"det": ("FAILURE", other)}, "FORK-ONLY-FAILS"),
            ("another message, stock passes", drift, {"det": ("FAILURE", other), "stock": PASSING, "universe": True},
             "FORK-BEHAVIOR"),
            ("no failure message, control fails", drift, {"det": ("FAILURE", "no message")}, "FORK-ONLY-FAILS"),
            ("a negative offset, a control run passes", compass, {"det": ("FAILURE", negative), "ctrl": PASSING},
             "LAYER-DEFECT"),
        ]
        for name, test, kwargs, cls in cases:
            with self.subTest(name):
                self.assertEqual(self.classify_one(test=test, **kwargs).cls, cls)

    def test_det_unstable_and_infra_win_over_known(self):
        # KNOWN never applies to a RED that differs from its rerun, an ERROR or LOST row, or a replica defect: those
        # classes come first, even with the root-caused signature and passing control runs
        test = "test.Plane.CompassLearnInFlight"
        red = root_caused(test, ROOT_CAUSED[test])
        self.assertEqual(self.classify_one(test=test, det=("FAILURE", red), ctrl=PASSING).cls, "FORK-DEFECT")
        cases = [
            ("rerun state differs", {"rerun": ("SUCCESS", red)}, "DET-UNSTABLE"),
            ("no BIN in either run", {"bins": {}}, "DET-UNSTABLE"),
            ("det ERROR", {"det": ("ERROR", red)}, "INFRA"),
            ("det LOST", {"det": ("LOST", red)}, "INFRA"),
            ("a replica defect", {"det": ("FAILURE", "Element 'superseded': This element is not expected\n" + red)},
             "INFRA"),
        ]
        for name, kwargs, cls in cases:
            with self.subTest(name):
                r = self.classify_one(test=test, **{"det": ("FAILURE", red), "ctrl": PASSING, **kwargs})
                self.assertEqual(r.cls, cls)
                self.assertEqual(classify.d2_d3([r]), (True, False))

    def test_unknown_red_with_passing_control_is_layer_defect(self):
        # D2 stays live for anything not root-caused: KNOWN is keyed by test, so a RED of a test with no entry is
        # LAYER-DEFECT when a control run passes, even with an entry's signature and anchor
        aux = "test.Plane.FenceEnableDisableAux"
        message = ROOT_CAUSED[aux]
        self.assertEqual(self.classify_one(test=aux, det=("FAILURE", root_caused(aux, message)), ctrl=PASSING).cls,
                         "FORK-BEHAVIOR")
        for test in (X, "test.Plane.FenceDisableUnderAction"):
            with self.subTest(test):
                r = self.classify_one(test=test, det=("FAILURE", ANCHOR_LOGS[aux] + failed(test, message)), ctrl=PASSING)
                self.assertEqual(r.cls, "LAYER-DEFECT")
                self.assertEqual(classify.d2_d3([r]), (False, True))

    def test_known_needs_its_anchor(self):
        # K1: an entry with a root-cause anchor applies only when the RED's log holds it as well as the signature.
        # Without it, or with only a near miss, the RED falls through: to LAYER-DEFECT when a control run passes
        for test, message in list(ROOT_CAUSED.items()) + [("test.Plane.FenceRetRally", FENCE_RET_RALLY)]:
            with self.subTest(test=test, case="no anchor"):
                r = self.classify_one(test=test, det=("FAILURE", failed(test, message)), ctrl=PASSING)
                self.assertEqual(r.cls, "LAYER-DEFECT")
                self.assertEqual(classify.d2_d3([r]), (False, True))
            with self.subTest(test=test, case="anchor"):
                self.assertEqual(self.classify_one(test=test, det=("FAILURE", root_caused(test, message)),
                                                   ctrl=PASSING).cls, classify.KNOWN[test][0])
        aux, rally, qassist = "test.Plane.FenceEnableDisableAux", "test.Plane.FenceRetRally", "test.QuadPlane.QAssist"
        near = [
            ("the fence breached before the landing, then disarmed", aux,
             "AT-0044.3: AP: Polygon fence breached\nAT-0114.4: AP: Mission: 11 Land\nAT-0118.0: AP: Auto disarmed\n"
             + failed(aux, ROOT_CAUSED[aux])),
            ("29 circle samples below the window", rally,
             "".join(CIRCLING.format(60 + 0.3 * n, 92.59) for n in range(29)) + failed(rally, FENCE_RET_RALLY)),
            ("30 samples broken by one inside the window", rally,
             "".join(CIRCLING.format(60 + 0.3 * n, 95.20 if n == 15 else 92.59) for n in range(30))
             + failed(rally, FENCE_RET_RALLY)),
            # the same wait_servo_channel_value text from another of QAssist's waits: the angle step passed
            # (its Angle assist line), or it is not an angle step at all
            ("a later wait after the angle step passed", qassist,
             ANCHOR_LOGS[qassist].split("AT-0141.0")[0] + "AT-0122.5: Checking qassist stops\n"
             + failed(qassist, ROOT_CAUSED[qassist])),
            # the roll and pitch-down angle-assist waits (quadplane.py:912 and :944) print the same wait line and
            # servo samples as the root-caused pitch-up one (:984), and stock passes them through a real Angle assist,
            # not host latency: a failure there is not the root cause
            ("the roll angle-assist wait", qassist,
             "AT-0107.4: Killing aileron servo output to force qassist to help\n"
             "AT-0107.5: Trying to roll over hard the other way\n"
             "AT-0107.8: Waiting for qassist (angle) to kick in\n" + QASSIST_SERVO
             + failed(qassist, ROOT_CAUSED[qassist])),
            ("the pitch-down angle-assist wait", qassist,
             "AT-0119.4: Killing elevator servo output to force qassist to help\n"
             "AT-0119.5: Trying to pitch up hard\n"
             "AT-0119.6: Waiting for qassist (angle) to kick in\n" + QASSIST_SERVO
             + failed(qassist, ROOT_CAUSED[qassist])),
            ("an angle wait after the pitch-up one passed", qassist,
             "AT-0141.0: Trying to pitch down hard\nAT-0141.1: RC values good\n"
             "AT-0141.5: Waiting for qassist (angle) to kick in\nAT-0143.0: AP: Angle assist r=0 p=-37\n"
             "AT-0150.0: Waiting for qassist (angle) to kick in\n" + QASSIST_SERVO
             + failed(qassist, ROOT_CAUSED[qassist])),
            ("the non-angle wait", qassist,
             "AT-0092.3: Waiting for qassist to kick in\n" + failed(qassist, ROOT_CAUSED[qassist])),
        ]
        for name, test, red in near:
            with self.subTest(test=test, case=name):
                self.assertEqual(self.classify_one(test=test, det=("FAILURE", red), ctrl=PASSING).cls, "LAYER-DEFECT")

    def test_compass_anchor_ignores_print_order(self):
        # Fix round 2: CompassLearnInFlight's anchor holds when, after the offset write, the first COMPASS_LEARN read
        # is 3 and the learn finishes within 20 lines, in either order: the harness's print order is not the root
        # cause. A first read of 0 (every passing run), or no Finished within 20 lines of the write, falls through
        compass = "test.Plane.CompassLearnInFlight"
        write = "AT-0039.2: COMPASS_OFS_X is now 1100.000000\n"
        finished = "AT-0039.2: AP: CompassLearn: Initialised\nAT-0039.2: AP: CompassLearn: Finished\n"
        learn = "AT-0039.2: Got parameter value (COMPASS_LEARN={}.000000)\n".format
        filler = "".join(f"AT-0039.3: AP: EKF2 IMU{n % 2} is using GPS\n" for n in range(20))
        cases = [
            ("the final board's order", COMPASS_FINAL_ORDER, "FORK-DEFECT"),
            ("the 9222f279bf board's order", ANCHOR_LOGS[compass], "FORK-DEFECT"),
            ("other lines between", write + "AT-0039.2: AP: EKF2 IMU0 is using GPS\n" + finished + learn(3), "FORK-DEFECT"),
            ("a passing run's order: first read 0", write + finished + learn(0), "LAYER-DEFECT"),
            ("first read 0, a later read 3", write + learn(0) + finished + learn(3), "LAYER-DEFECT"),
            ("Finished only before the write", finished + write + learn(3), "LAYER-DEFECT"),
            ("Finished more than 20 lines after the write", write + learn(3) + filler + finished, "LAYER-DEFECT"),
            ("the first read more than 20 lines after the write", write + finished + filler + learn(3), "LAYER-DEFECT"),
        ]
        for name, lines, cls in cases:
            with self.subTest(name):
                red = lines + failed(compass, ROOT_CAUSED[compass])
                self.assertEqual(self.classify_one(test=compass, det=("FAILURE", red), ctrl=PASSING).cls, cls)

    def test_extpos_anchor_needs_a_gps_absent_origin(self):
        # Fix round 2: ExtPosRecordedOriginGPSConfigured's anchor is an EKF3 origin set inside the 10 s grace at a
        # non-zero field elevation with no EKF2 origin set around it. A later boot with GPS sets both EKFs' origins at
        # 585 m (control-saturated-f3b5cb7acd :786-790, a passing run), in either order, and falls through
        extpos = "test.Plane.ExtPosRecordedOriginGPSConfigured"
        ekf2 = "AT-0005.2: AP: EKF2 IMU0 origin set\nAT-0005.2: AP: EKF2 IMU1 origin set\n"
        ekf3 = "AT-0005.2: AP: EKF3 IMU0 origin set\nAT-0005.2: AP: EKF3 IMU1 origin set\n"
        field = "AT-0005.2: AP: Field Elevation Set: 585m\n"
        lead = "AT-0005.1: (BARO1_GND_PRESS) != (STAT_BOOTCNT)\n" * 3
        cases = [
            ("the GPS-absent boot", ANCHOR_LOGS[extpos], "FORK-DEFECT"),
            ("other lines before the origin", lead + ekf3 + field, "FORK-DEFECT"),
            ("a GPS boot: EKF2 then EKF3", lead + ekf2 + ekf3 + field, "LAYER-DEFECT"),
            ("a GPS boot: EKF3 then EKF2", lead + ekf3 + ekf2 + field, "LAYER-DEFECT"),
            ("the recorded origin's 0 m", lead + ekf3 + field.replace("585m", "0m"), "LAYER-DEFECT"),
            ("after the 10 s grace", lead + (ekf3 + field).replace("AT-0005.2", "AT-0012.0"), "LAYER-DEFECT"),
        ]
        for name, lines, cls in cases:
            with self.subTest(name):
                red = lines + failed(extpos, ROOT_CAUSED[extpos])
                self.assertEqual(self.classify_one(test=extpos, det=("FAILURE", red), ctrl=PASSING).cls, cls)

    def test_known_table(self):
        # every entry has a pass-list class (never one D2 or D3 fails on), a why that gives its root cause and source
        # in at most 160 characters, citing reports in the archive (t28-evidence/, K2), and a pattern no looser than
        # its signature; the entries ANCHOR_LOGS names carry an anchor (K1), and only they do
        for test, (cls, why, pattern, *anchor) in classify.KNOWN.items():
            with self.subTest(test):
                self.assertTrue(proof.FULL_TEST.fullmatch(test))
                self.assertIn(cls, ("FORK-BEHAVIOR", "FORK-DEFECT", "TEST-DEFECT", "STOCK-ALSO-FAILS"))
                self.assertLessEqual(len(why), 160)
                self.assertRegex(why, r"\(.*(t28-evidence/t28-[\w-]+\.md|RT-\d+).*\)$")
                self.assertNotRegex(why, r"(?<!t28-evidence/)t28-[\w-]+\.md")
                self.assertIsNotNone(literal(pattern), "a pattern holds only its signature's text")
                self.assertEqual(len(anchor), 1 if test in ANCHOR_LOGS else 0)

    def test_known_patterns_match_their_evidence(self):
        # Each KNOWN entry's pattern is its RED's normalized signature in the run it was taken from (EVIDENCE, in
        # $DETFIX_RUNS), no looser: the RED is a FAILURE there, the pattern's one string is that signature, its
        # anchor (if any) is in that log, and the entry applies to it. Each anchored entry holds on the final board
        # too (FINAL_EVIDENCE). A missing run or log is an error, never a skip
        runs = os.environ.get("DETFIX_RUNS") or replica.DEFAULT_RUNS
        self.assertEqual(sorted(EVIDENCE), sorted(classify.KNOWN))
        for test, run in sorted(EVIDENCE.items()) + sorted(FINAL_EVIDENCE.items()):
            with self.subTest(test=test, run=run):
                path = os.path.join(runs, run)
                self.assertEqual(proof.read_verdicts(path)[test].state, "FAILURE")
                with open(os.path.join(path, "tests", proof.family_name(test), "test.log"), encoding="latin-1") as f:
                    log = f.read()
                sig = classify.signature(log)
                cls, why, pattern, *anchor = classify.KNOWN[test]
                self.assertEqual(literal(pattern), classify.normalize(sig))
                for rx in anchor:
                    self.assertRegex(log, re.compile(rx, re.M))
                self.assertEqual(classify._known(test, sig, log), (cls, why))

    def test_anchors_miss_passing_runs(self):
        # K1: an anchor names the root cause, so a passing run of the same test (PASSING_RUNS, in $DETFIX_RUNS) never
        # holds it. A missing run or log is an error, never a skip
        runs = os.environ.get("DETFIX_RUNS") or replica.DEFAULT_RUNS
        self.assertEqual(sorted(PASSING_RUNS), sorted(ANCHOR_LOGS))
        for test, passing in sorted(PASSING_RUNS.items()):
            anchor = classify.KNOWN[test][3]
            for run in passing:
                with self.subTest(test=test, run=run):
                    path = os.path.join(runs, run)
                    self.assertEqual(proof.read_verdicts(path)[test].state, "SUCCESS")
                    with open(os.path.join(path, "tests", proof.family_name(test), "test.log"), encoding="latin-1") as f:
                        self.assertNotRegex(f.read(), re.compile(anchor, re.M))

    def test_no_log(self):
        # C1: stock runs without a test.log reach the "no log" placeholder on that side, a det failure message
        # that reads "no log" reaches it on the other, and the placeholder matches nothing, not even itself
        no_log = 'FAILED: "X (d)": ' + classify.NO_LOG + ' (see /p)'
        r = self.classify_one(det=("FAILURE", no_log), stock=[("FAILURE", None)] * 2, universe=True)
        self.assertEqual((r.det_sig, r.stock_sig), (classify.NO_LOG, classify.NO_LOG + " | " + classify.NO_LOG))
        self.assertEqual((r.cls, r.why), ("UNEXPLAINED", "stock fails differently"))

    def test_layer_defect_note(self):
        # LAYER-DEFECT's why notes when the other control run fails with the same normalized signature
        noted = self.classify_one(ctrl=[("SUCCESS", ""), ("FAILURE", F12)])
        self.assertIn("same normalized signature", noted.why)
        for ctrl in ([("SUCCESS", ""), ("SUCCESS", "")], [("SUCCESS", ""), ("FAILURE", OTHER)]):
            self.assertNotIn("same normalized signature", self.classify_one(ctrl=ctrl).why, ctrl)
        # minor 3: two missing failure messages are not the same signature
        self.assertNotIn("same normalized signature",
                         self.classify_one(det=("FAILURE", "no message"), ctrl=[("SUCCESS", ""), ("FAILURE", "x")]).why)

    def test_row_fields(self):
        r = self.classify_one(stock=[("FAILURE", F12), ("FAILURE", F12)], universe=True)
        self.assertEqual((r.det, r.rerun, r.ctrl, r.stock, r.cls), ("FAILURE", "FAILURE", "FAILURE/FAILURE", "FAILURE/FAILURE",
                                                                    "STOCK-ALSO-FAILS"))
        sig = "NotAchievedException('Did not get X after 10 sim-seconds')"
        self.assertEqual((r.det_sig, r.ctrl_sig), (sig, sig + " | " + sig))
        self.assertEqual(r.stock_sig, sig.replace("10", "12") + " | " + sig.replace("10", "12"))

    def test_compare_fails_closed(self):
        # Task 31 ruling: a comparison that raises (here an unreadable rerun) or no rerun at all leaves every
        # RED DET-UNSTABLE (the det run given as its own rerun is refused: test_inputs_refused)
        root = tempfile.mkdtemp(dir=self.tmp)
        det = self.run_dir(root, "det", [(X, "FAILURE", F), ("test.Plane.Y", "FAILURE", F), ("test.Plane.Z", "SUCCESS", "")])
        ctrl = [self.run_dir(root, f"ctrl{n}", [(X, "FAILURE", F), ("test.Plane.Y", "FAILURE", F)], commit=CTRL)
                for n in (1, 2)]
        for rerun in (os.path.join(root, "absent"), None):
            rows = classify.classify(det, rerun, ctrl, [], UNIVERSE)
            self.assertEqual([(r.test, r.cls) for r in rows], [(X, "DET-UNSTABLE"), ("test.Plane.Y", "DET-UNSTABLE")], rerun)
        # a rerun on another image has no per-test rows at all
        other = os.path.join(root, "other")
        make_run(other, {X: ("FAILURE", dict(BIN), ID + "\n" + F)}, image_id="sha256:" + "e" * 64)
        self.assertEqual({r.cls for r in classify.classify(det, other, ctrl, [], UNIVERSE)}, {"DET-UNSTABLE"})
        # a RED that was not rerun is DET-UNSTABLE; one that was is classified
        only_x = self.run_dir(root, "only_x", [(X, "FAILURE", F)])
        self.assertEqual([(r.test, r.cls) for r in classify.classify(det, only_x, ctrl, [], UNIVERSE)],
                         [(X, "FORK-ONLY-FAILS"), ("test.Plane.Y", "DET-UNSTABLE")])

    def test_inputs_refused(self):
        # A2 Important 2 and minor 2: inputs that would make a class meaningless are refused (ValueError; the CLI
        # exits 2): an empty or malformed stock universe, a directory given twice, a control run not at $CTRL, a
        # stock run not at $STOCK, or a control or stock run on another image than the det run's
        root = tempfile.mkdtemp(dir=self.tmp)
        det = self.run_dir(root, "det", [(X, "FAILURE", F)])
        rerun = self.run_dir(root, "rerun", [(X, "FAILURE", F)])
        ctrl = [self.run_dir(root, f"ctrl{n}", [(X, "FAILURE", F)], commit=CTRL) for n in (1, 2)]
        stock = [self.run_dir(root, f"stock{n}", [(X, "FAILURE", F)], commit=STOCK) for n in (1, 2)]
        self.assertEqual(len(classify.classify(det, rerun, ctrl, stock, UNIVERSE)), 1)
        link = os.path.join(root, "link")
        os.symlink(ctrl[0], link)
        other = "sha256:" + "e" * 64
        cases = [
            ("empty universe", det, rerun, ctrl, stock, set()),
            ("universe name without test.", det, rerun, ctrl, stock, {"Plane.X"}),
            ("a control run given twice", det, rerun, [ctrl[0], ctrl[0]], stock, UNIVERSE),
            ("a control run again through a link", det, rerun, [ctrl[0], link], stock, UNIVERSE),
            ("det as its own rerun", det, det, ctrl, stock, UNIVERSE),
            ("a control run at stock", det, rerun, [self.run_dir(root, "c_stock", [], commit=STOCK), ctrl[1]], stock,
             UNIVERSE),
            ("a control run with no commit", det, rerun, [self.run_dir(root, "c_none", []), ctrl[1]], stock, UNIVERSE),
            ("a stock run at the control commit", det, rerun, ctrl, [self.run_dir(root, "s_ctrl", [], commit=CTRL)], UNIVERSE),
            ("a control run on another image", det, rerun,
             [self.run_dir(root, "c_image", [], commit=CTRL, image_id=other), ctrl[1]], stock, UNIVERSE),
            ("a stock run on another image", det, rerun, ctrl,
             [self.run_dir(root, "s_image", [], commit=STOCK, image_id=other)], UNIVERSE),
        ]
        for name, *args in cases:
            with self.subTest(name), self.assertRaises(ValueError):
                classify.classify(*args)
        empty, out = os.path.join(root, "empty.txt"), os.path.join(root, "out.tsv")
        with open(empty, "w", encoding="utf-8"):
            pass
        err = io.StringIO()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
            self.assertEqual(classify.main(["run", "--det", det, "--det-rerun", rerun, "--control", *ctrl, "--stock", *stock,
                                            "--stock-universe", empty, "--out", out]), 2)
        self.assertEqual(len(err.getvalue().splitlines()), 1)
        self.assertFalse(os.path.exists(out))

    def test_rerun_commit_must_match(self):
        # M2: compare's identity (image, manifest, SITL binary) cannot see a harness-only difference, so a rerun
        # taken at another commit than the det run could certify that a RED repeats exactly. It is refused, as a
        # control run at another commit is (the CLI exits 2, one line, no TSV), also when only one of the two runs
        # records its commit; a rerun at the det run's own commit is classified
        root = tempfile.mkdtemp(dir=self.tmp)
        head, other = "a" * 40, "b" * 40
        det = self.run_dir(root, "det", [(X, "FAILURE", F)], commit=head)
        ctrl = [self.run_dir(root, f"ctrl{n}", [(X, "FAILURE", F)], commit=CTRL) for n in (1, 2)]
        same = self.run_dir(root, "same", [(X, "FAILURE", F)], commit=head)
        self.assertEqual([r.cls for r in classify.classify(det, same, ctrl, [], UNIVERSE)], ["FORK-ONLY-FAILS"])
        moved = self.run_dir(root, "moved", [(X, "FAILURE", F)], commit=other)
        unrecorded = self.run_dir(root, "unrecorded", [(X, "FAILURE", F)])
        for name, a, b in (("rerun at another commit", det, moved), ("rerun with no commit recorded", det, unrecorded),
                           ("det with no commit recorded", unrecorded, same)):
            with self.subTest(name), self.assertRaisesRegex(ValueError, "rerun .* commit"):
                classify.classify(a, b, ctrl, [], UNIVERSE)
        out, err = os.path.join(root, "out.tsv"), io.StringIO()
        universe = os.path.join(root, "universe.txt")
        with open(universe, "w", encoding="utf-8") as f:
            f.write("test.Plane.StockOnly\n")
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
            self.assertEqual(classify.main(["run", "--det", det, "--det-rerun", moved, "--control", *ctrl, "--stock",
                                            self.run_dir(root, "stock", [], commit=STOCK), "--stock-universe", universe,
                                            "--out", out]), 2)
        self.assertEqual(len(err.getvalue().splitlines()), 1)
        self.assertIn(other, err.getvalue())
        self.assertFalse(os.path.exists(out))

    def test_d2_d3(self):
        self.assertEqual(classify.d2_d3([row("LAYER-DEFECT")]), (False, True))
        self.assertEqual(classify.d2_d3([row("UNEXPLAINED")]), (True, False))
        self.assertEqual(classify.d2_d3([row("DET-UNSTABLE")]), (True, False))
        self.assertEqual(classify.d2_d3([row("INFRA")]), (True, False))
        self.assertEqual(classify.d2_d3([row("FORK-BEHAVIOR"), row("STOCK-ALSO-FAILS")]), (True, True))

    def test_normalize(self):
        self.assertEqual(classify.normalize("after 10.5 sim-seconds, alt 597.35"), "after # sim-seconds, alt #")

    def test_cli(self):
        root = tempfile.mkdtemp(dir=self.tmp)
        y = "test.Plane.Y"
        reds = [(X, "FAILURE", F), (y, "FAILURE", F)]
        det = self.run_dir(root, "det", reds + [("test.Plane.Z", "SUCCESS", "")])
        rerun = self.run_dir(root, "rerun", reds)
        ctrl = [self.run_dir(root, f"ctrl{n}", reds, commit=CTRL) for n in (1, 2)]
        stock = [self.run_dir(root, f"stock{n}", [(y, "FAILURE", F12)], commit=STOCK) for n in (1, 2)]
        universe = os.path.join(root, "universe.txt")
        with open(universe, "w", encoding="utf-8") as f:
            f.write(y + "\n")
        out = os.path.join(root, "classified.tsv")
        argv = ["run", "--det", det, "--det-rerun", rerun, "--control", *ctrl, "--stock", *stock,
                "--stock-universe", universe, "--out", out]
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            self.assertEqual(classify.main(argv), 0)
        self.assertEqual(stdout.getvalue(), "FORK-ONLY-FAILS=1\nSTOCK-ALSO-FAILS=1\nD2=PASS D3=PASS\n")
        with open(out, encoding="utf-8") as f:
            lines = f.read().splitlines()
        self.assertEqual(lines[0], "test\tdet\trerun\tctrl\tstock\tclass\twhy\tdet_sig\tctrl_sig\tstock_sig")
        self.assertEqual([line.split("\t")[:6] for line in lines[1:]],
                         [[X, "FAILURE", "FAILURE", "FAILURE/FAILURE", "-", "FORK-ONLY-FAILS"],
                          [y, "FAILURE", "FAILURE", "FAILURE/FAILURE", "FAILURE/FAILURE", "STOCK-ALSO-FAILS"]])
        # without the rerun every RED is DET-UNSTABLE: D3 fails, exit 1
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            self.assertEqual(classify.main(argv[:3] + argv[5:]), 1)
        self.assertEqual(stdout.getvalue(), "DET-UNSTABLE=2\nD2=PASS D3=FAIL\n")
        # a det run with no rows, or an unreadable one, cannot be classified: exit 2
        empty = self.run_dir(root, "empty", [])
        for bad in (empty, os.path.join(root, "absent")):
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(classify.main(["run", "--det", bad] + argv[3:]), 2, bad)
        # signatures: one line per non-SUCCESS row
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            self.assertEqual(classify.main(["signatures", det]), 0)
        sig = "NotAchievedException('Did not get X after 10 sim-seconds')"
        self.assertEqual(stdout.getvalue(), f"{X}\tFAILURE\t{sig}\n{y}\tFAILURE\t{sig}\n")


if __name__ == "__main__":
    unittest.main()

# AP_FLAKE8_CLEAN
'''
Unit tests for classify.py, on run directories in the run-dir layout (H39)
written with test_compare's make_run.

    python3 -m unittest discover -s docker/local/determinism/tests -t docker/local/determinism -p test_classify.py
'''

import contextlib
import io
import os
import tempfile
import unittest

import classify
from tests.test_compare import ID, make_run

X = "test.Plane.X"
F = 'FAILED: "X (d)": NotAchievedException(\'Did not get X after 10 sim-seconds\') (see /p)'
F12 = F.replace("10 sim-seconds", "12 sim-seconds")
OTHER = 'FAILED: "X (d)": NotAchievedException(\'Mode is FBWA, not MANUAL\') (see /p)'
FF = [("FAILURE", F), ("FAILURE", F)]
BIN = {"00000001.BIN": b"x"}    # every det and rerun test has this one BIN, so a pair compares SAME (NOBIN ruling)


def row(cls):
    return classify.ClassRow("test.Plane.T", "FAILURE", "FAILURE", "FAILURE/FAILURE", "-", cls, "", "", "", "")


class ClassifyTest(unittest.TestCase):

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = tmp.name

    def run_dir(self, root, name, rows, bins=BIN):
        '''A run directory with one row per (test, state, log text); each log is ID + "\\n" + text.'''
        path = os.path.join(root, name)
        make_run(path, {test: (state, dict(bins), ID + "\n" + text) for test, state, text in rows})
        return path

    def classify_one(self, test=X, det=("FAILURE", F), rerun=None, ctrl=FF, stock=(), universe=False, bins=BIN):
        '''Classify test, RED in the det run. rerun defaults to det's row; a ctrl or stock entry of None is a
        run without the test.'''
        root = tempfile.mkdtemp(dir=self.tmp)
        det_dir = self.run_dir(root, "det", [(test, *det)], bins)
        rerun_dir = self.run_dir(root, "rerun", [(test, *(rerun or det))], bins)
        ctrl_dirs = [self.run_dir(root, f"ctrl{n}", [] if r is None else [(test, *r)]) for n, r in enumerate(ctrl)]
        stock_dirs = [self.run_dir(root, f"stock{n}", [] if r is None else [(test, *r)]) for n, r in enumerate(stock)]
        rows = classify.classify(det_dir, rerun_dir, ctrl_dirs, stock_dirs, {test} if universe else set())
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
            ("known", {"test": "test.Plane.ExtPosIntermittentData"}, "TEST-DEFECT"),
            ("ASPB", {"det": ("FAILURE", F + "\nUndocumented message: ASPB"), "stock": [("SUCCESS", ""), ("SUCCESS", "")],
                      "universe": True}, "FORK-DEFECT"),
            ("terrain", {"det": ("FAILURE", "Terrain pending=12\n" + F),
                         "stock": [("FAILURE", "Terrain pending=3\n" + F12)] * 2, "universe": True}, "ENV"),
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
        ]
        for name, kwargs, cls in cases:
            with self.subTest(name):
                self.assertEqual(self.classify_one(**kwargs).cls, cls)

    def test_layer_defect_note(self):
        # LAYER-DEFECT's why notes when the other control run fails with the same normalized signature
        noted = self.classify_one(ctrl=[("SUCCESS", ""), ("FAILURE", F12)])
        self.assertIn("same normalized signature", noted.why)
        for ctrl in ([("SUCCESS", ""), ("SUCCESS", "")], [("SUCCESS", ""), ("FAILURE", OTHER)]):
            self.assertNotIn("same normalized signature", self.classify_one(ctrl=ctrl).why, ctrl)

    def test_row_fields(self):
        r = self.classify_one(stock=[("FAILURE", F12), ("FAILURE", F12)], universe=True)
        self.assertEqual((r.det, r.rerun, r.ctrl, r.stock, r.cls), ("FAILURE", "FAILURE", "FAILURE/FAILURE", "FAILURE/FAILURE",
                                                                    "STOCK-ALSO-FAILS"))
        sig = "NotAchievedException('Did not get X after 10 sim-seconds')"
        self.assertEqual((r.det_sig, r.ctrl_sig), (sig, sig + " | " + sig))
        self.assertEqual(r.stock_sig, sig.replace("10", "12") + " | " + sig.replace("10", "12"))

    def test_compare_fails_closed(self):
        # Task 31 ruling: a comparison that raises (here the rerun is the det run itself, then an unreadable
        # rerun) or no rerun at all leaves every RED DET-UNSTABLE
        root = tempfile.mkdtemp(dir=self.tmp)
        det = self.run_dir(root, "det", [(X, "FAILURE", F), ("test.Plane.Y", "FAILURE", F), ("test.Plane.Z", "SUCCESS", "")])
        ctrl = [self.run_dir(root, f"ctrl{n}", [(X, "FAILURE", F), ("test.Plane.Y", "FAILURE", F)]) for n in (1, 2)]
        for rerun in (det, os.path.join(root, "absent"), None):
            rows = classify.classify(det, rerun, ctrl, [], set())
            self.assertEqual([(r.test, r.cls) for r in rows], [(X, "DET-UNSTABLE"), ("test.Plane.Y", "DET-UNSTABLE")], rerun)
        # a rerun on another image has no per-test rows at all
        other = os.path.join(root, "other")
        make_run(other, {X: ("FAILURE", dict(BIN), ID + "\n" + F)}, image_id="sha256:" + "e" * 64)
        self.assertEqual({r.cls for r in classify.classify(det, other, ctrl, [], set())}, {"DET-UNSTABLE"})
        # a RED that was not rerun is DET-UNSTABLE; one that was is classified
        only_x = self.run_dir(root, "only_x", [(X, "FAILURE", F)])
        self.assertEqual([(r.test, r.cls) for r in classify.classify(det, only_x, ctrl, [], set())],
                         [(X, "FORK-ONLY-FAILS"), ("test.Plane.Y", "DET-UNSTABLE")])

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
        ctrl = [self.run_dir(root, f"ctrl{n}", reds) for n in (1, 2)]
        stock = [self.run_dir(root, f"stock{n}", [(y, "FAILURE", F12)]) for n in (1, 2)]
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

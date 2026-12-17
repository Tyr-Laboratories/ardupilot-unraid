# AP_FLAKE8_CLEAN
'''
Unit tests for compare.py (and dfraw.parse_bytes through it), on synthetic
DataFlash logs and run directories in the run-dir layout (H39).

    python3 -m unittest discover -s docker/local/determinism/tests -t docker/local/determinism -p test_compare.py

Later tools' tests import ID and make_run from here.
'''

import contextlib
import io
import json
import os
import struct
import tempfile
import unittest

import compare

A = [(1000, 1, 1.0), (2000, 2, 1.0), (3000, 3, 1.0)]
ID = "AUTOTEST-IDENTITY: binary=" + "a" * 64 + " manifest=" + "b" * 64
IMG = "sha256:" + "d" * 64


def make_bin(rows):
    '''An 89-byte FMT record defining type 200, TST (TimeUS,A,B as QIf), then
    one 19-byte TST record per (TimeUS, A, B) row.'''
    data = b"\xa3\x95\x80" + struct.pack("<BB4s16s64s", 200, 19, b"TST", b"QIf", b"TimeUS,A,B")
    for t, a, b in rows:
        data += b"\xa3\x95\xc8" + struct.pack("<QIf", t, a, b)
    return data


def make_run(path, tests, image_id=IMG):
    '''Write a run directory in the run-dir layout (H39). tests maps each test
    (test.Plane.X) to (state, {bin_name: bytes}, test.log text).'''
    os.makedirs(path, exist_ok=True)
    with open(os.path.join(path, "run.json"), "w", encoding="utf-8") as f:
        json.dump({"image_id": image_id}, f)
    with open(os.path.join(path, "verdicts.tsv"), "w", encoding="utf-8") as f:
        f.write("test\tstate\tbatch\ttest_id\twall_s\n")
        for n, test in enumerate(sorted(tests), 1):
            f.write(f"{test}\t{tests[test][0]}\tb1\tt{n}\t1.0\n")
    for test, (_, bins, log) in tests.items():
        test_dir = os.path.join(path, "tests", test[len("test."):])
        os.makedirs(test_dir, exist_ok=True)
        with open(os.path.join(test_dir, "test.log"), "w", encoding="utf-8") as f:
            f.write(log)
        for name, data in bins.items():
            os.makedirs(os.path.join(test_dir, "dataflash"), exist_ok=True)
            with open(os.path.join(test_dir, "dataflash", name), "wb") as f:
                f.write(data)


def base():
    '''test.Plane.A and test.Plane.B, both SUCCESS with make_bin(A) and ID.'''
    return {test: ("SUCCESS", {"00000001.BIN": make_bin(A)}, ID + "\n") for test in ("test.Plane.A", "test.Plane.B")}


def changed(state="SUCCESS", bins=None, log=ID + "\n"):
    '''base() with test.Plane.A's state, BINs or log replaced.'''
    tests = base()
    tests["test.Plane.A"] = (state, {"00000001.BIN": make_bin(A)} if bins is None else bins, log)
    return tests


class CompareTest(unittest.TestCase):

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = tmp.name

    def compare_pair(self, b_tests, a_tests=None, image_id=IMG, subset=False):
        '''Write run A (default base()) and run B to fresh directories and compare them.'''
        root = tempfile.mkdtemp(dir=self.tmp)
        run_a, run_b = os.path.join(root, "a"), os.path.join(root, "b")
        make_run(run_a, base() if a_tests is None else a_tests)
        make_run(run_b, b_tests, image_id)
        return compare.compare_runs(run_a, run_b, subset)

    def test_equal(self):
        self.assertIsNone(compare.first_record_diff(make_bin(A), make_bin(A)))

    def test_value(self):
        self.assertEqual(compare.first_record_diff(make_bin(A), make_bin(A[:2] + [(3000, 3, 2.0)])),
                         {"kind": "RECORD", "index": 3, "offset": 127, "type": "TST",
                          "time_a": 3000, "time_b": 3000, "fields": ["B: 1.0 -> 2.0"]})

    def test_truncated(self):
        self.assertEqual(compare.first_record_diff(make_bin(A), make_bin(A[:2])),
                         {"kind": "END_B", "index": 3, "offset": 127})

    def test_trailing_bytes(self):
        self.assertEqual(compare.first_record_diff(make_bin(A) + b"\x00", make_bin(A)),
                         {"kind": "BYTES", "offset": 146})

    def test_fields_by_bytes(self):
        # fields are compared by their bytes, not their values: -0.0 and a NaN's bits show
        diff = compare.first_record_diff(make_bin([(1, 1, 0.0)]), make_bin([(1, 1, -0.0)]))
        self.assertEqual(diff["fields"], ["B: 0.0 -> -0.0"])
        nan = make_bin([(1, 1, 0.0)])[:-4]
        diff = compare.first_record_diff(nan + struct.pack("<I", 0x7fc00000), nan + struct.pack("<I", 0x7fc00001))
        self.assertEqual(diff["fields"], ["B: nan (0000c07f) -> nan (0100c07f)"])

    def test_identity(self):
        self.assertEqual(compare.read_identity("x\n" + ID + "\n"), ("a" * 64, "b" * 64))
        self.assertIsNone(compare.read_identity("none here"))
        self.assertEqual(compare.read_identity(ID.replace("b" * 64, "none") + "\n"), ("a" * 64, "none"))
        with self.assertRaises(ValueError):
            compare.read_identity(ID + "\n" + ID.replace("a" * 64, "c" * 64) + "\n")

    def test_runs(self):
        r = self.compare_pair(base())
        self.assertEqual((r.exit_code, r.rows), (0, [("test.Plane.A", "SAME", ""), ("test.Plane.B", "SAME", "")]))

        r = self.compare_pair(changed(bins={"00000001.BIN": make_bin(A[:2] + [(3000, 3, 2.0)])}))
        self.assertEqual((r.exit_code, r.rows), (1, [
            ("test.Plane.A", "BIN", "00000001.BIN record=3 offset=127 type=TST TimeUS=3000/3000 B: 1.0 -> 2.0"),
            ("test.Plane.B", "SAME", "")]))

        r = self.compare_pair(changed(state="FAILURE"))
        self.assertEqual((r.exit_code, r.rows[0]), (1, ("test.Plane.A", "VERDICT", "SUCCESS != FAILURE")))

        r = self.compare_pair(changed(bins={"00000001.BIN": make_bin(A), "00000002.BIN": make_bin(A)}))
        self.assertEqual((r.exit_code, r.rows[0]),
                         (1, ("test.Plane.A", "BINSET", "00000001.BIN != 00000001.BIN,00000002.BIN")))

        r = self.compare_pair(changed(log=ID.replace("a" * 64, "c" * 64) + "\n"))
        self.assertEqual((r.exit_code, r.rows[0]),
                         (2, ("test.Plane.A", "IDENTITY", "binary " + "a" * 64 + " != " + "c" * 64)))

        r = self.compare_pair(changed(log="no identity line\n"))
        self.assertEqual((r.exit_code, r.rows[0]), (2, ("test.Plane.A", "IDENTITY", "no AUTOTEST-IDENTITY line in B")))

        no_manifest = changed(log=ID.replace("b" * 64, "none") + "\n")
        r = self.compare_pair(no_manifest, a_tests=no_manifest)
        self.assertEqual((r.exit_code, r.rows[0]), (2, ("test.Plane.A", "IDENTITY", "manifest=none")))

        r = self.compare_pair(base(), image_id="sha256:" + "e" * 64)
        self.assertEqual((r.exit_code, r.rows), (2, [("*", "IDENTITY", "image_id " + IMG + " != sha256:" + "e" * 64)]))

        removed = base()
        del removed["test.Plane.B"]
        r = self.compare_pair(removed, subset=True)
        self.assertEqual((r.exit_code, r.rows), (0, [("test.Plane.A", "SAME", "")]))
        r = self.compare_pair(removed)
        self.assertEqual((r.exit_code, r.rows[1]), (1, ("test.Plane.B", "MISSING", "not in B")))

    def test_cli(self):
        runs = {name: os.path.join(self.tmp, name) for name in ("a", "b", "image", "removed")}
        removed = base()
        del removed["test.Plane.B"]
        make_run(runs["a"], base())
        make_run(runs["b"], base())
        make_run(runs["image"], base(), "sha256:" + "e" * 64)
        make_run(runs["removed"], removed)
        cases = [
            ([runs["a"], runs["b"]], 0,
             "test.Plane.A\tSAME\t\ntest.Plane.B\tSAME\t\nSUMMARY tests=2 same=2 different=0\n"),
            ([runs["a"], runs["image"]], 2,
             "*\tIDENTITY\timage_id " + IMG + " != sha256:" + "e" * 64 + "\nSUMMARY tests=1 same=0 different=1\n"),
            (["--subset", runs["a"], runs["removed"]], 0, "test.Plane.A\tSAME\t\nSUMMARY tests=1 same=1 different=0\n"),
            ([runs["a"], runs["removed"]], 1,
             "test.Plane.A\tSAME\t\ntest.Plane.B\tMISSING\tnot in B\nSUMMARY tests=2 same=1 different=1\n"),
        ]
        for argv, code, text in cases:
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                rc = compare.main(argv)
            self.assertEqual((rc, out.getvalue()), (code, text), argv)
        err = io.StringIO()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
            rc = compare.main([runs["a"], os.path.join(self.tmp, "absent")])
        self.assertEqual(rc, 2)
        self.assertIn("compare.py: ", err.getvalue())

    def test_empty(self):
        # a comparison of no tests never passes (RT-161/162): exit 2, one stderr line, no SUMMARY
        run_a, empty = os.path.join(self.tmp, "a"), os.path.join(self.tmp, "empty")
        make_run(run_a, base())
        make_run(empty, {})
        for argv in ([empty, empty], ["--subset", run_a, empty]):
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                rc = compare.main(argv)
            self.assertEqual((rc, out.getvalue()), (2, ""), argv)
            self.assertRegex(err.getvalue(), r"\Acompare\.py: nothing to compare: [^\n]*\n\Z")
        with self.assertRaises(ValueError):
            compare.compare_runs(empty, empty)


if __name__ == "__main__":
    unittest.main()

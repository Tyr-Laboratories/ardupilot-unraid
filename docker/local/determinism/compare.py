#!/usr/bin/env python3
# AP_FLAKE8_CLEAN
'''
Compare two determinism run directories: identity, verdicts and DataFlash
BINs byte for byte. Nothing is masked, skipped or tolerated (design section 5).

compare.py [--subset] RUN_A RUN_B
  Prints one "<test>\\t<kind>\\t<detail>" row per test, sorted by test, then
  "SUMMARY tests=<rows> same=<SAME rows> different=<other rows>". --subset
  compares only RUN_B's tests.

First the runs. A directory compared with itself (the same directory, under
any spelling: a link, another case on a case-insensitive filesystem) is
refused. Their run.json "image_id" and "manifest_sha256" must both be present
and equal (H40); otherwise the only row is "*\\tIDENTITY\\t<key> <A> != <B>",
one part per failing key, joined by "; " (absent, null or empty: none).
Then each test, the first kind that applies:
  MISSING   only one run has the test
  IDENTITY  a test.log lacks its AUTOTEST-IDENTITY line or holds two that
            differ, a line says manifest=none, or the runs' binary or
            manifest hashes differ
  NOBIN     neither run has a dataflash/*.BIN for it: every test logs
            (LOG_DISARMED=1), so its evidence is missing
  VERDICT   the states differ
  BINSET    the names of the dataflash/*.BIN files differ
  BIN       a BIN's bytes differ; the detail is its first differing record,
            or its first differing byte if dfraw cannot decode it
  SAME      none of these

Exit status: 0 if every row is SAME; 2 if any row is IDENTITY or NOBIN (the
runs cannot be compared), if RUN_A and RUN_B are the same directory or there
is no test to compare (one stderr line, no rows), if a run directory is
unreadable, or on a usage error; 1 otherwise (any VERDICT, BINSET, BIN or
MISSING).

Run directory layout (H39):
  DIR/run.json      a JSON object; "image_id" is the ID of the image the tests
                    ran in, "manifest_sha256" the sha256 of its image manifest
  DIR/verdicts.tsv  "test\\tstate\\tbatch\\ttest_id\\twall_s", then one row per
                    test (test.Plane.X), sorted by test
  DIR/tests/<Family>.<Test>/test.log
  DIR/tests/<Family>.<Test>/dataflash/*.BIN
Other files may sit beside these.
'''

import argparse
import json
import os
import re
import struct
import sys
from dataclasses import dataclass

import dfraw

IDENTITY_RE = re.compile(r"AUTOTEST-IDENTITY: binary=([0-9a-f]{64}) manifest=([0-9a-f]{64}|none)")
VERDICTS_HEADER = "test\tstate\tbatch\ttest_id\twall_s"
RUN_KEYS = ("image_id", "manifest_sha256")
# What dfraw raises on a FMT it cannot decode: an unknown format character
# (KeyError), a Length shorter than the format (struct.error), or a corrupt
# definition of FMT itself (TypeError, AttributeError).
UNDECODABLE = (KeyError, struct.error, TypeError, AttributeError)


@dataclass
class CompareResult:
    rows: list[tuple[str, str, str]]
    exit_code: int


def read_identity(text: str) -> tuple[str, str] | None:
    '''(binary, manifest) of the first AUTOTEST-IDENTITY line in text, or None
    if there is none. Raises ValueError if a later line differs.'''
    found = None
    for m in IDENTITY_RE.finditer(text):
        if found is None:
            found = m.groups()
        elif m.groups() != found:
            raise ValueError("AUTOTEST-IDENTITY lines differ: binary=%s manifest=%s, then binary=%s manifest=%s"
                             % (found + m.groups()))
    return found


def _columns(fm, payload):
    '''{column: (raw bytes, decoded value)} for one record, decoded with its
    own log's FMT.'''
    values = fm.decode(payload)
    out = {}
    off = 0
    for code, name in zip(fm.fmt, fm.cols):
        size = struct.calcsize("<" + dfraw.FORMAT_TO_STRUCT[code][0])
        out[name] = (payload[off:off + size], values[name])
        off += size
    return out


def _field_diffs(fm_a, payload_a, fm_b, payload_b):
    '''"Column: a -> b" for each column whose bytes differ, so -0.0 and NaN
    differences show too; a column only one record has is None on the other
    side. Values that print alike also show their bytes. If no column shows
    a payload difference, the payloads themselves are listed.'''
    cols_a, cols_b = _columns(fm_a, payload_a), _columns(fm_b, payload_b)
    out = []
    for name in list(cols_a) + [n for n in cols_b if n not in cols_a]:
        raw_a, value_a = cols_a.get(name, (None, None))
        raw_b, value_b = cols_b.get(name, (None, None))
        if raw_a == raw_b:
            continue
        text_a, text_b = repr(value_a), repr(value_b)
        if text_a == text_b:
            text_a, text_b = f"{text_a} ({raw_a.hex()})", f"{text_b} ({raw_b.hex()})"
        out.append(f"{name}: {text_a} -> {text_b}")
    if not out and payload_a != payload_b:
        out.append(f"payload: {payload_a.hex()} -> {payload_b.hex()}")
    return out


def first_record_diff(a: bytes, b: bytes) -> dict | None:
    '''The first difference between two DataFlash logs; None iff a == b.

    Walks both logs' records in file order to the first index whose type or
    payload differ (RECORD; its type is "<A>/<B>" when the types differ),
    else finds where one log ends first (END_A: A ends, END_B: B ends), else
    the first differing byte (BYTES: the records agree, the bytes outside
    them do not). Offsets are into A, except END_A's, which is into B.
    Logs dfraw cannot decode (a malformed FMT) give BYTES too, so their
    difference is still reported.'''
    if a == b:
        return None
    try:
        fmts_a, records_a, _ = dfraw.parse_bytes(a)
        fmts_b, records_b, _ = dfraw.parse_bytes(b)
        for (index, time_a, type_a, payload_a, offset), (_, time_b, type_b, payload_b, _) in zip(records_a, records_b):
            if type_a != type_b or payload_a != payload_b:
                return {"kind": "RECORD", "index": index, "offset": offset,
                        "type": type_a if type_a == type_b else f"{type_a}/{type_b}",
                        "time_a": time_a, "time_b": time_b,
                        "fields": _field_diffs(fmts_a[type_a], payload_a, fmts_b[type_b], payload_b)}
    except UNDECODABLE:
        return {"kind": "BYTES", "offset": _first_byte_diff(a, b)}
    n = min(len(records_a), len(records_b))
    if len(records_a) > n:
        return {"kind": "END_B", "index": n, "offset": records_a[n][4]}
    if len(records_b) > n:
        return {"kind": "END_A", "index": n, "offset": records_b[n][4]}
    return {"kind": "BYTES", "offset": _first_byte_diff(a, b)}


def _first_byte_diff(a, b):
    '''The offset of the first byte where a and b differ, or of the shorter one's end.'''
    common = min(len(a), len(b))
    return next((k for k in range(common) if a[k] != b[k]), common)


def _bin_detail(name, diff):
    '''The BIN row's detail for first_record_diff's result.'''
    if diff["kind"] == "RECORD":
        head = (f"{name} record={diff['index']} offset={diff['offset']} type={diff['type']} "
                f"TimeUS={diff['time_a']}/{diff['time_b']}")
        return " ".join([head, "; ".join(diff["fields"])]) if diff["fields"] else head
    if diff["kind"] == "BYTES":
        return f"{name} BYTES offset={diff['offset']}"
    return f"{name} {diff['kind']} record={diff['index']} offset={diff['offset']}"


def _run_identity(run):
    '''run.json's value for each of RUN_KEYS, None if it is absent, null or empty.'''
    path = os.path.join(run, "run.json")
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    if not isinstance(data, dict):
        raise ValueError(f"{path}: not a JSON object")
    return [data.get(key) or None for key in RUN_KEYS]


def _read_states(run):
    '''{test: state} from verdicts.tsv.'''
    path = os.path.join(run, "verdicts.tsv")
    with open(path, encoding="utf-8") as f:
        lines = f.read().splitlines()
    if not lines or lines[0] != VERDICTS_HEADER:
        raise ValueError(f"{path}: the first line is not {VERDICTS_HEADER!r}")
    states = {}
    for line in lines[1:]:
        cols = line.split("\t")
        if len(cols) != 5 or cols[0] in states:
            raise ValueError(f"{path}: bad or repeated row {line!r}")
        states[cols[0]] = cols[1]
    return states


def _family_name(test):
    '''test.Plane.X -> Plane.X'''
    return test[len("test."):] if test.startswith("test.") else test


def _identity_problem(dir_a, dir_b):
    '''Why the two test directories' AUTOTEST-IDENTITY lines do not allow a
    comparison, or "" if they do.'''
    ids = []
    for tag, test_dir in (("A", dir_a), ("B", dir_b)):
        path = os.path.join(test_dir, "test.log")
        if not os.path.isfile(path):
            return f"no test.log in {tag}"
        with open(path, encoding="latin-1") as f:
            try:
                found = read_identity(f.read())
            except ValueError as e:
                return f"{tag}: {e}"
        if found is None:
            return f"no AUTOTEST-IDENTITY line in {tag}"
        ids.append(found)
    (binary_a, manifest_a), (binary_b, manifest_b) = ids
    problems = []
    if binary_a != binary_b:
        problems.append(f"binary {binary_a} != {binary_b}")
    if manifest_a != manifest_b:
        problems.append(f"manifest {manifest_a} != {manifest_b}")
    elif manifest_a == "none":
        problems.append("manifest=none")
    return "; ".join(problems)


def _bins(test_dir):
    '''Sorted names of the *.BIN files in test_dir/dataflash; none if it is absent.'''
    dataflash = os.path.join(test_dir, "dataflash")
    if not os.path.isdir(dataflash):
        return []
    return sorted(n for n in os.listdir(dataflash) if n.endswith(".BIN") and os.path.isfile(os.path.join(dataflash, n)))


def _read(path):
    with open(path, "rb") as f:
        return f.read()


def _compare_test(run_a, run_b, test, states_a, states_b):
    '''(kind, detail) for one test.'''
    if test not in states_a:
        return "MISSING", "not in A"
    if test not in states_b:
        return "MISSING", "not in B"
    dir_a, dir_b = (os.path.join(run, "tests", _family_name(test)) for run in (run_a, run_b))
    problem = _identity_problem(dir_a, dir_b)
    if problem:
        return "IDENTITY", problem
    bins_a, bins_b = _bins(dir_a), _bins(dir_b)
    if not bins_a and not bins_b:
        return "NOBIN", "no BIN in either run"
    if states_a[test] != states_b[test]:
        return "VERDICT", f"{states_a[test]} != {states_b[test]}"
    if bins_a != bins_b:
        return "BINSET", f"{','.join(bins_a) or 'none'} != {','.join(bins_b) or 'none'}"
    for name in bins_a:
        diff = first_record_diff(_read(os.path.join(dir_a, "dataflash", name)),
                                 _read(os.path.join(dir_b, "dataflash", name)))
        if diff is not None:
            return "BIN", _bin_detail(name, diff)
    return "SAME", ""


def compare_runs(run_a: str, run_b: str, subset: bool = False) -> CompareResult:
    '''Compare two run directories; subset compares only run B's tests.
    Raises ValueError if they are the same directory or there is no test to
    compare: neither comparison may ever pass (RT-161/162).'''
    try:
        same = os.path.samefile(run_a, run_b)    # realpath does not fold case on APFS
    except OSError:     # a run that cannot be read: its identity read refuses it below
        same = os.path.realpath(run_a) == os.path.realpath(run_b)
    if same:
        raise ValueError(f"cannot compare a run directory with itself: {os.path.realpath(run_a)}")
    problems = [f"{key} {a or 'none'} != {b or 'none'}"
                for key, a, b in zip(RUN_KEYS, _run_identity(run_a), _run_identity(run_b))
                if a is None or b is None or a != b]
    if problems:
        return CompareResult([("*", "IDENTITY", "; ".join(problems))], 2)
    states_a, states_b = _read_states(run_a), _read_states(run_b)
    tests = sorted(states_b) if subset else sorted(set(states_a) | set(states_b))
    if not tests:
        raise ValueError(f"nothing to compare: no tests in {run_b}" if subset
                         else f"nothing to compare: no tests in {run_a} or {run_b}")
    rows = [(test, *_compare_test(run_a, run_b, test, states_a, states_b)) for test in tests]
    kinds = {kind for _, kind, _ in rows}
    exit_code = 2 if kinds & {"IDENTITY", "NOBIN"} else 0 if kinds <= {"SAME"} else 1
    return CompareResult(rows, exit_code)


def main(argv=None):
    p = argparse.ArgumentParser(description="Compare two determinism run directories.")
    p.add_argument("--subset", action="store_true", help="compare only RUN_B's tests")
    p.add_argument("run_a", metavar="RUN_A")
    p.add_argument("run_b", metavar="RUN_B")
    args = p.parse_args(argv)
    try:
        result = compare_runs(args.run_a, args.run_b, args.subset)
    except (OSError, ValueError) as e:
        print(f"compare.py: {e}", file=sys.stderr)
        return 2
    for row in result.rows:
        print("\t".join(row))
    same = sum(1 for _, kind, _ in result.rows if kind == "SAME")
    print(f"SUMMARY tests={len(result.rows)} same={same} different={len(result.rows) - same}")
    return result.exit_code


if __name__ == "__main__":
    sys.exit(main())

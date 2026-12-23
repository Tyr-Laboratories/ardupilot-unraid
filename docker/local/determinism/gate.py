#!/usr/bin/env python3
# AP_FLAKE8_CLEAN
'''
The permanent determinism gate (design 8.8): run a fixed sample under the
saturated and hostile profiles at one commit and require identical results.
Required before merging harness or SITL-HAL changes, and part of the 4.7.3
re-stack's acceptance.

gate.py --commit SHA --ref REF --out DIR [--sample FILE] [--desk DEST --lane TEXT]
    Waits for both replicas (J11); requires the hostile replica to run the
    local replica's image and manifest (H40) and its user-site plant to be
    able to fire (proof.py's own check), and every sample test to exist at
    SHA (proof.py tests); updates both replicas to REF; runs the sample
    under saturated into DIR/saturated (whose run first builds SHA with an
    unloaded warm-up, H12), then under hostile into DIR/hostile, delivering
    each run as it lands when --desk is given ({profile} in DEST and TEXT
    names the profile; J7, J8); compares the two runs (DIR/compare.txt) and
    prints "GATE: PASS (verdicts pinned: <n> SUCCESS, <m> FAILURE)" (exit 0)
    or "GATE: FAIL: <reason>; ..." (exit 1).
    Exit 2, with one line on stderr, when the gate cannot run: a replica down
    or on another image or manifest, a hostile user-site plant that cannot
    fire, a sample test missing at SHA, a failed update, a run that made no
    rows, DEST or TEXT not formatting, any other error, or a usage error.

A comparison that cannot be made (compare.py's exit 2: IDENTITY, NOBIN, no
tests, an unreadable run) fails with its own reason, from compare's rows or its
error.

FILE defaults to gate-sample.txt beside this script: one line per test, its
full name, a TAB and the verdict the gate pins for it, SUCCESS or FAILURE
(today every test but test.Plane.TakeoffTakeoff3 is pinned SUCCESS). The
gate fails on any difference compare.py reports (any compare error is
"cannot compare"), a run that exited 1 or recorded a load problem (its load
was not as its profile says), any ERROR or LOST row in either run, any sample
test whose verdict in either run is not its pinned one, any test a run lacks
or holds beyond the sample, and any plant that ran on the hostile replica,
pymavlink's or the user site's (a missing plant or load record counts too).

Verdicts are pinned because two profiles can agree on a failure: a harness or
SITL-HAL change that makes a sample test fail early in both would match
byte for byte, yet the paths the sample exists to cover would never run. This
replaces the plan's Task 35 rule that any mix of SUCCESS and FAILURE passes.
To change a pinned verdict on purpose, edit gate-sample.txt in the same change
that alters the verdict.
'''

import argparse
import collections
import json
import os
import sys

import compare
import proof
import replica

DET = os.path.dirname(os.path.abspath(__file__))
DEFAULT_SAMPLE = os.path.join(DET, "gate-sample.txt")
PROFILES = ("saturated", "hostile")
VERDICTS = ("SUCCESS", "FAILURE")


class CannotRun(Exception):
    '''The gate cannot run (exit 2).'''


def load_sample(path: str) -> tuple[list[str], dict[str, str]]:
    '''The sample's test names in file order, and the verdict (SUCCESS or
    FAILURE) each is pinned to. A line is "<full test name><TAB><verdict>".
    ValueError, naming every problem, for an empty sample, a name that is not
    a full Plane or QuadPlane test, a repeated name, or a line whose verdict
    is missing or not SUCCESS or FAILURE.'''
    names, pinned, problems = [], {}, []
    with open(path, encoding="utf-8") as f:
        for number, line in enumerate(f, 1):
            line = line.strip()
            if not line:
                continue
            name, _, verdict = line.partition("\t")
            name, verdict = name.strip(), verdict.strip()
            if not proof.FULL_TEST.fullmatch(name):
                problems.append(f"line {number}: {name!r} is not a full Plane or QuadPlane test name")
            elif name in pinned:
                problems.append(f"line {number}: {name} is repeated")
            elif not verdict:
                problems.append(f"line {number}: {name} has no verdict (SUCCESS or FAILURE after a tab)")
            elif verdict not in VERDICTS:
                problems.append(f"line {number}: {name} has verdict {verdict!r}, not SUCCESS or FAILURE")
            else:
                names.append(name)
                pinned[name] = verdict
    if not names and not problems:
        problems.append("no tests")
    if problems:
        raise ValueError(f"{path}: " + "; ".join(problems))
    return names, pinned


def gate_decision(compare_exit: int, sat: dict[str, proof.Row], hostile: dict[str, proof.Row],
                  violations: list[str], exits: dict[str, int],
                  load_problems: dict[str, list[str]], pinned: dict[str, str],
                  compare_reason: str = "") -> tuple[bool, list[str]]:
    '''(PASS, reasons): compare.py's exit, with compare_reason, why it exited 2
    (_compare's); a run that exited 1 and each load
    problem a run recorded (A2 Important 1: its load was not as its profile
    says), both required for each profile (G1); every row that is not a
    verdict of SUCCESS or FAILURE in either run; each test of pinned that a
    run lacks and each test of a run that pinned lacks (M5: a run holds
    exactly the sample); every sample test whose verdict in either run is not
    the one pinned for it in pinned; and every plant violation.'''
    reasons = []
    if compare_exit == 1:
        reasons.append("verdicts or BINs differ")
    elif compare_exit != 0:
        reasons.append(f"cannot compare: {compare_reason or 'no reason recorded'}")
    reasons += [f"the {profile} run exited 1" for profile in PROFILES if exits[profile] == 1]
    reasons += [f"load problem in {profile}: {problem}" for profile in PROFILES for problem in load_problems[profile]]
    for profile, rows in (("saturated", sat), ("hostile", hostile)):
        reasons += [f"{row.state} in {profile}: {test}" for test, row in sorted(rows.items())
                    if row.state not in VERDICTS]
    for profile, rows in (("saturated", sat), ("hostile", hostile)):
        reasons += [f"test missing from the {profile} run: {test}" for test in sorted(set(pinned) - set(rows))]
        reasons += [f"test not in the sample in the {profile} run: {test}" for test in sorted(set(rows) - set(pinned))]
    for test, want in sorted(pinned.items()):     # an ERROR or LOST row is reported above, not also as a broken pin
        reasons += [f"pinned verdict broken in {profile}: {test} expected {want}, got {rows[test].state}"
                    for profile, rows in (("saturated", sat), ("hostile", hostile))
                    if test in rows and rows[test].state in VERDICTS and rows[test].state != want]
    reasons += [f"hostile plant violation: {violation}" for violation in violations]
    return not reasons, reasons


def run_and_deliver(profile: str, commit: str, ref: str, out: str, tests: list[str], desk: str | None,
                    lane: str | None, run_profile=proof.run_profile, desktop=proof.desktop) -> int:
    '''run_profile(profile, commit, ref, out, tests)'s exit; a run that exits
    0 or 1 is delivered first when desk is given (J7, J8).'''
    rc = run_profile(profile, commit, ref, out, tests)
    if rc in (0, 1) and desk is not None:
        desktop(out, desk.format(profile=profile), lane.format(profile=profile))
    return rc


def _prepare(commit, ref, sample):
    '''Both replicas up on one image and manifest, the hostile replica's
    user-site plant able to fire, every sample test at commit, then both
    replicas updated to ref; CannotRun or proof.Refused otherwise.'''
    local, hostile = (proof.PROFILES[profile] for profile in PROFILES)
    for p, which in ((local, "local"), (hostile, "hostile")):
        try:
            replica.wait_ready(p.api)
        except RuntimeError as e:
            raise CannotRun(f"the {which} replica is down ({p.api}): {e}") from None
    identities = proof.container_identity(local.container), proof.container_identity(hostile.container)
    if identities[0] != identities[1]:
        raise CannotRun(f"{hostile.container} runs {identities[1]}, {local.container} {identities[0]}: "
                        f"they must match (H40)")
    proof._check_user_site_plant(hostile)      # a plant that cannot fire would pass the hostile run
    listed = set(proof.list_tests(commit))
    missing = [test for test in sample if test not in listed]
    if missing:
        raise CannotRun(f"not a test at {commit}: {', '.join(missing)}")
    for p in (local, hostile):
        rc, output = replica.git_update(p.api, ref)
        print(output, file=sys.stderr)
        if rc:
            raise CannotRun(f"updating {p.api} to {ref} failed")


def _cannot_compare(result):
    '''Why compare.py exits 2 for result: its first IDENTITY or NOBIN row, and
    how many more there are.'''
    bad = [(test, kind, detail) for test, kind, detail in result.rows if kind in ("IDENTITY", "NOBIN")]
    if not bad:
        return ""
    test, kind, detail = bad[0]
    reason = f"{kind} {detail}" if test == "*" else f"{kind} {test}: {detail}"
    return reason + (f" (and {len(bad) - 1} more rows like it; see compare.txt)" if len(bad) > 1 else "")


def _compare(run_a, run_b, report):
    '''(compare.py's exit for the two runs, why it is 2 if it is; 2 for any
    error, Task 31 ruling). The rows and summary go to report, the summary to
    stdout.'''
    reason = ""
    try:
        result = compare.compare_runs(run_a, run_b)
    except Exception as e:
        text, code, reason = f"cannot compare: {e}\n", 2, str(e)
    else:
        same = sum(1 for _, kind, _ in result.rows if kind == "SAME")
        text = "".join("\t".join(row) + "\n" for row in result.rows)
        text += f"SUMMARY tests={len(result.rows)} same={same} different={len(result.rows) - same}\n"
        code = result.exit_code
        if code == 2:
            reason = _cannot_compare(result)
    with open(report, "w", encoding="utf-8") as f:
        f.write(text)
    print(text.splitlines()[-1])
    return code, reason


def _violations(run):
    '''The hostile run's plant violations; a missing record is one.'''
    try:
        with open(os.path.join(run, "run.json"), encoding="utf-8") as f:
            violations = json.load(f).get("plant_violations")
    except (OSError, ValueError, AttributeError) as e:
        return [f"no plant record: {e}"]
    return violations if isinstance(violations, list) else ["no plant record in run.json"]


def _load_problems(run):
    '''The load problems a run recorded; a missing record is one.'''
    try:
        with open(os.path.join(run, "run.json"), encoding="utf-8") as f:
            problems = json.load(f).get("load_problems")
    except (OSError, ValueError, AttributeError) as e:
        return [f"no load record: {e}"]
    return problems if isinstance(problems, list) else ["no load record in run.json"]


def main(argv=None):
    p = argparse.ArgumentParser(prog="gate.py", description="The permanent determinism gate.")
    p.add_argument("--commit", required=True, help="full 40-hex SHA")
    p.add_argument("--ref", required=True, help="branch or full SHA the replicas fetch")
    p.add_argument("--out", required=True, help="DIR: DIR/saturated, DIR/hostile and DIR/compare.txt")
    p.add_argument("--sample", default=DEFAULT_SAMPLE, help="one '<full test name><TAB><SUCCESS|FAILURE>' per line")
    p.add_argument("--desk", help="deliver each run to DEST ({profile} names the profile)")
    p.add_argument("--lane", help="the lane text ({profile} names the profile)")
    try:
        args = p.parse_args(argv)
    except SystemExit as e:
        return e.code
    try:
        if (args.desk is None) != (args.lane is None):
            raise CannotRun("--desk and --lane go together")
        for profile in PROFILES if args.desk is not None else ():
            args.desk.format(profile=profile), args.lane.format(profile=profile)   # minor 1: before anything runs
        if not proof.FULL_SHA.fullmatch(args.commit):
            raise CannotRun(f"--commit needs a full 40-hex SHA: {args.commit}")
        sample, pinned = load_sample(args.sample)
        _prepare(args.commit, args.ref, sample)
        runs, exits = {}, {}
        for profile in PROFILES:
            runs[profile] = os.path.join(args.out, profile)
            exits[profile] = run_and_deliver(profile, args.commit, args.ref, runs[profile], sample, args.desk, args.lane,
                                             run_profile=proof.run_profile, desktop=proof.desktop)
            if exits[profile] not in (0, 1):
                raise CannotRun(f"the {profile} run exited {exits[profile]} and made no rows")
        compare_exit, compare_reason = _compare(runs["saturated"], runs["hostile"], os.path.join(args.out, "compare.txt"))
        ok, reasons = gate_decision(compare_exit, proof.read_verdicts(runs["saturated"]),
                                    proof.read_verdicts(runs["hostile"]), _violations(runs["hostile"]), exits=exits,
                                    load_problems={profile: _load_problems(run) for profile, run in runs.items()},
                                    pinned=pinned, compare_reason=compare_reason)
    except Exception as e:     # minor 1: the gate cannot run; one line, never a traceback
        reason = str(e) if isinstance(e, (CannotRun, proof.Refused)) else f"{type(e).__name__}: {e}"
        print("gate.py: " + " ".join(reason.split()), file=sys.stderr)
        return 2
    counts = collections.Counter(pinned.values())
    print(f"GATE: PASS (verdicts pinned: {counts['SUCCESS']} SUCCESS, {counts['FAILURE']} FAILURE)" if ok
          else "GATE: FAIL: " + "; ".join(reasons))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())

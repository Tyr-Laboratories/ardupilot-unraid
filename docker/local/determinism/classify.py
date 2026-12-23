#!/usr/bin/env python3
# AP_FLAKE8_CLEAN
'''
Classify every RED (non-SUCCESS) test of a deterministic run (design 8.8,
D2 and D3), from a rerun of the REDs, two free-running runs of the base on
the control branch (I5) and the stock runs, all on the same image.

classify.py run --det DIR [--det-rerun DIR] --control DIR DIR --stock DIR [DIR ...]
                --stock-universe FILE --out TSV
    Writes one row per RED of --det to TSV, then prints "<CLASS>=<n>" per
    class and "D2=PASS|FAIL D3=PASS|FAIL". FILE lists the tests that exist at
    stock, one per line. Exit 0 iff D2 and D3 both pass, 1 if either fails,
    2 if it cannot classify: --det has no rows, a run is unreadable, the
    stock universe is empty or holds a name that is not a full Plane or
    QuadPlane test, a directory is given twice, a control run is not at
    CTRL (the free-running base, I5) or a stock run not at STOCK, a control
    or stock run is on another image than --det's, --det-rerun is at another
    commit than --det (an unreadable one is not refused: its REDs are
    DET-UNSTABLE), or a usage error.
classify.py signatures DIR
    Prints "test\\tstate\\tsignature" for each non-SUCCESS row of DIR.

Classes, the first that applies:
  DET-UNSTABLE      the RED's compare.py --subset row against --det-rerun is
                    not SAME, or it has none: no rerun, not rerun, another
                    image, or compare failed (D3 fails closed)
  INFRA             ERROR (or LOST) in --det, or its log shows a known
                    defect of the replica's own environment (REPLICA_DEFECTS)
  INTENTIONAL       a standing intentional failure (RT-109)
  KNOWN's class     a root-caused verdict (KNOWN): FORK-BEHAVIOR, FORK-DEFECT,
                    TEST-DEFECT or STOCK-ALSO-FAILS, only when the RED's
                    normalized signature matches the entry's pattern and,
                    for an entry with an anchor, its log holds the anchor
  UNEXPLAINED       a test whose control and stock runs give no usable
                    comparison (NO_CREDIT)
  LAYER-DEFECT      a control run passes it: it passes free-running at the base
  UNEXPLAINED       fewer than 2 control results
  FORK-DEFECT       a known fork defect in its log (RULES)
  then, for a test in the stock universe:
  UNEXPLAINED       fewer than 2 stock results
  FORK-BEHAVIOR     a stock run passes it
  STOCK-ALSO-FAILS  every stock result fails with its normalized signature
  UNEXPLAINED       stock fails differently
  and otherwise:
  FORK-ONLY-FAILS   not a stock test, and it fails free-running at the base too
Only SUCCESS and FAILURE rows count as control or stock results (V23); an
ERROR, a LOST row or no row is none. A normalized signature has every number
replaced by #; a log with no failure message ("no log", "no FAILED line")
has no signature, so it matches nothing. D2 fails on any LAYER-DEFECT; D3 on
any DET-UNSTABLE, INFRA or UNEXPLAINED. There is no ENV class: a RED caused by
the replica's environment is a defect to fix, never a label (RT-161/162).
KNOWN comes before the control and stock rules because free-running control
and stock lanes are host-influenced by design, so their verdicts count only
with a root cause (RT-182): a root-caused RED keeps its recorded class even
when a control run passes by host timing. An entry applies only while the RED
fails with the signature its root cause was recorded with and, where the
signature alone is not specific to the root cause, while its log shows that
root cause (the entry's anchor); a RED that fails another way, without a
failure message, or without the anchor falls through to the rules after KNOWN,
so a new failure is never masked. A KNOWN class carries its root-caused
meaning, not the mechanical definition above: DeadreckoningNoAirSpeed is
STOCK-ALSO-FAILS because stock's own EKF3 defect causes it, though a
free-running stock run can pass it by timing.

Built on FC-PM's rebase-4.7.3-tools/classify.py (INTENTIONAL, KNOWN, RULES
without the old layer's stall rules, FAIL_RE, STEP_RE, signature).
'''

import argparse
import collections
import json
import os
import re
import sys
from dataclasses import dataclass

import compare
import proof

INTENTIONAL = {"test.Plane.SpinRealDynamicsDemonstration"}

# Root-caused verdicts, which count ahead of the control and stock runs
# (RT-182): test -> (class, why, signature pattern[, anchor]). The why gives
# the root cause and its source, a ruling or a report of FC-PM's T28
# investigation. Reports are cited as t28-evidence/<file>: FC-PM's archive,
# .claude/fc-pm-artifacts/determinism-fix/t28-evidence/ in the extpos checkout
# (/Users/jforbes/Documents/Development.nosync/ardupilot-starnav-extpos). An
# entry applies only when the RED's normalized signature fully matches its
# pattern, which is that signature in the run it was recorded from
# (tests/test_classify.py EVIDENCE), no looser. An entry whose control or
# stock run could pass by host timing also has an anchor, and needs it most
# when its signature is only a symptom shared by several waits of the same
# test: a regex searched (re.M; (?s) to span lines in order) in the RED's log
# for the root cause's own text, found in its evidence log and in no passing
# run of the test (tests/test_classify.py PASSING_RUNS). The other entries have
# none: their control runs failed in all 5 recorded runs, so KNOWN hides no
# LAYER-DEFECT there.
KNOWN = {
    "test.Plane.MainFlight": (
        "FORK-BEHAVIOR",
        "RT-15 stall 14.5 turns on stock stall prevention, capping the 60 deg bank below 20.5 m/s IAS "
        "(t28-evidence/t28-inv-B.md #1)",
        r"NotAchievedException\('roll-over: Failed to hold set attitude'\)"),
    "test.Plane.GuidedAttitudeNoGPS": (
        "FORK-BEHAVIOR",
        "RT-15 stall 14.5: the same stall-prevention bank cap in set_attitude_target's roll-over "
        "(t28-evidence/t28-inv-B.md #2)",
        r"NotAchievedException\('roll-over: Failed to hold set attitude'\)"),
    "test.Plane.SetHomeAltChange": (
        "FORK-BEHAVIOR",
        "RT-15 min 16/max 45: FBWB at half stick asks 30.5 m/s, and TECS trades height for it (t28-evidence/t28-inv-B.md #5)",
        r"AutoTestTimeoutException\('Failed to attain Altitude want #, reached #'\)"),
    "test.Plane.AutoLandMode": (
        "FORK-BEHAVIOR",
        "RT-15 cruise 18: AUTOLAND from 6.3 km takes 398.8 s to its approach, so it cannot disarm in 400 s "
        "(t28-evidence/t28-inv-B.md #8)",
        r"AutoTestTimeoutException\('Failed to DISARM within #s'\)"),
    "test.Plane.FenceRetRally": (
        "FORK-BEHAVIOR",
        "RT-15 cruise 18: the GUIDED loiter flies 92-95 m, not 100+-5, and a stock rally bug keeps it climbing "
        "(t28-evidence/t28-inv-B.md #4)",
        r"AutoTestTimeoutException\('Failed to attain Altitude want #, reached #'\)",
        # 30 circle samples in a row at 90-95 m, below the 95-105 window
        r"(?:AT-[\d.]+: wait-circling: got-r=9[0-4]\.\d+ want-r=100 [^\n]*\n"
        r"(?:(?!AT-[\d.]+: wait-circling: )[^\n]*\n)*){30}"),
    "test.Plane.DO_CHANGE_SPEED": (
        "FORK-BEHAVIOR",
        "RT-15 cruise 18: the test hard-codes stock cruise 22 (t28-evidence/t28-inv-C.md #1)",
        r"AutoTestTimeoutException\('Failed to attain airspeed between # and #, reached #'\)"),
    "test.Plane.ADSBResumeActionResumeLoiter": (
        "FORK-BEHAVIOR",
        "RT-15 cruise 18 shrinks the L1 loiter offset: it circles at 92.5 m against 95-105 (t28-evidence/t28-inv-C.md #2)",
        r"AutoTestTimeoutException\('Did not get onto circle'\)"),
    "test.Plane.TestRCCamera": (
        "FORK-BEHAVIOR",
        "RT-15 cruise 18: the steady circle is 92.2-92.5 m against 95-105 (t28-evidence/t28-inv-C.md #3)",
        r"AutoTestTimeoutException\('Did not get onto circle'\)"),
    "test.Plane.FenceNoFenceReturnPoint": (
        "FORK-BEHAVIOR",
        "RT-15 cruise 18: the fence-return circle is 87.8-87.9 m against 90-110 (t28-evidence/t28-inv-C.md #4)",
        r"AutoTestTimeoutException\('Failed to attain Distance want #, reached #'\)"),
    "test.Plane.FenceNoFenceReturnPointInclusion": (
        "FORK-BEHAVIOR",
        "RT-15 cruise 18: the fence-return circle is 87.83-87.86 m against 90-110 (t28-evidence/t28-inv-C.md #5)",
        r"AutoTestTimeoutException\('Failed to attain Distance want #, reached #'\)"),
    "test.Plane.MAV_CMD_NAV_LOITER_TURNS_zero_turn": (
        "FORK-BEHAVIOR",
        "RT-15 cruise 18 turns tighter after the last waypoint: closest 20.95 m against 10-20 (t28-evidence/t28-inv-C.md #6)",
        r"AutoTestTimeoutException\('Failed to attain Distance want #, reached #'\)"),
    "test.Plane.TakeoffTakeoff3": (
        "FORK-BEHAVIOR",
        "models/plane.parm fork rows (RT-15/106/107, GREEN-2) overshoot the takeoff to 107.5 m (t28-evidence/t28-inv-C.md #7)",
        r"AutoTestTimeoutException\('Failed to attain Altitude want #, reached #'\)"),
    "test.Plane.FenceEnableDisableAux": (
        "FORK-BEHAVIOR",
        "RT-15 max 45 at full stick: the 33 m/s landing turn crosses the fence; control passes by 0.1-0.64 m "
        "(t28-evidence/t28-inv-D.md #3)",
        r"AutoTestTimeoutException\('Failed to DISARM within #s'\)",
        # the fence breached on the landing leg
        r"(?s)AP: Mission: 11 Land\n.*?AP: Polygon fence breached"),
    "test.Plane.ScriptedArmingChecksApplet": (
        "FORK-BEHAVIOR",
        "RT-15 cruise 18: SCALING_SPEED 15 is within 20% of it, so no 'fail: Scaling spd' (t28-evidence/t28-inv-D.md #5)",
        r'NotAchievedException\("Did not see failure-to-arm messages \(seen_statustext=False '
        r'''expected_statustext='fail: Scaling spd' seen_command_ack=True\)"\)'''),
    "test.Plane.PitotBlockage": (
        "FORK-BEHAVIOR",
        "RT-32 airspeed health on TAS: the 70% pitot stays inside ARSPD_WIND_MAX, re-enabled at 99.9 s "
        "(t28-evidence/t28-inv-D.md #7)",
        r"NotAchievedException\('Fault Sensor Re-Enabled'\)"),
    "test.Plane.AUTOTUNE": (
        "FORK-BEHAVIOR",
        "fork pitot fix b99fdd751a without upstream's SCALING_SPEED 15.8 test change: FF +5.4%/+6.2% "
        "(t28-evidence/t28-repair-tests-report.md)",
        r"ValueError\('RLL_RATE_FF expected # \+/- #% \(# to #\) got # with #% error'\)"),
    "test.Plane.Hirth": (
        "FORK-DEFECT",
        "SITL EFI sim stores negative floats in uint16_t (SIM_EFI_Hirth.cpp:213,247-248): FE_INVALID on arm64, stock too "
        "(t28-evidence/t28-inv-A.md #1)",
        r"SITLPanic\('FPE: INVALID at park, sim time # us'\)"),
    "test.Plane.MegaSquirt": (
        "FORK-DEFECT",
        "SITL EFI sim stores a negative rpm in uint16_t (SIM_EFI_MegaSquirt.cpp:48): FE_INVALID on arm64, stock too "
        "(t28-evidence/t28-inv-A.md #2)",
        r"SITLPanic\('FPE: INVALID at park, sim time # us'\)"),
    "test.Plane.Soaring": (
        "FORK-DEFECT",
        "RT-15 stall 14.5 in models/plane.parm leaks into the plane-soaring glider (min 8, cruise 9) "
        "(t28-evidence/t28-inv-D.md #4)",
        r"WaitModeTimeout\('Did not change mode'\)"),
    "test.Plane.CompassLearnInFlight": (
        "FORK-DEFECT",
        "stock AP_Compass race: learning mixes samples from both offsets; lockstep's 20 ms gap exposes it; kept RED "
        "(t28-evidence/t28-inv-E.md #2)",
        r"NotAchievedException\('parameter COMPASS_OFS_X want=# got=#'\)",
        # within 20 lines of the offset write, in either print order: the learn finishes, and the first
        # COMPASS_LEARN read is still 3 (a passing run's first read is 0)
        r"COMPASS_OFS_X is now 1100\.000000\n(?=(?:[^\n]*\n){0,20}?[^\n]*AP: CompassLearn: Finished)"
        r"(?:(?![^\n]*Got parameter value \(COMPASS_LEARN=)[^\n]*\n){0,20}"
        r"[^\n]*Got parameter value \(COMPASS_LEARN=3\.000000\)"),
    "test.Plane.ExtPosRecordedOriginGPSConfigured": (
        "FORK-DEFECT",
        "AHRS takes ExtPos as origin at 3.24 s (AP_AHRS.cpp:1662-1681), so the recorded origin never loads "
        "(RT-187; t28-evidence/t28-inv-F.md #2)",
        r"NotAchievedException\('recorded origin never loaded with GPS configured but hardware absent \(##\)'\)",
        # an EKF3 origin set inside the 10 s grace, at a field elevation that is not the recorded origin's 0 m,
        # with no EKF2 origin set (a boot with GPS) in the 3 lines before it or before that elevation
        r"^(?:(?![^\n]*AP: EKF2 IMU\d origin set)[^\n]*\n){3}AT-000\d\.\d: AP: EKF3 IMU0 origin set\n"
        r"(?:(?![^\n]*AP: EKF2 IMU\d origin set)[^\n]*\n){0,5}?[^\n]*AP: Field Elevation Set: [1-9]\d*m"),
    "test.Plane.DO_CHANGE_ALTITUDE": (
        "TEST-DEFECT",
        "the test serves no terrain, so terrain height reads 0; fixed upstream in be40f5985f (t28-evidence/t28-inv-B.md #3)",
        r"AutoTestTimeoutException\('Failed to attain Altitude want #, reached #'\)"),
    "test.Plane.WindMessageSpeed": (
        "TEST-DEFECT",
        "expects the full SIM_WIND_SPD, but SITL's square-law profile scales wind by sqrt(h/60) at 40 m "
        "(t28-evidence/t28-inv-E.md #3)",
        r"NotAchievedException\('Did not get expected field values'\)"),
    "test.Plane.FRSkyPassThroughSensorIDs": (
        "TEST-DEFECT",
        "no terrain handler (upstream c3a03439be), and its 0x500B decoder uses XOR (10 ^ e) (t28-evidence/t28-inv-E.md #4)",
        r"AutoTestTimeoutException\('Failed to get frsky passthrough data'\)"),
    "test.Plane.ExtPosIntermittentData": (
        "TEST-DEFECT",
        "'drift' is distance flown at 16 m/s (35 m in 2 s); EKF-vs-truth error stayed 0.4-2.3 m "
        "(t28-evidence/t28-inv-F.md #1)",
        r"NotAchievedException\('Drift #m in #s dropout # cycles cycle #'\)"),
    "test.Plane.ExtPosTimeoutNoLyingSnap": (
        "TEST-DEFECT",
        "no reset toward the lie (largest step 1 m); latitude-only check vs a fixed point while circling "
        "(t28-evidence/t28-inv-F.md #3)",
        r"NotAchievedException\('EKF snapped toward offset ExtPos stream \(dist_from_lie=#m\) - "
        r"EXTPOS_RSTM bound not enforced'\)"),
    "test.QuadPlane.QAssist": (
        "TEST-DEFECT",
        "the angle-assist step passes at stock only via an incidental speed assist that host latency sets "
        "(t28-evidence/t28-inv-D.md #6)",
        r"NotAchievedException\('Channel value condition not met'\)",
        # the pitch-up angle-assist wait, the one root-caused: after the subtest's own "Trying to pitch down hard"
        # line, with no other qassist wait, Angle assist or Transition between it and the FAILED line. The roll and
        # pitch-down waits print the same wait line, and stock passes them through a real Angle assist
        r'Trying to pitch down hard\n(?:(?![^\n]*Waiting for qassist)[^\n]*\n)*?'
        r'[^\n]*Waiting for qassist \(angle\) to kick in\n'
        r'(?:(?![^\n]*(?:Transition started|Angle assist|Waiting for qassist))[^\n]*\n)*[^\n]*FAILED: "QAssist'),
    "test.Plane.DeadreckoningNoAirSpeed": (
        "STOCK-ALSO-FAILS",
        "stock EKF3 wind-as-truth P defect sets bad_airspeed, then a one-step DCM selection; fixed upstream c67963979e "
        "(Plane-4.7.3) (t28-evidence/t28-inv-G.md)",
        r"NotAchievedException\('GLOBAL_POSITION_INT diverged from simstate by #m \(max=#m'\)",
        # the one-step DCM selection at the diverged sample, before the harness's next set_parameters
        r"(?s)Exception caught: GLOBAL_POSITION_INT diverged(?:(?!set_parameters).)*?AP: AHRS: DCM active\n"
        r"(?:(?!set_parameters).)*?AP: AHRS: EKF3 active"),
}

# (class, label, regex searched in the RED's log)
RULES = [
    ("FORK-DEFECT", "undocumented fork log message ASPB",
     r"Undocumented message: ASPB"),
]

# (label, regex searched in the RED's log): failures of the replica's own
# environment, which is the only place verdicts come from (RT-166): its test
# copies, the pymavlink its image pins, its terrain data. A RED caused by the
# replica's environment is a defect to fix, never a label (RT-161/162), so
# such a RED is INFRA, which fails D3, whatever the control and stock runs
# show: stock runs on the same replica fail the same way. There is no ENV
# class.
REPLICA_DEFECTS = [
    ("the replica refused waf in the test's copy (fixed by WP8a)",
     r"The project was not configured"),
    ("server's installed pymavlink rejects the mavlink XML; mavgen never returns",
     r"Element 'superseded': This element is not expected"),
    # TerrainRally's failure itself: its "Terrain pending=<n>" progress lines
    # come with every terrain report, passing runs included
    ("terrain never finishes loading on the replica",
     r"Did not get correct required terrain"),
]

# <Family>.<Test>: why its control and stock runs give no usable comparison
# (Q1). A deterministic RED of such a test is UNEXPLAINED, so D3 fails,
# whatever the control and stock runs show: it never gets a class that rests
# on them. Its GREEN is no RED, so this never touches it.
NO_CREDIT = {
    "Plane.Replay": "the free-running control and stock panic at --speedup 100 ('Failed to log replay block') "
                    "on this host, so no comparison is usable",
}

CTRL = "331c156c7c5a26aa52507e91ec34b019ac169999"     # the control runs' commit (I5)
STOCK = "74c45fc973e12f10e8c74ca0111c9965d91e7efa"    # the stock runs' commit

FAIL_RE = re.compile(r'FAILED: "[^"]*": (.*?) \(see ')
STEP_RE = re.compile(r">>>> FAILED STEP: \S+ at .*?\d{4}(?: \((.*)\))?$")
NUMBER = re.compile(r"\d+(\.\d+)?")
NO_MESSAGE, NO_LOG = "no FAILED line (server ERROR / killed)", "no log"     # signature()'s placeholders
RESULTS = ("SUCCESS", "FAILURE")
TSV_HEADER = "test\tdet\trerun\tctrl\tstock\tclass\twhy\tdet_sig\tctrl_sig\tstock_sig"


@dataclass
class ClassRow:
    test: str
    det: str
    rerun: str
    ctrl: str
    stock: str
    cls: str
    why: str
    det_sig: str
    ctrl_sig: str
    stock_sig: str


def signature(text: str) -> str:
    '''The failure message of a test log: its FAILED line's exception, else a
    FAILED STEP's reason, at most 160 characters.'''
    m = FAIL_RE.search(text)
    if m:
        return m.group(1)[:160]
    for line in text.splitlines():
        s = STEP_RE.search(line)
        if s and s.group(1):
            return s.group(1)[:160]
    return NO_MESSAGE if text else NO_LOG


def normalize(sig: str) -> str:
    '''sig with each number replaced by #.'''
    return NUMBER.sub("#", sig)


def _same(a, b):
    '''Two failure signatures match: both are real messages, equal once normalized (minor 3).'''
    return a not in (NO_MESSAGE, NO_LOG) and b not in (NO_MESSAGE, NO_LOG) and normalize(a) == normalize(b)


def _log(run, test):
    try:
        with open(os.path.join(run, "tests", proof.family_name(test), "test.log"), encoding="latin-1") as f:
            return f.read()
    except FileNotFoundError:
        return ""


def _known(test, sig, log):
    '''(class, why) of test's KNOWN entry when sig, normalized, fully matches
    its pattern and log holds its anchor, if it has one; None otherwise, and
    for a log with no failure message.'''
    entry = KNOWN.get(test)
    if entry is None or sig in (NO_MESSAGE, NO_LOG):
        return None
    cls, why, pattern, *anchor = entry
    if not re.fullmatch(pattern, normalize(sig)):
        return None
    if anchor and not re.search(anchor[0], log, re.M):
        return None
    return cls, why


def _rule(text, cls):
    '''The label of the first rule of class cls whose regex matches text.'''
    return next((label for c, label, rx in RULES if c == cls and re.search(rx, text, re.M)), None)


def _repeats(det, det_rerun):
    '''({test: (compare row kind, detail)} of det against det_rerun, and why a
    RED without a row is DET-UNSTABLE).'''
    if det_rerun is None:
        return {}, "no rerun of the REDs"
    try:
        result = compare.compare_runs(det, det_rerun, subset=True)
    except Exception as e:   # no comparison is no evidence that the RED repeats
        return {}, f"cannot compare with the rerun: {e}"
    kinds = {test: (kind, detail) for test, kind, detail in result.rows if test != "*"}
    whole = [detail for test, _, detail in result.rows if test == "*"]
    return kinds, f"cannot compare with the rerun: {whole[0]}" if whole else "not in the rerun"


def _rerun_rows(det_rerun):
    try:
        return proof.read_verdicts(det_rerun) if det_rerun is not None else {}
    except (OSError, ValueError):
        return {}


def _results(runs, test):
    '''(state, signature) of test in each run: state "-" for no row,
    signature "" for SUCCESS and for no row.'''
    out = []
    for run, rows in runs:
        state = rows[test].state if test in rows else "-"
        out.append((state, "" if state in ("SUCCESS", "-") else signature(_log(run, test))))
    return out


def _class(test, state, log, sig, repeat, no_repeat, ctrl, stock, in_universe):
    '''(class, why) of one RED; the order is the module docstring's.'''
    if repeat is None:
        return "DET-UNSTABLE", no_repeat
    if repeat[0] != "SAME":
        return "DET-UNSTABLE", f"differs from its rerun: {repeat[0]} {repeat[1]}".rstrip()
    if state != "FAILURE":
        return "INFRA", f"{state} in the deterministic run"
    defect = next((label for label, rx in REPLICA_DEFECTS if re.search(rx, log, re.M)), None)
    if defect:
        return "INFRA", f"a replica defect: {defect}"
    if test in INTENTIONAL:
        return "INTENTIONAL", "standing intentional failure (RT-109)"
    known = _known(test, sig, log)
    if known:
        return known
    no_credit = NO_CREDIT.get(proof.family_name(test))
    if no_credit:
        return "UNEXPLAINED", f"no comparison credit: {no_credit}"
    states = "/".join(s for s, _ in ctrl)
    if any(s == "SUCCESS" for s, _ in ctrl):
        why = f"passes free-running at the base (control {states})"
        if any(s == "FAILURE" and _same(c, sig) for s, c in ctrl):
            why += "; the other control run fails with the same normalized signature"
        return "LAYER-DEFECT", why
    results = [s for s, _ in ctrl if s in RESULTS]
    if len(results) < 2:
        return "UNEXPLAINED", f"{len(results)} control results (control {states}; only SUCCESS and FAILURE count)"
    label = _rule(log, "FORK-DEFECT")
    if label:
        return "FORK-DEFECT", label
    if not in_universe:
        return "FORK-ONLY-FAILS", "not a stock test; it fails free-running at the base too"
    stock_states = "/".join(s for s, _ in stock)
    results = [(s, c) for s, c in stock if s in RESULTS]
    if len(results) < 2:
        return "UNEXPLAINED", f"{len(results)} stock results (stock {stock_states}; only SUCCESS and FAILURE count)"
    if any(s == "SUCCESS" for s, _ in results):
        return "FORK-BEHAVIOR", f"stock passes it (stock {stock_states})"
    if all(_same(c, sig) for _, c in results):
        return "STOCK-ALSO-FAILS", "stock fails with the same normalized signature"
    return "UNEXPLAINED", "stock fails differently"


def _same_dir(a, b):
    try:
        return os.path.samefile(a, b)
    except OSError:
        return os.path.realpath(a) == os.path.realpath(b)


def _run_meta(run):
    with open(os.path.join(run, "run.json"), encoding="utf-8") as f:
        meta = json.load(f)
    if not isinstance(meta, dict):
        raise ValueError(f"{run}/run.json is not a JSON object")
    return meta


def _check_inputs(det, det_rerun, control, stock, stock_universe):
    '''ValueError unless the inputs can be classified (A2 Important 2, minor 2):
    a stock universe of full Plane and QuadPlane test names, no directory given
    twice, every control run at CTRL and every stock run at STOCK, all on the
    det run's image, and a rerun at the det run's own commit (M2: compare's
    identity cannot see a harness-only difference).'''
    bad = sorted(name for name in stock_universe if not proof.FULL_TEST.fullmatch(name))
    if not stock_universe or bad:
        raise ValueError(f"the stock universe needs full Plane or QuadPlane test names: "
                         f"{', '.join(bad[:3]) if bad else 'it is empty'}")
    dirs = [det] + ([det_rerun] if det_rerun is not None else []) + list(control) + list(stock)
    for n, a in enumerate(dirs):
        for b in dirs[n + 1:]:
            if _same_dir(a, b):
                raise ValueError(f"the same directory is given twice: {a} and {b}")
    det_meta = _run_meta(det)
    image = det_meta.get("image_id")
    if not image:
        raise ValueError(f"{det}/run.json has no image_id")
    if det_rerun is not None:
        try:
            rerun_commit = _run_meta(det_rerun).get("commit")
        except (OSError, ValueError):     # an unreadable rerun is DET-UNSTABLE for every RED (_repeats), not a refusal
            rerun_commit = det_meta.get("commit")
        if rerun_commit != det_meta.get("commit"):
            raise ValueError(f"the rerun {det_rerun} is at {rerun_commit}, not {det}'s {det_meta.get('commit')}: "
                             f"a rerun must be at the det run's commit")
    for runs, commit, what in ((control, CTRL, "control"), (stock, STOCK, "stock")):
        for run in runs:
            meta = _run_meta(run)
            if meta.get("commit") != commit:
                raise ValueError(f"the {what} run {run} is at {meta.get('commit')}, not {commit}")
            if meta.get("image_id") != image:
                raise ValueError(f"the {what} run {run} is on image {meta.get('image_id')}, not {det}'s {image}")


def classify(det: str, det_rerun: str | None, control: list[str], stock: list[str],
             stock_universe: set[str]) -> list[ClassRow]:
    '''One ClassRow per non-SUCCESS test of det, sorted by test. ValueError if
    the inputs cannot be classified (_check_inputs) or det has no rows at all;
    OSError or ValueError if a run is unreadable.'''
    _check_inputs(det, det_rerun, control, stock, stock_universe)
    det_rows = proof.read_verdicts(det)
    if not det_rows:
        raise ValueError(f"nothing to classify: no rows in {det}")
    controls = [(run, proof.read_verdicts(run)) for run in control]
    stocks = [(run, proof.read_verdicts(run)) for run in stock]
    repeats, no_repeat = _repeats(det, det_rerun)
    reruns = _rerun_rows(det_rerun)
    rows = []
    for test in sorted(t for t, r in det_rows.items() if r.state != "SUCCESS"):
        state, log = det_rows[test].state, _log(det, test)
        sig = signature(log)
        ctrl = _results(controls, test)
        in_universe = test in stock_universe
        stk = _results(stocks, test) if in_universe else []
        cls, why = _class(test, state, log, sig, repeats.get(test), no_repeat, ctrl, stk, in_universe)
        rows.append(ClassRow(test, state, reruns[test].state if test in reruns else "-",
                             "/".join(s for s, _ in ctrl) or "-", "/".join(s for s, _ in stk) or "-",
                             cls, why, sig, " | ".join(c for _, c in ctrl if c), " | ".join(c for _, c in stk if c)))
    return rows


def d2_d3(rows: list[ClassRow]) -> tuple[bool, bool]:
    '''(D2 passes, D3 passes): D2 fails on any LAYER-DEFECT, D3 on any
    DET-UNSTABLE, INFRA or UNEXPLAINED.'''
    classes = {row.cls for row in rows}
    return "LAYER-DEFECT" not in classes, not classes & {"DET-UNSTABLE", "INFRA", "UNEXPLAINED"}


def _cell(text):
    return " ".join(str(text).split())


def cmd_run(args):
    with open(args.stock_universe, encoding="utf-8") as f:
        universe = {line.strip() for line in f if line.strip()}
    rows = classify(args.det, args.det_rerun, args.control, args.stock, universe)
    with open(args.out, "w", encoding="utf-8") as f:
        f.write(TSV_HEADER + "\n")
        for r in rows:
            cells = (r.test, r.det, r.rerun, r.ctrl, r.stock, r.cls, r.why, r.det_sig, r.ctrl_sig, r.stock_sig)
            f.write("\t".join(_cell(v) for v in cells) + "\n")
    for cls, n in sorted(collections.Counter(r.cls for r in rows).items()):
        print(f"{cls}={n}")
    d2, d3 = d2_d3(rows)
    print(f"D2={'PASS' if d2 else 'FAIL'} D3={'PASS' if d3 else 'FAIL'}")
    return 0 if d2 and d3 else 1


def cmd_signatures(args):
    for test, row in sorted(proof.read_verdicts(args.dir).items()):
        if row.state != "SUCCESS":
            print(f"{test}\t{row.state}\t{_cell(signature(_log(args.dir, test)))}")
    return 0


def main(argv=None):
    p = argparse.ArgumentParser(prog="classify.py", description="Classify the REDs of a deterministic run.")
    sub = p.add_subparsers(dest="command", required=True)
    s = sub.add_parser("run", help="classify every RED of --det")
    s.add_argument("--det", required=True, help="the deterministic run")
    s.add_argument("--det-rerun", help="a rerun of its REDs")
    s.add_argument("--control", required=True, nargs=2, metavar="DIR", help="two free-running runs of the base")
    s.add_argument("--stock", required=True, nargs="+", metavar="DIR", help="the stock runs")
    s.add_argument("--stock-universe", required=True, metavar="FILE", help="the tests that exist at stock")
    s.add_argument("--out", required=True, metavar="TSV")
    s.set_defaults(func=cmd_run)
    s = sub.add_parser("signatures", help="the failure signature of each non-SUCCESS row")
    s.add_argument("dir")
    s.set_defaults(func=cmd_signatures)
    try:
        args = p.parse_args(argv)
    except SystemExit as e:
        return e.code
    try:
        return args.func(args)
    except (OSError, ValueError) as e:
        print(f"classify.py: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())

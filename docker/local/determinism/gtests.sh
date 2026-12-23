#!/bin/bash
# gtests.sh: build and run every SITL gtest binary in devbox, under a --debug
# configure (H3: four upstream death tests pass only with HAL_DEBUG_BUILD, and
# test_baro_atmosphere differs on arm64 without it), then restore the normal
# configure, whatever happened.
#
# Binaries left by an earlier build are removed first, so only the tests this
# build made run (a stale one could run, and be counted, after its source is gone).
#
# Each binary runs in its own directory, as ./waf check runs them, so files a
# test writes (test_notchfilter's CSVs) stay in build/, out of the worktree.
# Prints "FAILED <name>" for each failing binary and, as the last line,
# "gtests: <n> ran, <f> failed". Exit 0 only if no binary failed and both
# configures succeeded. Rerun a failing binary on its own to see its output:
#   devbox.sh 'cd build/sitl/tests && ./<name>'
set -euo pipefail

exec "$(dirname "$0")/devbox.sh" '
rc=0
rm -f build/sitl/tests/test_*
if ./waf configure --board sitl --debug --no-submodule-update && ./waf tests; then
    n=0
    f=0
    for t in build/sitl/tests/test_*; do
        n=$((n + 1))
        if ! (cd "${t%/*}" && "./${t##*/}") >/dev/null 2>&1; then
            echo "FAILED ${t##*/}"
            f=$((f + 1))
        fi
    done
    summary="gtests: $n ran, $f failed"
    [ "$f" -eq 0 ] || rc=1
else
    summary="gtests: the debug configure or build failed"
    rc=1
fi
./waf configure --board sitl --no-submodule-update || rc=1
echo "$summary"
exit $rc
'

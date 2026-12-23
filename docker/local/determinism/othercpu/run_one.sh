#!/bin/bash
# run_one.sh TEMPLATE TEST WRAPPER NATIVE_RE WRAPPED_RE
#
# proof.py's othercpu profile (design 8.8, proof profile 5) runs each test with
# this, as root, in a throwaway ap-build-local:latest container with no
# network: the replica's build templates read-only at /w, its shared repo
# read-only at /data/shared-ardupilot, a tmpfs at
# /data/autotest-workdir/worktrees, and the test's directory of the run at
# /out. It runs TEST as the replica's service does (autotest.py --speedup 100),
# on an overlay of the build template TEMPLATE (bld-<key>-plane), also mounted
# at the template's own path, as the service mounts a test's copy, but with
# SITL under WRAPPER, e.g. "qemu-aarch64 -cpu max": a CPU without
# floating-point traps and with SVE. NATIVE_RE and WRAPPED_RE are proof.py's
# NATIVE_SITL and WRAPPED_SITL patterns (extended regular expressions). It
# leaves:
#   /out/test.log          autotest.py's output
#   /out/native-sitl.txt   each ps line of a SITL running natively, sampled
#                          every 0.5 s; it stays empty unless SITL lost the
#                          wrapper (a SITL reboot re-execs it, C14)
#   /out/wrapped-sitl.txt  each ps line of a SITL running under the wrapper:
#                          the watcher's positive evidence that it saw SITL
#   /out/dataflash/        the files of the checkout's logs/ (the BINs)
#   /out/rc                autotest.py's exit status, written last and only
#                          once every BIN is copied; a death by signal N is
#                          -N, as the service records it
set -u

template=$1 test=$2 wrapper=$3 native=$4 wrapped=$5
worktrees=/data/autotest-workdir/worktrees
checkout=$worktrees/othercpu

# A test that builds a waf target (Plane.Replay) builds in the checkout, as
# the replica's service lets it (WP8a): only from a template configured with
# --no-submodule-update, whose builds run no git on the source template's
# metadata (not mounted here). Any other template is refused before rc is
# written, so proof.py records the row LOST.
if ! grep -qx "SUBMODULE_UPDATE = False" "/w/build_templates/$template/build/c4che/sitl_cache.py"; then
    echo "run_one.sh: $template was not configured with --no-submodule-update" >&2
    exit 2
fi

# An overlay's root takes its upper dir's owner, and the harness (uid 999)
# writes detrun/, the logs link and the tlog at the checkout's root (J5).
gosu ardupilot mkdir -p "$worktrees/.upper_othercpu" "$worktrees/.work_othercpu" "$checkout" \
    "$worktrees/buildlogs_othercpu" || exit 1
mount -t overlay overlay \
    -o "lowerdir=/w/build_templates/$template,upperdir=$worktrees/.upper_othercpu,workdir=$worktrees/.work_othercpu" \
    "$checkout" || exit 1
# The template's waf lock file and build/c4che record its path on the
# replica: mount the checkout there too, so a waf build in it finds the
# project configured and writes into the checkout (WP8a).
mkdir -p "/data/autotest-workdir/build_templates/$template" &&
    mount --bind "$checkout" "/data/autotest-workdir/build_templates/$template" || exit 1

: > /out/native-sitl.txt
: > /out/wrapped-sitl.txt
# One ps sample feeds both records: each process's whole args line, as ps shows it.
(
    while :; do
        sample=$(ps -eo args=)
        printf '%s\n' "$sample" | grep -E "$native" >> /out/native-sitl.txt
        printf '%s\n' "$sample" | grep -E "$wrapped" >> /out/wrapped-sitl.txt
        sleep 0.5
    done
) &
watcher=$!

cd "$checkout" || exit 1
gosu ardupilot env -i PATH=/usr/bin:/bin HOME=/home/ardupilot BUILDLOGS="$worktrees/buildlogs_othercpu" \
    python3 Tools/autotest/autotest.py --speedup 100 --sitl-wrapper "$wrapper" "$test" > /out/test.log 2>&1
rc=$?
# bash reports a death by signal N (1 to 64) as 128+N; any other status is the exit code itself
if [ $rc -gt 128 ] && [ $rc -le 192 ]; then
    rc=$((128 - rc))
fi
kill $watcher
wait $watcher 2>/dev/null

if [ -d logs ]; then
    mkdir -p /out/dataflash || exit 1
    for f in logs/*; do
        if [ -f "$f" ]; then
            cp -p "$f" /out/dataflash/ || exit 1
        fi
    done
fi
echo $rc > /out/rc

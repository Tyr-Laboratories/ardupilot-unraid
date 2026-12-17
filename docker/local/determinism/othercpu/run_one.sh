#!/bin/bash
# run_one.sh TEMPLATE TEST WRAPPER
#
# proof.py's othercpu profile (design 8.8, proof profile 5) runs each test with
# this, as root, in a throwaway ap-build-local:latest container with no
# network: the replica's build templates read-only at /w, its shared repo
# read-only at /data/shared-ardupilot, a tmpfs at
# /data/autotest-workdir/worktrees, and the test's directory of the run at
# /out. It runs TEST as the replica's service does (autotest.py --speedup 100),
# on an overlay of the build template TEMPLATE (bld-<key>-plane), but with
# SITL under WRAPPER, e.g. "qemu-aarch64 -cpu max": a CPU without
# floating-point traps and with SVE. It leaves:
#   /out/test.log         autotest.py's output
#   /out/native-sitl.txt  each ps line of a SITL running natively, sampled
#                         every 0.5 s; it stays empty unless SITL lost the
#                         wrapper (a SITL reboot re-execs it, C14)
#   /out/dataflash/       the files of the checkout's logs/ (the BINs)
#   /out/rc               autotest.py's exit status, written last; a death by
#                         signal N is -N, as the service records it
set -u

template=$1 test=$2 wrapper=$3
worktrees=/data/autotest-workdir/worktrees
checkout=$worktrees/othercpu

# An overlay's root takes its upper dir's owner, and the harness (uid 999)
# writes detrun/, the logs link and the tlog at the checkout's root (J5).
gosu ardupilot mkdir -p "$worktrees/.upper_othercpu" "$worktrees/.work_othercpu" "$checkout" \
    "$worktrees/buildlogs_othercpu" || exit 1
mount -t overlay overlay \
    -o "lowerdir=/w/build_templates/$template,upperdir=$worktrees/.upper_othercpu,workdir=$worktrees/.work_othercpu" \
    "$checkout" || exit 1

: > /out/native-sitl.txt
# ps, not pgrep: the record is each process's whole args line, as ps shows it
# shellcheck disable=SC2009
(
    while :; do
        ps -eo args= | grep -E '^([^ ]*/)?arduplane(\.real)?( |$)' >> /out/native-sitl.txt
        sleep 0.5
    done
) &
watcher=$!

cd "$checkout" || exit 1
gosu ardupilot env -i PATH=/usr/bin:/bin HOME=/home/ardupilot BUILDLOGS="$worktrees/buildlogs_othercpu" \
    python3 Tools/autotest/autotest.py --speedup 100 --sitl-wrapper "$wrapper" "$test" > /out/test.log 2>&1
rc=$?
# bash reports a death by signal N as 128+N
[ $rc -gt 128 ] && rc=$((128 - rc))
kill $watcher
wait $watcher 2>/dev/null

if [ -d logs ]; then
    mkdir -p /out/dataflash
    for f in logs/*; do
        [ -f "$f" ] && cp -p "$f" /out/dataflash/
    done
fi
echo $rc > /out/rc

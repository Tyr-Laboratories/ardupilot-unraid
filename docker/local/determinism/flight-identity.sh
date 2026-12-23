#!/bin/bash
# flight-identity.sh <base-sha> <head-sha>
#
# The flight-build identity check (T26; contract B11, G11): the determinism
# work must not change what flies. Builds CubeOrangePlus arduplane from
# <base-sha> twice, in directories of different depth (control-a, control-b),
# and once from <head-sha> (head), then holds when:
#   - bin/arduplane.bin is byte-identical across all three builds;
#   - bin/arduplane.apj is byte-identical between the two base builds, and
#     head's JSON equals control-a's once git_identity is removed from both;
#   - each clone's HEAD is the SHA it was asked for;
#   - each build's git_identity equals its own git rev-parse --short=8 HEAD
#     (chibios.py writes it from git, with no environment override).
#
# Run it in a throwaway replica container, which needs the network for the
# ARM toolchain download, with $MAIN the main extpos checkout (not a worktree):
#   docker run --rm --entrypoint /bin/bash -v "$MAIN:/host/extpos:ro" \
#       -v "$DET:/det:ro" ap-build-local:latest /det/flight-identity.sh <base> <head>
# It starts as root to install the toolchain, then builds and compares as
# ardupilot, whose global gitconfig resolves the fork's submodule URLs under
# /host/extpos (root's git refuses these clones).
#
# Stdout gets only the results: "<label> <bin sha256> <apj sha256>" for
# control-a, control-b and head, then IDENTICAL (exit 0), or one "DIFF ..."
# line per difference and DIFFERENT (exit 1). Download, git and build output
# goes to stderr. Exit 2 is a usage error, 3 any other failure.

# -E: the ERR trap below must also fire inside functions and command
# substitutions, so that an unexpected failure there exits 3 as well.
set -eEuo pipefail

TOOLCHAIN_URL=https://firmware.ardupilot.org/Tools/STM32-tools/gcc-arm-none-eabi-10-2020-q4-major-aarch64-linux.tar.bz2
TOOLCHAIN_SHA256=343d8c812934fe5a904c73583a91edd812b1ac20636eb52de04135bb0f5cf36a
TOOLCHAIN_BIN=/opt/gcc-arm-none-eabi-10-2020-q4-major/bin
GCC_VERSION='10.2.1 20201103 (release)'
BOARD=CubeOrangePlus
REPO=/host/extpos
LABELS=(control-a control-b head)
DIRS=(/w/a/ardupilot /w/b/deeper/path/ardupilot /w/c/ardupilot)
GENERATED=(ap_version.h hwdef.h hw.dat ap_romfs_embedded.h ldscript.ld)

# Exported before the stages split, so no way into a build can skip it.
export CCACHE_DISABLE=1

# The .apj keys whose values differ between two files, those named after the
# two paths left out of both. Values compare as canonical JSON text, because
# Python's == counts 0 and false, or 1 and 1.0, as equal.
APJ_KEYS='
import json
import sys
a, b = (json.load(open(p)) for p in sys.argv[1:3])
for k in sys.argv[3:]:
    a.pop(k, None)
    b.pop(k, None)
for k in sorted(set(a) | set(b)):
    va, vb = (json.dumps(d[k], sort_keys=True) if k in d else None for d in (a, b))
    if va != vb:
        print(k)
'

note() {
    echo "flight-identity.sh: $*" >&2
}

usage() {
    note "$*"
    echo "usage: flight-identity.sh <base-sha> <head-sha>" >&2
    exit 2
}

fail() {
    note "$*"
    exit 3
}

result() {
    echo "$*" >&3
}

# Results go to fd 3, the original stdout; everything else goes to stderr.
exec 3>&1 1>&2
trap 'fail "status $? at line $LINENO: $BASH_COMMAND"' ERR

[ $# -eq 2 ] || usage "expected 2 arguments, got $#"
for sha in "$1" "$2"; do
    [[ $sha =~ ^[0-9a-f]{40}$ ]] || usage "not a full 40-hex SHA: $sha"
done
BASE=$1
HEAD=$2

if [ "$(id -u)" -eq 0 ]; then
    [ -e "$REPO/.git" ] || usage "mount the main extpos checkout read-only at $REPO"
    [ -d "$REPO/.git" ] || usage "$REPO/.git is not a directory: mount the main checkout, not a worktree (its .git holds the module stores)"
    [ -f /det/submodules.sh ] || usage "mount docker/local/determinism read-only at /det"
    tarball=/tmp/${TOOLCHAIN_URL##*/}
    note "downloading $TOOLCHAIN_URL"
    curl -fsSL -o "$tarball" "$TOOLCHAIN_URL"
    sum=$(sha256sum "$tarball")
    sum=${sum%% *}
    [ "$sum" = "$TOOLCHAIN_SHA256" ] || fail "toolchain sha256 is $sum, expected $TOOLCHAIN_SHA256"
    tar -xjf "$tarball" -C /opt
    rm "$tarball"
    mkdir /w
    chown ardupilot:ardupilot /w
    export PATH=$TOOLCHAIN_BIN:$PATH FLIGHT_IDENTITY_FROM_ROOT=1
    exec gosu ardupilot /bin/bash "${BASH_SOURCE[0]}" "$BASE" "$HEAD" 1>&3 3>&-
fi
# The ardupilot stage runs only when the root stage started it.
if [ "${FLIGHT_IDENTITY_FROM_ROOT:-}" != 1 ] || [ "$(id -un)" != ardupilot ]; then
    note "must be started as root, in a throwaway ap-build-local container"
    exit 2
fi
unset FLIGHT_IDENTITY_FROM_ROOT

gcc_version=$(arm-none-eabi-gcc --version) || fail "no arm-none-eabi-gcc on PATH"
gcc_version=${gcc_version%%$'\n'*}
[[ $gcc_version == *" $GCC_VERSION" ]] || fail "arm-none-eabi-gcc is '$gcc_version', expected '... $GCC_VERSION'"
note "$gcc_version"

build() {  # <label> <sha> <dir>
    note "$1: building $2 in $3"
    mkdir -p "${3%/*}"
    git clone -q --shared --no-checkout "$REPO" "$3"
    git -C "$3" checkout -q --detach "$2"
    /det/submodules.sh "$3" "$REPO/.git"
    cd "$3"
    ./waf configure --board "$BOARD" --no-submodule-update
    GIT_VERSION=00000000 GIT_VERSION_EXTENDED=0000000000000000 GIT_VERSION_INT=0 \
        AP_BUILD_ROOT=/build ./waf plane
    cd /
}

sha256() {  # <file>: fails by itself, without relying on set -E, rather than print a bad hash
    local sum
    sum=$(sha256sum "$1") || return 1
    sum=${sum%% *}
    [[ $sum =~ ^[0-9a-f]{64}$ ]] || return 1
    echo "$sum"
}

ok=1
differ() {
    result "DIFF $*"
    ok=0
}

sections() {  # <elf>: its section names
    arm-none-eabi-objdump -h "$1" | awk '$1 ~ /^[0-9]+$/ { print $2 }'
}

triage() {  # <i> <j>: the generated files and ELF sections that differ
    local a=${OUT[$1]} b=${OUT[$2]} pair="${LABELS[$1]} ${LABELS[$2]}" f s sa sb tmp
    for f in "${GENERATED[@]}"; do
        if [ ! -f "$a/$f" ] || [ ! -f "$b/$f" ]; then
            differ "$pair $f missing"
        elif ! cmp -s "$a/$f" "$b/$f"; then
            differ "$pair $f"
        fi
    done
    sa=$(sections "$a/bin/arduplane")
    sb=$(sections "$b/bin/arduplane")
    tmp=$(mktemp -d)
    for s in $sa; do
        if ! grep -qxF -- "$s" <<<"$sb"; then
            differ "$pair section $s only in ${LABELS[$1]}"
            continue
        fi
        arm-none-eabi-objcopy -O binary --only-section="$s" "$a/bin/arduplane" "$tmp/a"
        arm-none-eabi-objcopy -O binary --only-section="$s" "$b/bin/arduplane" "$tmp/b"
        cmp -s "$tmp/a" "$tmp/b" || differ "$pair section $s"
    done
    for s in $sb; do
        grep -qxF -- "$s" <<<"$sa" || differ "$pair section $s only in ${LABELS[$2]}"
    done
    rm -r "$tmp"
}

apj_diff() {  # <i> <j> [<key>...]: the .apj keys that differ, those keys left out
    local i=$1 j=$2 keys k
    shift 2
    keys=$(python3 -I -c "$APJ_KEYS" "${OUT[$i]}/bin/arduplane.apj" "${OUT[$j]}/bin/arduplane.apj" "$@")
    for k in $keys; do
        differ "${LABELS[$i]} ${LABELS[$j]} apj-key $k"
    done
}

SHAS=("$BASE" "$BASE" "$HEAD")
OUT=()
for i in 0 1 2; do
    build "${LABELS[$i]}" "${SHAS[$i]}" "${DIRS[$i]}"
    OUT[i]=${DIRS[$i]}/build/$BOARD
done

for i in 0 1 2; do
    bin=$(sha256 "${OUT[$i]}/bin/arduplane.bin")
    apj=$(sha256 "${OUT[$i]}/bin/arduplane.apj")
    result "${LABELS[$i]} $bin $apj"
done

for j in 1 2; do
    if ! cmp -s "${OUT[0]}/bin/arduplane.bin" "${OUT[$j]}/bin/arduplane.bin"; then
        differ "control-a ${LABELS[$j]} arduplane.bin"
        triage 0 "$j"
    fi
done

if ! cmp -s "${OUT[0]}/bin/arduplane.apj" "${OUT[1]}/bin/arduplane.apj"; then
    differ "control-a control-b arduplane.apj"
    apj_diff 0 1
fi
apj_diff 0 2 git_identity
for i in 0 1 2; do
    checkout=$(git -C "${DIRS[$i]}" rev-parse HEAD)
    [ "$checkout" = "${SHAS[$i]}" ] || differ "${LABELS[$i]} checkout $checkout ${SHAS[$i]}"
    want=$(git -C "${DIRS[$i]}" rev-parse --short=8 HEAD)
    got=$(python3 -I -c 'import json, sys; print(json.load(open(sys.argv[1])).get("git_identity", ""))' \
        "${OUT[$i]}/bin/arduplane.apj")
    [ "$got" = "$want" ] || differ "${LABELS[$i]} git_identity ${got:-missing} $want"
done

if [ "$ok" -eq 1 ]; then
    result IDENTICAL
    exit 0
fi
result DIFFERENT
exit 1

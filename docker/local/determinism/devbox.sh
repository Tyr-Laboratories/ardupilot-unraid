#!/bin/bash
# devbox.sh [--network] <cmd...>
#
# Runs <cmd...>, joined with spaces, under `bash -lc` as user ardupilot in a
# throwaway container from ap-build-local:latest, with:
#   - the worktree ($DETFIX_WORKTREE, default below) read-write at /src, the
#     working directory;
#   - its common git dir read-only at its host path, so git works in /src
#     (the superproject only; submodule git commands run on the host);
#   - the named volume $DETFIX_BUILD_VOLUME (default detfix-build) at /src/build;
#   - no network unless --network is given.
# The exit status is the command's. devbox.sh itself exits 2 on a usage
# error, on a DETFIX_BUILD_VOLUME that is not a volume name
# (^[A-Za-z0-9][A-Za-z0-9_.-]*$), and on a DETFIX_WORKTREE other than the
# default when DETFIX_BUILD_VOLUME is unset or empty, so two worktrees never
# share detfix-build. bash -lc re-parses "$*", so pass one quoted command
# string whenever an argument contains spaces:
#   devbox.sh 'python3 -m pytest -q -k "not panic" <file>'
set -euo pipefail

# GIT_DIR and the other variables that name a repository, inherited from a git
# hook or `git rebase -x`, would send every git below to that repository.
# shellcheck disable=SC2046  # one name per word is the point
unset $(git rev-parse --local-env-vars)

DEFAULT_WT=/Users/jforbes/Documents/Development.nosync/ardupilot-starnav-extpos/.claude/worktrees/determinism-fix
WT=${DETFIX_WORKTREE:-$DEFAULT_WT}
VOLUME=${DETFIX_BUILD_VOLUME:-detfix-build}
VOLUME_RE='^[A-Za-z0-9][A-Za-z0-9_.-]*$'
if ! [[ $VOLUME =~ $VOLUME_RE ]]; then
    echo "devbox.sh: DETFIX_BUILD_VOLUME is not a volume name ($VOLUME_RE): $VOLUME" >&2
    exit 2
fi
if [ -z "${DETFIX_BUILD_VOLUME:-}" ] && [ "$WT" != "$DEFAULT_WT" ]; then
    echo "devbox.sh: DETFIX_WORKTREE=$WT needs its own DETFIX_BUILD_VOLUME; detfix-build is the default worktree's" >&2
    exit 2
fi
network=none
if [ "${1:-}" = "--network" ]; then
    network=bridge
    shift
fi
if [ $# -eq 0 ]; then
    echo "usage: devbox.sh [--network] <cmd...>" >&2
    exit 2
fi
GITDIR=$(git -C "$WT" rev-parse --path-format=absolute --git-common-dir)
exec docker run --rm --init --network "$network" -w /src --entrypoint /bin/bash \
    -v "$WT:/src" -v "$GITDIR:$GITDIR:ro" -v "$VOLUME:/src/build" \
    -e PYTHONDONTWRITEBYTECODE=1 -e PYTEST_ADDOPTS="-p no:cacheprovider" ap-build-local:latest \
    -c 'chown ardupilot:ardupilot /src/build && exec gosu ardupilot bash -lc "$1"' devbox "$*"

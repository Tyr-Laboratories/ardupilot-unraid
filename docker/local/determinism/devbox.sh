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
# The exit status is the command's. bash -lc re-parses "$*", so pass one
# quoted command string whenever an argument contains spaces:
#   devbox.sh 'python3 -m pytest -q -k "not panic" <file>'
set -euo pipefail

WT=${DETFIX_WORKTREE:-/Users/jforbes/Documents/Development.nosync/ardupilot-starnav-extpos/.claude/worktrees/determinism-fix}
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
    -v "$WT:/src" -v "$GITDIR:$GITDIR:ro" -v "${DETFIX_BUILD_VOLUME:-detfix-build}:/src/build" \
    -e PYTHONDONTWRITEBYTECODE=1 -e PYTEST_ADDOPTS="-p no:cacheprovider" ap-build-local:latest \
    -c 'chown ardupilot:ardupilot /src/build && exec gosu ardupilot bash -lc "$1"' devbox "$*"

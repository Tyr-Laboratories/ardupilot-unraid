#!/bin/bash
# submodules.sh <checkout> [<store .git dir>]
#
# Initialises <checkout>'s submodules, nested ones included, offline from
# local module stores (RT-150: nothing is fetched from the network). The store
# defaults to the checkout's common git dir, so a worktree of the main
# checkout uses the main checkout's own module stores.
#
# Each store under <store>/modules (a dir holding HEAD) is offered for the URL
# it was cloned from, which is how nested submodules resolve. Each top-level
# submodule's store is also offered for its URL in .gitmodules and in git
# config. Every other URL goes to a dead path, so a submodule without a local
# store fails loudly instead of being fetched. Written for macOS's bash 3.2.
set -euo pipefail

# GIT_DIR and the other variables that name a repository, inherited from a git
# hook or `git rebase -x`, would send every git below to that repository.
# shellcheck disable=SC2046  # one name per word is the point
unset $(git rev-parse --local-env-vars)

if [ $# -lt 1 ] || [ $# -gt 2 ]; then
    echo "usage: submodules.sh <checkout> [<store .git dir>]" >&2
    exit 2
fi
CHECKOUT=$1
STORE=${2:-$(git -C "$CHECKOUT" rev-parse --path-format=absolute --git-common-dir)}

args=(-c protocol.file.allow=always)

while IFS= read -r cfg; do
    d=$(dirname "$cfg")
    [ -f "$d/HEAD" ] || continue
    url=$(git config -f "$cfg" --get remote.origin.url) || continue
    args+=(-c "url.file://$d.insteadOf=$url")
done < <(find "$STORE/modules" -type f -name config | LC_ALL=C sort)

while read -r key url; do
    name=${key#submodule.}
    name=${name%.url}
    if [ ! -f "$STORE/modules/$name/HEAD" ]; then
        echo "submodules.sh: no local store for submodule $name ($url)" >&2
        exit 1
    fi
    args+=(-c "url.file://$STORE/modules/$name.insteadOf=$url")
done < <({ git -C "$CHECKOUT" config -f .gitmodules --get-regexp '^submodule\..*\.url$' || true
           git -C "$CHECKOUT" config --get-regexp '^submodule\..*\.url$' || true; } | LC_ALL=C sort -u)

for prefix in https:// http:// ssh:// git:// git@; do
    args+=(-c "url.file:///nonexistent/offline-only/.insteadOf=$prefix")
done

git -C "$CHECKOUT" "${args[@]}" submodule update --init --recursive
git -C "$CHECKOUT" submodule status --recursive

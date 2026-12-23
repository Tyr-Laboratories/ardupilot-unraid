#!/bin/sh
# Bundled server entrypoint, run as root before supervisord.
#
# The deploy key: copied from the read-only bind mount /data/ssh to a tmpfs
# only apgit can read (/run/ap-git-key), then /data/ssh is masked for every
# process in the container. git fetches with it only through ap-git-ssh, run
# as apgit (core.sshCommand), so neither the services nor the tests and
# builds they start can read it.
#
# The repositories: on first start it seeds, from GitHub, the ones the
# services would otherwise each clone for themselves. If a start is cut short
# the next one resumes where it stopped instead of starting over. Every start
# then leaves each of them with exactly two remotes, and remotes.json with
# exactly those two entries:
#   - 'origin'           = upstream ArduPilot (pushes go nowhere:
#                          /etc/ardupilot/gitconfig)
#   - 'tyr-laboratories' = the Tyr Laboratories fork, over SSH with the key
# The golden repo (/data/shared-ardupilot, shared by the autotest service and
# CustomBuild's builder) is checked out at the fork's default branch with its
# submodules: RT-150's rewrites send the two jack7169 URLs its .gitmodules
# still names to the Tyr forks, and the URLs stored are the Tyr ones.
# CustomBuild's own repository is a local clone of it. The services' own
# clones are then skipped (ensure_repo() in docker/autotest/app.py,
# CustomBuild's clone_if_needed).
set -e
# The image's own tool directories, whatever PATH the container was started
# with: nothing the entrypoint runs resolves through a checkout (WP8 hostile fix)
PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
export PATH
# WP8 hostile fix: no git without RT-150's URL rewrites (gitconfig-check.sh)
sh /usr/local/sbin/gitconfig-check.sh /etc/ardupilot/gitconfig

G=/data/shared-ardupilot
C=/data/custombuild-base/ardupilot
REMOTES_JSON=/data/custombuild-base/configs/remotes.json
KEY=/run/ap-git-key
UPSTREAM=https://github.com/ArduPilot/ardupilot.git
FORK=git@github.com:Tyr-Laboratories/ardupilot-starnav-extpos.git

mkdir -p /data/custombuild-base/configs /data/buildlogs "$G" /data/autotest-workdir /data/autotest-results /workdir
for dir in /data/custombuild-base /data/custombuild-base/configs /data/autotest-workdir \
        /data/autotest-results /data/buildlogs /workdir "$G"; do
    chown ardupilot:ardupilot "$dir" 2>/dev/null || true
done

# Ensure ccache dir is writable by ardupilot user
mkdir -p /home/ardupilot/.cache/ccache
chown -R ardupilot:ardupilot /home/ardupilot/.cache

# The deploy key, apgit's alone; /data/ssh is then an empty read-only tmpfs
if [ -r /data/ssh/id_ed25519 ] && [ -r /data/ssh/known_hosts ]; then
    mkdir -p "$KEY"
    mountpoint -q "$KEY" || mount -t tmpfs -o "nosuid,nodev,noexec,size=64k,mode=0700,uid=$(id -u apgit),gid=$(id -g apgit)" \
        ap-git-key "$KEY"
    install -o apgit -g apgit -m 0600 /data/ssh/id_ed25519 "$KEY/id_ed25519"
    install -o apgit -g apgit -m 0600 /data/ssh/known_hosts "$KEY/known_hosts"
    mount -t tmpfs -o ro,nosuid,nodev,noexec,size=4k,mode=0555 ap-ssh-masked /data/ssh
else
    echo "[entrypoint] no deploy key: /data/ssh must hold id_ed25519 and known_hosts (SECRETS_DIR in" \
        "docker-compose.yml); fetching tyr-laboratories will fail" >&2
fi

# Every git the entrypoint runs does so as the service user, never as root, and
# reads the image's git config with RT-150's URL rewrites as its system config
# (the image has no /etc/gitconfig). Every git it starts inherits that,
# submodule recursion included: git-submodule clears only git's local-env-vars,
# and GIT_CONFIG_SYSTEM is not one of them.
ap_git() {
    gosu ardupilot env -u GIT_CONFIG_NOSYSTEM GIT_CONFIG_SYSTEM=/etc/ardupilot/gitconfig git "$@"
}

# remote NAME URL in repository $1: add it, or point it at URL
set_remote() {
    if ap_git -C "$1" remote get-url "$2" >/dev/null 2>&1; then
        ap_git -C "$1" remote set-url "$2" "$3"
    else
        ap_git -C "$1" remote add "$2" "$3"
    fi
}

# Exactly origin and tyr-laboratories in repository $1: remotes added since
# (the autotest API's add-remote, CustomBuild's remotes.json) last until here
only_our_remotes() {
    set_remote "$1" origin "$UPSTREAM"
    set_remote "$1" tyr-laboratories "$FORK"
    ap_git -C "$1" remote | while read -r name; do
        case "$name" in
            origin | tyr-laboratories) ;;
            *)
                echo "[entrypoint] removing remote $name from $1"
                ap_git -C "$1" remote remove "$name"
                ;;
        esac
    done
}

# Store, for every submodule URL that names the jack7169 account, the URL
# RT-150's rewrites resolve it to (ls-remote --get-url applies insteadOf
# without contacting the remote), so no config in the golden repo names it
store_rewritten_submodule_urls() {
    ap_git -C "$G" config --get-regexp '^submodule\..*\.url$' | while read -r key url; do
        case "$url" in
            *jack7169*) ap_git -C "$G" config "$key" "$(ap_git -C "$G" ls-remote --get-url "$url")" ;;
        esac
    done
    find "$G/.git/modules" -name config -type f | while read -r cfg; do
        [ -f "$(dirname "$cfg")/HEAD" ] || continue
        url=$(ap_git config --file "$cfg" remote.origin.url) || continue
        case "$url" in
            *jack7169*) ap_git config --file "$cfg" remote.origin.url "$(ap_git -C "$G" ls-remote --get-url "$url")" ;;
        esac
    done
}

# A submodule clone cut short leaves a store with no commit checked out, which
# `submodule update` will neither use nor clone again: remove each such store,
# then each working tree whose .git file points at a store that is gone, so
# the update clones them afresh
drop_unfinished_submodule_clones() {
    find "$G/.git/modules" -name HEAD -type f 2>/dev/null | while read -r head; do
        store=$(dirname "$head")
        [ -f "$store/config" ] || continue
        ap_git --git-dir="$store" rev-parse -q --verify 'HEAD^{commit}' >/dev/null 2>&1 && continue
        echo "[entrypoint] removing the unfinished submodule clone $store"
        rm -rf "$store"
    done
    links=$(find "$G" -path "$G/.git" -prune -o -name .git -type f -print | sort)
    echo "$links" | while read -r link; do
        [ -f "$link" ] || continue
        tree=$(dirname "$link")
        gitdir=$(sed -n 's/^gitdir: //p' "$link")
        case "$gitdir" in /*) ;; *) gitdir="$tree/$gitdir" ;; esac
        [ -d "$gitdir" ] && continue
        echo "[entrypoint] removing $tree, whose submodule clone is gone"
        case "$tree" in "$G"/?*) rm -rf "$tree" ;; esac
    done
}

# Before any download: the fork must be listable with the deploy key
preflight() {
    if ! [ -s "$KEY/known_hosts" ] || ! [ -s "$KEY/id_ed25519" ]; then
        echo "[entrypoint] refusing to seed $G: no deploy key or known_hosts in /data/ssh (SECRETS_DIR in" \
            "docker-compose.yml; README.md, Deployment)" >&2
        exit 1
    fi
    if ! ap_git ls-remote --heads "$FORK" >/dev/null; then
        echo "[entrypoint] refusing to seed $G: cannot list $FORK with the deploy key (the error above)" >&2
        exit 1
    fi
}

# Each step leaves what it fetched or wrote in place, so a start cut short
# resumes with the next; only a directory with no repository in it is cleared.
if [ ! -e "$G/.git/ap-build-seeded" ]; then
    preflight
    echo "[entrypoint] seeding $G from GitHub (first start: several minutes; resumes if cut short)"
    if [ ! -d "$G/.git" ]; then
        find "$G" -mindepth 1 -maxdepth 1 -exec rm -rf {} +
    fi
    ap_git init -q "$G"
    only_our_remotes "$G"
    ap_git -C "$G" fetch origin
    ap_git -C "$G" fetch --no-tags tyr-laboratories
    ap_git -C "$G" remote set-head origin --auto
    ap_git -C "$G" remote set-head tyr-laboratories --auto
    ap_git -C "$G" show-ref -q --verify refs/heads/master || ap_git -C "$G" branch --track master origin/master
    ap_git -C "$G" checkout -q -f --detach tyr-laboratories/HEAD
    drop_unfinished_submodule_clones
    ap_git -C "$G" submodule update --init --recursive
    store_rewritten_submodule_urls
    gosu ardupilot touch "$G/.git/ap-build-seeded"
    echo "[entrypoint] seed complete: $(ap_git -C "$G" rev-parse HEAD)"
fi
only_our_remotes "$G"
store_rewritten_submodule_urls

if [ ! -e "$C/.git/ap-build-seeded" ]; then
    if ! ap_git -C "$C" rev-parse -q --verify 'HEAD^{commit}' >/dev/null 2>&1; then
        echo "[entrypoint] seeding $C from $G"
        rm -rf "$C"
        ap_git clone -q --branch master "$G" "$C"
    fi
    gosu ardupilot touch "$C/.git/ap-build-seeded"
fi
only_our_remotes "$C"

# remotes.json: its origin and tyr-laboratories entries (their releases kept,
# their URLs ours), the seed's where one is missing, and no other
gosu ardupilot python3 -I - "$REMOTES_JSON" /etc/ardupilot/remotes.json <<'EOF'
import json
import os
import sys

path, seed_path = sys.argv[1], sys.argv[2]
with open(seed_path) as f:
    seed = json.load(f)
try:
    with open(path) as f:
        current = json.load(f)
    if not isinstance(current, list):
        raise ValueError("not a list")
except FileNotFoundError:
    current = None
except ValueError as e:
    print(f"[entrypoint] replacing {path}, which cannot be read ({e}), with the seed", file=sys.stderr)
    current = None
ours = {remote["name"]: remote for remote in seed}
kept = []
for remote in current or []:
    name = remote.get("name") if isinstance(remote, dict) else None
    if name in ours and name not in [k["name"] for k in kept]:
        kept.append(dict(remote, url=ours[name]["url"]))
    else:
        print(f"[entrypoint] removing remote {name} from {path}")
kept += [remote for name, remote in ours.items() if name not in [k["name"] for k in kept]]
if kept != current:
    with open(path + ".tmp", "w") as f:
        json.dump(kept, f, indent=2)
    os.replace(path + ".tmp", path)
EOF

# Set default env vars for supervisord %(ENV_*) interpolation
export CBS_LOG_LEVEL="${CBS_LOG_LEVEL:-INFO}"
export CBS_BUILD_TIMEOUT_SEC="${CBS_BUILD_TIMEOUT_SEC:-900}"
export CBS_REMOTES_RELOAD_TOKEN="${CBS_REMOTES_RELOAD_TOKEN:-}"

exec "$@"

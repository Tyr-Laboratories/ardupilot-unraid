#!/bin/sh
# Bundled server entrypoint, run as root before supervisord. On first start it
# seeds, from GitHub, the repositories the services would otherwise each clone
# for themselves, with the same two remotes; if a start is cut short, the next
# one resumes where it stopped instead of starting over:
#   - 'origin'           = upstream ArduPilot (pushes go nowhere:
#                          /etc/ardupilot/gitconfig)
#   - 'tyr-laboratories' = the Tyr Laboratories fork, over SSH with the key
# The golden repo (/data/shared-ardupilot, shared by the autotest service and
# CustomBuild's builder) is checked out at the fork's default branch with its
# submodules: RT-150's rewrites send the two jack7169 URLs its .gitmodules
# still names to the Tyr forks, and the URLs stored are the Tyr ones.
# CustomBuild's own repository is a local clone of it, and remotes.json lists
# the same two remotes. The services' own clones are then skipped
# (ensure_repo() in docker/autotest/app.py, CustomBuild's clone_if_needed).
set -e
# The image's own tool directories, whatever PATH the container was started
# with: nothing the entrypoint runs resolves through a checkout (WP8 hostile fix)
PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
export PATH
# WP8 hostile fix: no git without RT-150's URL rewrites (gitconfig-check.sh)
sh /usr/local/sbin/gitconfig-check.sh /etc/ardupilot/gitconfig

G=/data/shared-ardupilot
C=/data/custombuild-base/ardupilot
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

# Before any download: the fork must be listable with the deploy key
preflight() {
    if ! gosu ardupilot test -s /data/ssh/known_hosts || ! gosu ardupilot test -r /data/ssh/id_ed25519; then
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
    set_remote "$G" origin "$UPSTREAM"
    set_remote "$G" tyr-laboratories "$FORK"
    ap_git -C "$G" fetch origin
    ap_git -C "$G" fetch --no-tags tyr-laboratories
    ap_git -C "$G" remote set-head origin --auto
    ap_git -C "$G" remote set-head tyr-laboratories --auto
    ap_git -C "$G" show-ref -q --verify refs/heads/master || ap_git -C "$G" branch --track master origin/master
    ap_git -C "$G" checkout -q -f --detach tyr-laboratories/HEAD
    ap_git -C "$G" submodule update --init --recursive
    store_rewritten_submodule_urls
    gosu ardupilot touch "$G/.git/ap-build-seeded"
    echo "[entrypoint] seed complete: $(ap_git -C "$G" rev-parse HEAD)"
fi
set_remote "$G" origin "$UPSTREAM"
set_remote "$G" tyr-laboratories "$FORK"
store_rewritten_submodule_urls

if [ ! -e "$C/.git/ap-build-seeded" ]; then
    if ! ap_git -C "$C" rev-parse -q --verify 'HEAD^{commit}' >/dev/null 2>&1; then
        echo "[entrypoint] seeding $C from $G"
        rm -rf "$C"
        ap_git clone -q --branch master "$G" "$C"
    fi
    gosu ardupilot touch "$C/.git/ap-build-seeded"
fi
set_remote "$C" origin "$UPSTREAM"
set_remote "$C" tyr-laboratories "$FORK"

if [ ! -e /data/custombuild-base/configs/remotes.json ]; then
    install -o ardupilot -g ardupilot -m 0644 /etc/ardupilot/remotes.json /data/custombuild-base/configs/remotes.json
fi

# Set default env vars for supervisord %(ENV_*) interpolation
export CBS_LOG_LEVEL="${CBS_LOG_LEVEL:-INFO}"
export CBS_BUILD_TIMEOUT_SEC="${CBS_BUILD_TIMEOUT_SEC:-900}"
export CBS_REMOTES_RELOAD_TOKEN="${CBS_REMOTES_RELOAD_TOKEN:-}"

exec "$@"

#!/bin/sh
# Local replica entrypoint. Same directory/ownership setup as the bundled
# image, plus a one-time, offline seed of the golden repo from the read-only
# local checkout mounted at /host/extpos:
#   - remote 'tyr-laboratories' = /host/extpos (no deploy key, no network)
#   - remote 'origin'           = upstream ArduPilot, as on the bundled server
#   - submodules come from /host/extpos's own module stores where present
# After seeding, the service's ensure_repo() finds waf + modules/mavlink and
# skips its GitHub clone.
set -e
# The image's own tool directories, whatever PATH the container was started
# with: nothing the entrypoint runs resolves through a checkout (WP8 hostile fix)
PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
export PATH
# WP8 hostile fix: no git without RT-150's URL rewrites (gitconfig-check.sh)
sh /usr/local/sbin/gitconfig-check.sh /etc/ardupilot/gitconfig

G=/data/shared-ardupilot
H=/host/extpos

mkdir -p /data/buildlogs "$G" /data/autotest-workdir /data/autotest-results
for dir in /data/autotest-workdir /data/autotest-results /data/buildlogs "$G"; do
    chown ardupilot:ardupilot "$dir" 2>/dev/null || true
done

# Every git the entrypoint runs does so as the service user, never as root, and
# reads the image's git config with RT-150's URL rewrites as its system config
# (the image has no /etc/gitconfig). Every git it starts inherits that,
# submodule recursion included: git-submodule clears only git's local-env-vars,
# and GIT_CONFIG_SYSTEM is not one of them. So the rewrites do not hang on the
# service user's ~/.gitconfig.
ap_git() {
    gosu ardupilot env -u GIT_CONFIG_NOSYSTEM GIT_CONFIG_SYSTEM=/etc/ardupilot/gitconfig git "$@"
}

if [ ! -e "$G/waf" ] && [ -d "$H/.git" ]; then
    echo "[entrypoint] seeding $G from $H (offline)"
    find "$G" -mindepth 1 -maxdepth 1 -exec rm -rf {} + 2>/dev/null || true
    ap_git clone --no-checkout "$H" "$G"
    ap_git -C "$G" remote rename origin tyr-laboratories
    ap_git -C "$G" remote add origin https://github.com/ArduPilot/ardupilot.git
    ap_git -C "$G" checkout --detach HEAD
    # Point each submodule URL at the matching local module store for this
    # one command (ap_git's system config already maps the jack7169 ones).
    REWRITES=""
    for cfg in $(find "$H/.git/modules" -maxdepth 8 -name config -type f); do
        s=$(dirname "$cfg")
        [ -f "$s/HEAD" ] || continue
        u=$(ap_git config --file "$cfg" remote.origin.url 2>/dev/null) || continue
        case "$u" in *jack7169*) continue ;; esac
        REWRITES="$REWRITES -c url.$s.insteadOf=$u"
    done
    # shellcheck disable=SC2086
    ap_git -C "$G" $REWRITES submodule update --init --recursive
    echo "[entrypoint] seed complete: $(ap_git -C "$G" rev-parse HEAD)"
fi

exec "$@"

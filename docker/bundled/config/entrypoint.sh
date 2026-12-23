#!/bin/sh
set -e
# The image's own tool directories, whatever PATH the container was started
# with: nothing the entrypoint runs resolves through a checkout (WP8 hostile fix)
PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
export PATH
# WP8 hostile fix: no git without RT-150's URL rewrites (gitconfig-check.sh)
sh /usr/local/sbin/gitconfig-check.sh /etc/ardupilot/gitconfig

# Ensure data subdirectories exist
mkdir -p /data/custombuild-base/configs /data/buildlogs /data/shared-ardupilot

# Fix ownership of volume mount points for ardupilot user
for dir in /data/custombuild-base /data/autotest-workdir /data/autotest-results /data/buildlogs /workdir /data/shared-ardupilot; do
    chown ardupilot:ardupilot "$dir" 2>/dev/null || true
done

# Ensure ccache dir is writable by ardupilot user
mkdir -p /home/ardupilot/.cache/ccache
chown -R ardupilot:ardupilot /home/ardupilot/.cache

# Set default env vars for supervisord %(ENV_*) interpolation
export CBS_LOG_LEVEL="${CBS_LOG_LEVEL:-INFO}"
export CBS_BUILD_TIMEOUT_SEC="${CBS_BUILD_TIMEOUT_SEC:-900}"
export CBS_REMOTES_RELOAD_TOKEN="${CBS_REMOTES_RELOAD_TOKEN:-}"

exec "$@"

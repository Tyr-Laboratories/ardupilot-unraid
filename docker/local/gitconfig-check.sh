#!/bin/sh
# gitconfig-check.sh FILE: exit 0 if FILE is a regular file of root's and not a
# link; otherwise print one line naming it on stderr and exit 1.
#
# The entrypoint runs it on /etc/ardupilot/gitconfig, the image's git config
# with RT-150's URL rewrites, before anything else (WP8 hostile fix). The
# service user's global config only includes that file, and git skips a
# missing include without a word, so the rewrites could be lost silently.
# find examines a link itself, so -type f -user 0 matches neither a link to
# root's file nor anything else that is not root's regular file.
if [ -n "$(find "$1" -prune -type f -user 0 2>/dev/null)" ]; then
    exit 0
fi
echo "[entrypoint] refusing to start: $1, the git config with RT-150's URL rewrites, is not a regular file of root's" >&2
exit 1

#!/bin/sh
# gitconfig-check.sh FILE [UID]: exit 0 if FILE is a regular file, not a link,
# owned by UID (0, root, unless given; the tests give their own), that no group
# or other user can write and others can read; otherwise print one line naming
# it on stderr and exit 1.
#
# The entrypoint runs it on /etc/ardupilot/gitconfig, the image's git config
# with RT-150's URL rewrites, before anything else (WP8 hostile fix). Git skips
# a missing include without a word, and in the clean environment a file it
# cannot read, so the rewrites could be lost silently; a file its group or
# others can write could lose them too. The service user reads root's file
# through its "other" read bit. find examines a link itself, so -type f matches
# no link; the -perm tests are POSIX.
if [ -n "$(find "$1" -prune -type f -user "${2:-0}" -perm -004 ! -perm -020 ! -perm -002 2>/dev/null)" ]; then
    exit 0
fi
echo "[entrypoint] refusing to start: $1, the git config with RT-150's URL rewrites, is not a regular file of root's, readable by all and writable by root alone" >&2
exit 1

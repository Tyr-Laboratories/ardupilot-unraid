#!/bin/sh
# gitconfig-check.sh FILE [UID]: exit 0 if FILE is a regular file, not a link,
# owned by UID (0, root, unless given; the tests give their own), that no group
# or other user can write, that others can read and the service user does read,
# in a directory of UID's that no group or other user can write; otherwise
# print one line naming it on stderr and exit 1.
#
# The entrypoint runs it on /etc/ardupilot/gitconfig, the image's git config
# with RT-150's URL rewrites, before anything else (WP8 hostile fix). Git skips
# a missing include without a word, and in the clean environment a file it
# cannot read, so the rewrites could be lost silently; a file its group or
# others can write could lose them too, and a directory they can write could
# let the file be replaced after this check. The service user reads root's file
# through its "other" read bit, which is required as app.py requires it; and
# whether the service user can read the file is asked as that user, through
# gosu when this runs as root (root reads anything, whatever the file's group or
# its directory allow), else as the user running it. find examines a link
# itself, so -type f matches no link; -H follows a link to the directory, to the
# directory that holds the file; the -perm tests are POSIX.
owner=${2:-0}
if [ "$(id -u)" = 0 ]; then
    reads() { gosu ardupilot test -r "$1"; }
else
    reads() { test -r "$1"; }
fi
if [ -n "$(find "$1" -prune -type f -user "$owner" -perm -004 ! -perm -020 ! -perm -002 2>/dev/null)" ] &&
    [ -n "$(find -H "$(dirname "$1")" -prune -type d -user "$owner" ! -perm -020 ! -perm -002 2>/dev/null)" ] &&
    reads "$1" 2>/dev/null; then
    exit 0
fi
echo "[entrypoint] refusing to start: $1, the git config with RT-150's URL rewrites, is not a regular file of root's that only root can write, others can read and the service user does read, in a directory only root can write" >&2
exit 1

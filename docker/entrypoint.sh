#!/bin/sh
# Container entrypoint: run the app as an unprivileged user.
#
# Started as root (the default), it aligns the "marten" user with PUID/PGID,
# fixes ownership of /data when needed and drops privileges before exec.
# Started with an explicit non-root user (compose `user:`), it changes nothing.
set -eu

if [ "$(id -u)" != "0" ]; then
    exec "$@"
fi

PUID="${PUID:-1000}"
PGID="${PGID:-1000}"

case "$PUID$PGID" in
    *[!0-9]*)
        echo "entrypoint: PUID and PGID must be numeric (got PUID=$PUID PGID=$PGID)" >&2
        exit 1
        ;;
esac
if [ "$PUID" = "0" ] || [ "$PGID" = "0" ]; then
    echo "entrypoint: refusing to run the app as root (PUID/PGID 0)" >&2
    exit 1
fi

if [ "$(id -g marten)" != "$PGID" ]; then
    groupmod --non-unique --gid "$PGID" marten
fi
if [ "$(id -u marten)" != "$PUID" ]; then
    usermod --non-unique --uid "$PUID" marten
fi

# Only /data belongs to the app; /scripts and /config are the user's and stay untouched.
if [ "$(stat -c %u:%g /data)" != "$PUID:$PGID" ]; then
    chown -R "$PUID:$PGID" /data
fi

exec setpriv --reuid="$PUID" --regid="$PGID" --init-groups --no-new-privs -- "$@"

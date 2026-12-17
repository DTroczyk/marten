#!/bin/sh
# Container entrypoint: run the app as an unprivileged user.
#
# Started as root (the default), it aligns the "marten" user with PUID/PGID,
# fixes ownership of /data when needed and drops privileges before exec.
# Started with an explicit non-root user (compose `user:`), it changes nothing.
set -eu

# Highest id usermod/groupmod accept; 4294967295 is (uid_t)-1, "no change".
MAX_ID=4294967294

fail() {
    echo "entrypoint: $*" >&2
    exit 1
}

# Print the canonical decimal form of an id (leading zeros stripped), or fail.
# Only plain decimal digits are accepted; the length guard keeps the numeric
# comparison within the shell's integer range, so huge values cannot wrap to 0.
normalise_id() {
    name="$1"
    value="$2"
    case "$value" in
        "" | *[!0-9]*) fail "$name must be a decimal number (got $name=$value)" ;;
    esac
    while [ "${value#0}" != "$value" ]; do
        value="${value#0}"
    done
    value="${value:-0}"
    if [ "${#value}" -gt 10 ] || [ "$value" -gt "$MAX_ID" ]; then
        fail "$name is out of range (got $name=$2, maximum $MAX_ID)"
    fi
    if [ "$value" -eq 0 ]; then
        fail "refusing to run the app as root ($name=$2)"
    fi
    echo "$value"
}

# Started with an explicit non-root user: run as is, but never with the root group.
if [ "$(id -u)" != "0" ]; then
    if [ "$(id -g)" = "0" ]; then
        fail "refusing to run the app with the root group (started as $(id -u):0); set a non-zero group in the container user"
    fi
    exec "$@"
fi

# Command substitution runs in a subshell, so `exit` in fail() needs the `|| exit 1`.
PUID="$(normalise_id PUID "${PUID:-1000}")" || exit 1
PGID="$(normalise_id PGID "${PGID:-1000}")" || exit 1

if [ "$(id -g marten)" != "$PGID" ]; then
    groupmod --non-unique --gid "$PGID" marten
fi
if [ "$(id -u marten)" != "$PUID" ]; then
    usermod --non-unique --uid "$PUID" marten
fi

# Defence in depth: never hand over to an account that resolves to root.
if [ "$(id -u marten)" != "$PUID" ] || [ "$(id -g marten)" != "$PGID" ] \
    || [ "$(id -u marten)" -eq 0 ] || [ "$(id -g marten)" -eq 0 ]; then
    fail "refusing to run the app as root (marten resolved to $(id -u marten):$(id -g marten))"
fi

# Only /data belongs to the app; /scripts and /config are the user's and stay untouched.
if [ "$(stat -c %u:%g /data)" != "$PUID:$PGID" ]; then
    chown -R "$PUID:$PGID" /data
fi

exec setpriv --reuid="$PUID" --regid="$PGID" --clear-groups --no-new-privs -- "$@"

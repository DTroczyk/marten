#!/bin/sh
# Single quotes are intentional: those commands are expanded inside the container.
# shellcheck disable=SC2016
# Smoke tests for the runtime image: entrypoint user handling and the health check.
# Usage: sh tests/image/test_image.sh <image>
set -eu

IMAGE="${1:?usage: test_image.sh <image>}"
HASH='$argon2id$v=19$m=65536,t=3,p=4$c2FsdHNhbHQ$aGFzaGhhc2g' # gitleaks:allow
KEY='image-test-secret-key-0123456789abcdef' # gitleaks:allow
NAME="marten-image-test-$$"
failures=0

check() {
    description="$1"
    expected="$2"
    actual="$3"
    if [ "$expected" = "$actual" ]; then
        echo "ok   - $description"
    else
        echo "FAIL - $description: expected '$expected', got '$actual'"
        failures=$((failures + 1))
    fi
}

run() {
    docker run --rm "$@"
}

check "default user is 1000:1000" "1000:1000" \
    "$(run "$IMAGE" sh -c 'echo "$(id -u):$(id -g)"')"

check "PUID/PGID are applied" "1234:2345" \
    "$(run -e PUID=1234 -e PGID=2345 "$IMAGE" sh -c 'echo "$(id -u):$(id -g)"')"

check "/data is owned by PUID/PGID" "1234:2345" \
    "$(run -e PUID=1234 -e PGID=2345 "$IMAGE" stat -c %u:%g /data)"

check "explicit non-root user is kept" "2000:2000" \
    "$(run --user 2000:2000 "$IMAGE" sh -c 'echo "$(id -u):$(id -g)"')"

# Prints "refused" when the entrypoint exits non-zero with the message and never runs the command.
refusal() {
    message="$1"
    shift
    if output="$(run "$@" "$IMAGE" echo command-started 2>&1)"; then
        echo "started (exit 0): $output"
    elif echo "$output" | grep -q command-started; then
        echo "started: $output"
    elif echo "$output" | grep -qF "$message"; then
        echo refused
    else
        echo "unexpected: $output"
    fi
}

ROOT_REFUSED='refusing to run the app as root'
check "PUID 0 is refused" "refused" "$(refusal "$ROOT_REFUSED" -e PUID=0)"
check "PUID 00 is refused" "refused" "$(refusal "$ROOT_REFUSED" -e PUID=00)"
check "PUID 000 and PGID 000 are refused" "refused" "$(refusal "$ROOT_REFUSED" -e PUID=000 -e PGID=000)"
check "PGID 00 is refused" "refused" "$(refusal "$ROOT_REFUSED" -e PGID=00)"
check "non-numeric PUID is refused" "refused" "$(refusal 'must be a decimal number' -e PUID=1e3)"
check "negative PGID is refused" "refused" "$(refusal 'must be a decimal number' -e PGID=-1)"
check "PUID with a space is refused" "refused" "$(refusal 'must be a decimal number' -e 'PUID= 1000')"
check "PGID with a newline is refused" "refused" "$(refusal 'must be a decimal number' -e "PGID=1000
")"
check "PUID with non-ASCII digits is refused" "refused" "$(refusal 'must be a decimal number' -e 'PUID=١٠٠٠')"
check "explicit user with the root group is refused" "refused" \
    "$(refusal 'refusing to run the app with the root group' --user 1000:0)"
check "PUID above the uid range is refused" "refused" "$(refusal 'out of range' -e PUID=4294967295)"
check "PUID that would wrap to 0 is refused" "refused" \
    "$(refusal 'out of range' -e PUID=18446744073709551616)"

check "PUID/PGID with leading zeros are normalised" "1000:1234" \
    "$(run -e PUID=01000 -e PGID=0001234 "$IMAGE" sh -c 'echo "$(id -u):$(id -g)"')"

# uid 33 is www-data in the base image; its supplementary groups must not be inherited.
check "the app has PGID as its only group" "33:2345:2345" \
    "$(run -e PUID=33 -e PGID=2345 "$IMAGE" sh -c 'echo "$(id -u):$(id -g):$(id -G)"')"

# /data already matches the normalised ids, so the entrypoint must not chown it again.
check "leading zeros do not trigger a chown of /data" "4321" \
    "$(run --entrypoint sh "$IMAGE" -c \
        'touch /data/marker && chown 4321 /data/marker && PUID=01000 PGID=01000 docker-entrypoint stat -c %u /data/marker')"

check "hash-password needs no settings" '$argon2id' \
    "$(echo 'image-test' | run -i "$IMAGE" python -m marten hash-password --stdin | cut -c1-9)"

check "invalid configuration exits with 2" "2" \
    "$(run "$IMAGE" >/dev/null 2>&1 && echo 0 || echo $?)"

# With an explicit user the entrypoint does not chown /data (owned by 1000 in the image).
check "explicit user without write access to /data exits with 2" "2" \
    "$(run --user 4321:4321 -e APP_PASSWORD_HASH="$HASH" -e APP_SECRET_KEY="$KEY" "$IMAGE" \
        >/dev/null 2>&1 && echo 0 || echo $?)"
check "explicit user without write access to /data gets a clear message" "1" \
    "$(run --user 4321:4321 -e APP_PASSWORD_HASH="$HASH" -e APP_SECRET_KEY="$KEY" "$IMAGE" 2>&1 \
        | grep -cF 'DATA_DIR: /data is not writable (owner uid 1000); the app runs as uid 4321')"

docker run -d --name "$NAME" -e APP_PASSWORD_HASH="$HASH" -e APP_SECRET_KEY="$KEY" \
    -e BASE_PATH=/marten --health-interval=2s --health-start-period=2s "$IMAGE" >/dev/null
trap 'docker rm -f "$NAME" >/dev/null 2>&1 || true' EXIT

status=starting
for _ in $(seq 1 30); do
    status="$(docker inspect --format '{{.State.Health.Status}}' "$NAME")"
    [ "$status" = "starting" ] || break
    sleep 1
done
check "container becomes healthy under BASE_PATH" "healthy" "$status"

# Templates and static files are package data; they must be in the installed app.
HTTP_STATUS='import sys, urllib.request
print(urllib.request.urlopen("http://127.0.0.1:8000" + sys.argv[1]).status)'
check "login page is served" "200" \
    "$(docker exec "$NAME" python -c "$HTTP_STATUS" /marten/login 2>&1)"
check "vendored Pico.css is served" "200" \
    "$(docker exec "$NAME" python -c "$HTTP_STATUS" /marten/static/vendor/pico/pico.min.css 2>&1)"

# Compiled catalogs are built in the image, not committed; they must be in the installed app.
POLISH_LOGIN='import urllib.request
request = urllib.request.Request("http://127.0.0.1:8000/marten/login", headers={"Accept-Language": "pl"})
print("Has\u0142o" in urllib.request.urlopen(request).read().decode())'
check "login page is translated to Polish" "True" \
    "$(docker exec "$NAME" python -c "$POLISH_LOGIN" 2>&1)"

# The app process is the one whose command line is exactly "python -m marten serve".
APP_UID_PROBE='for p in /proc/[0-9]*; do
    if [ "$(tr "\0" " " < "$p/cmdline" 2>/dev/null)" = "python -m marten serve " ]; then stat -c %u "$p"; fi
done'
check "app process runs as 1000" "1000" "$(docker exec "$NAME" sh -c "$APP_UID_PROBE")"

if [ "$failures" -ne 0 ]; then
    echo "$failures check(s) failed"
    docker logs "$NAME" || true
    exit 1
fi
echo "all image checks passed"

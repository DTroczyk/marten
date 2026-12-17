#!/usr/bin/env sh
# Check the coverage target of the core packages (CLAUDE.md, "Tests"): each package on its
# own, not only the total. Reads the coverage data file that `coverage run` or
# `coverage combine` left (COVERAGE_FILE, default .coverage).
#
#   sh tools/check_coverage.sh                # every module; CI, after combining the SSH job
#   sh tools/check_coverage.sh --without-ssh  # leaves out runner/ssh.py, which only the SSH
#                                             # tests exercise (make test-ssh); make check
set -eu

MIN=80
PACKAGES="runner scheduler auth manifest events"

omit=""
case "${1:-}" in
    "") ;;
    --without-ssh) omit="*/marten/runner/ssh.py" ;;
    *) echo "usage: $0 [--without-ssh]" >&2; exit 2 ;;
esac

status=0
for package in $PACKAGES; do
    # coverage exits 2 when the total is below --fail-under; the total is printed either way.
    if total=$(uv run --no-sync coverage report --include="*/marten/$package/*" \
        ${omit:+--omit="$omit"} --format=total --precision=1 --fail-under="$MIN"); then
        echo "coverage of $package: $total% (minimum $MIN%)"
    else
        echo "coverage of $package is below the minimum of $MIN%: $total" >&2
        status=1
    fi
done
[ -z "$omit" ] || echo "not counted: $omit (covered by make test-ssh and enforced in CI)"
exit $status

#!/usr/bin/env sh
# Check the coverage target of the core packages (CLAUDE.md, "Tests"): each package on its
# own, not only the total. Reads the coverage data file that `coverage run` or
# `coverage combine` left (COVERAGE_FILE, default .coverage).
#
#   sh tools/check_coverage.sh                # every module; CI, after combining the SSH job.
#                                             # runner/ssh.py is also checked on its own, which
#                                             # proves the SSH job's data was combined.
#   sh tools/check_coverage.sh --without-ssh  # leaves out runner/ssh.py, which only the SSH
#                                             # tests exercise (make test-ssh); make check
set -eu

MIN=80
TARGETS="runner scheduler auth manifest events runner/ssh.py"
SSH_MODULE="runner/ssh.py"

omit=""
case "${1:-}" in
    "") ;;
    --without-ssh) omit="*/marten/$SSH_MODULE" ;;
    *) echo "usage: $0 [--without-ssh]" >&2; exit 2 ;;
esac

status=0
for target in $TARGETS; do
    case "$target" in
        "$SSH_MODULE") [ -z "$omit" ] || continue; include="*/marten/$target" ;;
        *) include="*/marten/$target/*" ;;
    esac
    # coverage exits 2 when the total is below --fail-under; the total is printed either way.
    if total=$(uv run --no-sync coverage report --include="$include" \
        ${omit:+--omit="$omit"} --format=total --precision=1 --fail-under="$MIN"); then
        echo "coverage of $target: $total% (minimum $MIN%)"
    else
        echo "coverage of $target is below the minimum of $MIN%: $total" >&2
        status=1
    fi
done
[ -z "$omit" ] || echo "not counted: $omit (covered by make test-ssh and enforced in CI)"
exit $status

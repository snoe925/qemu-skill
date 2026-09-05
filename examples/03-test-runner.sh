#!/bin/sh
# 03 A tiny test runner: assertions, stderr for diagnostics, non-zero exit
#    on failure. toybox sh has no `set -e`; count failures explicitly.
# run:    python3 scripts/sandbox.py --run-script examples/03-test-runner.sh --no-9p
# expect: exit_code 1, stdout lists PASS/FAIL, stderr explains the failure.
fails=0
check() {  # check NAME EXPECTED ACTUAL
    if [ "$2" = "$3" ]; then echo "PASS $1"
    else echo "FAIL $1"; echo "  $1: expected [$2] got [$3]" >&2; fails=$((fails + 1)); fi
}
check "arithmetic"   "42"  "$((6 * 7))"
check "string-ops"   "abc" "$(printf 'cba' | rev)"
check "pipes"        "3"   "$(printf 'x\ny\nz\n' | wc -l | sed 's/ //g')"
check "deliberate"   "1"   "2"
echo "$fails failure(s)"
exit "$fails"

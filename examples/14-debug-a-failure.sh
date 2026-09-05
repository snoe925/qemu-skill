#!/bin/sh
# 14 What failure looks like, so you can tell the three cases apart:
#    (a) the TASK fails    -> exit_code = its status, stderr has its message
#    (b) the HARNESS fails -> exit_code = -1 (timeout, guest died), stderr
#        ends with "sandbox: ..." and the console tail is printed; read
#        console_log (tmp/runs/last/console.log) before retrying.
#    (c) a TOOL is missing -> "not found" on stderr: fetch it on the host
#        (python3 -> --fetch-apk python3, then sbx-apk add python3).
# run:    python3 scripts/sandbox.py --run-script examples/14-debug-a-failure.sh --no-9p
#         python3 scripts/sandbox.py -c "echo partial; sleep 60" --no-9p --timeout 5   # case (b)
# expect: exit_code 4 with diagnostics on stderr; the -c run: -1 + console tail,
#         and "partial" is still delivered in stdout.
# note:   toybox sh HANGS if a command in a pipeline exits non-zero, so a
#         failing command is never piped: redirect to a file, test $?, then
#         process the file.
echo "attempting things that fail"
cat /nonexistent > /tmp/out 2>&1
echo "  (a) cat rc=$? -> $(cat /tmp/out)" >&2
python3 --version > /tmp/out 2>&1
echo "  (c) python3 rc=$? -> $(cat /tmp/out)" >&2
echo "  the exit code carries the verdict" >&2
exit 4

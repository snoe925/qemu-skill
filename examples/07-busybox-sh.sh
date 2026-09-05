#!/bin/sh
# 07 Real shell scripting: toybox sh (the launcher) has no set -e / set --,
#    no awk/tr, and hangs on failing pipelines. For anything non-trivial
#    write the logic for busybox ash inside the rootfs and run it with
#    `sbx-chroot sh FILE` -- a proper POSIX shell; exit status propagates.
# prep:   python3 scripts/sandbox.py --fetch-apk busybox
# run:    python3 scripts/sandbox.py --run-script examples/07-busybox-sh.sh
# expect: exit_code 3 (propagated from the inner script), awk output shown.
sbx-apk add busybox > /tmp/apk.log 2>&1 || { cat /tmp/apk.log >&2; exit 1; }
cat > /tmp/real.sh <<'S'
#!/bin/sh
set -eu
people="alice 30
bob 25
carol 35"
echo "$people" | awk '{ sum += $2 } END { print "avg age", sum/NR }'
echo "oldest: $(echo "$people" | sort -k2 -n | tail -1 | cut -d' ' -f1)"
false | true; echo "pipelines with failures are fine here"
[ -d /nonexistent ] && echo "never" || echo "conditionals are fine too"
exit 3
S
sbx-chroot sh /tmp/real.sh
rc=$?
echo "inner rc=$rc"
exit $rc

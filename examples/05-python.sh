#!/bin/sh
# 05 Install Python from Alpine packages the HOST fetched, into the persistent
#    rootfs ./share/rootfs, then run a Python program. The install survives
#    reboots: the next run skips straight to "already installed".
# prep:   python3 scripts/sandbox.py --fetch-apk python3          (host, ~25 MB once)
# run:    python3 scripts/sandbox.py --run-script examples/05-python.sh --timeout 300
# expect: exit_code 0; "OK: ... packages", then the Python output.
sbx-apk add python3 > /tmp/apk.log 2>&1 || { cat /tmp/apk.log >&2; exit 1; }
tail -1 /tmp/apk.log
cat > /tmp/prog.py <<'PY'
import json, platform, sqlite3, sys
db = sqlite3.connect(":memory:")
db.execute("create table t(n)"); db.executemany("insert into t values (?)", [(i,) for i in range(10)])
total = db.execute("select sum(n) from t").fetchone()[0]
print(json.dumps({"python": platform.python_version(), "libc": platform.libc_ver()[0] or "musl", "sum": total}))
PY
sbx-chroot python3 /tmp/prog.py

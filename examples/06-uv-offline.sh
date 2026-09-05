#!/bin/sh
# 06 uv (Rust Python package manager, from Alpine community) creating a venv
#    and installing wheels the host downloaded from PyPI -- fully offline.
#    --fetch-pypi does not resolve dependencies: read "requires" in its JSON
#    output and fetch those too (rich -> markdown-it-py, pygments -> mdurl).
# prep:   python3 scripts/sandbox.py --fetch-apk uv python3
#         python3 scripts/sandbox.py --fetch-pypi rich markdown-it-py pygments mdurl
# run:    python3 scripts/sandbox.py --run-script examples/06-uv-offline.sh --timeout 300
# expect: exit_code 0; uv version, "Installed 4 packages", a rich-rendered table.
sbx-apk add uv python3 > /tmp/apk.log 2>&1 || { cat /tmp/apk.log >&2; exit 1; }
sbx-chroot uv --version
cat > /tmp/uv.sh <<'S'
set -e
cd /tmp && rm -rf venv
uv venv -q --python /usr/bin/python3 venv
uv pip install -q --python venv/bin/python --offline --no-index --find-links /mnt/share/wheels rich
venv/bin/python - <<'PY'
from rich.console import Console
from rich.table import Table
t = Table(title="offline venv"); t.add_column("package"); t.add_column("version")
import importlib.metadata as m
for d in sorted(m.distributions(), key=lambda d: d.metadata["Name"]):
    t.add_row(d.metadata["Name"], d.version)
Console(width=60, force_terminal=False).print(t)
PY
S
sbx-chroot sh /tmp/uv.sh

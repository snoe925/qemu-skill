#!/bin/sh
# 12 The host fetches an arbitrary URL into ./share/dl; the guest verifies
#    and processes it offline. (Pattern: fetch -> run -> fetch -> run.)
# prep:   python3 scripts/sandbox.py --fetch https://dl-cdn.alpinelinux.org/alpine/latest-stable/releases/aarch64/latest-releases.yaml
# run:    python3 scripts/sandbox.py --run-script examples/12-fetch-and-verify.sh
# expect: exit_code 0; sha256, byte size, and the release titles parsed out.
f=/mnt/share/dl/latest-releases.yaml
[ -f "$f" ] || { echo "$f missing -- run the prep --fetch on the host" >&2; exit 2; }
echo "size:   $(stat -c %s "$f") bytes"
echo "sha256: $(sha256sum "$f" | cut -d' ' -f1)"
echo "flavors:"; grep -E '^\s*title:' "$f" | sed 's/.*title: */  /' | sort -u
echo "version: $(grep -m1 -E '^\s*version:' "$f" | sed 's/.*version: *//')"

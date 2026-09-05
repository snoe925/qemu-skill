#!/bin/sh
# 02 Files in, files out through ./share (guest sees it at /mnt/share; the
#    task's cwd is /mnt/share/tmp). Everything the guest writes there is on
#    the host after the run.
# prep:   printf 'banana\napple\ncherry\napple\n' > share/tmp/input.txt
# run:    python3 scripts/sandbox.py --run-script examples/02-share-files.sh
# expect: stdout "3 unique words"; host file share/tmp/result.txt exists.
# after:  cat share/tmp/result.txt ; rm share/tmp/input.txt share/tmp/result.txt
[ -f input.txt ] || { echo "input.txt missing in ./share/tmp (see prep)" >&2; exit 2; }
sort -u input.txt > result.txt
echo "$(wc -l < result.txt) unique words"
echo "sha256: $(sha256sum result.txt | cut -c1-16)..."

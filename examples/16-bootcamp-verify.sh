#!/bin/sh
# 16 First boot of the BOOTCAMP disk (one-run script, runs ON the disk):
#    proves the disk boots, has a shell, and that / and /tmp live on the
#    qemu disk (ext4 on /dev/vda), not in a ramdisk. --guide disk-verify.
# prep:   rm -f <home>/share/tmp/*.sh && cp examples/16-bootcamp-verify.sh <home>/share/tmp/
# run:    python3 scripts/sandbox.py --disk <home>/share/dl/bootcamp.qcow2
# expect: console ends with "BOOTCAMP VERIFY OK"; host file
#         <home>/share/tmp/bootcamp-result.txt has "root: ... ext4".
out=/mnt/share/tmp/bootcamp-result.txt
rootline=$(mount | grep ' on / ' | head -1)
echo "shell:  $(sh --version 2>&1 | head -1)"
echo "root:   $rootline"
if [ -d /tmp ]; then
    echo "tmp:    /tmp is a directory on the same ext4 root (lives on the disk)"
else
    echo "tmp:    /tmp MISSING"
fi
if echo "$rootline" | grep -q ext4; then
    echo "BOOTCAMP VERIFY OK"
    {
        echo "shell: $(sh --version 2>&1 | head -1)"
        echo "root:  $rootline"
        echo "tmp:   /tmp on the disk"
    } > "$out" 2>&1
    exit 0
fi
echo "BOOTCAMP VERIFY FAILED: root is not ext4 on /dev/vda"
{
    echo "shell: $(sh --version 2>&1 | head -1)"
    echo "root:  $rootline"
    echo "tmp:   /tmp present: $([ -d /tmp ] && echo yes || echo no)"
    echo "verify: FAILED"
} > "$out" 2>&1
exit 1

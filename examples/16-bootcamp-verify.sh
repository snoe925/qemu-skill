#!/bin/sh
# 16 First boot of the BOOTCAMP disk (one-run script, runs ON the disk):
#    proves the disk boots, has a shell, and that / and /tmp live on the
#    qemu disk (ext4 on /dev/vda), not in a ramdisk. --guide disk-verify.
# prep:   rm -f <home>/share/tmp/*.sh && cp examples/16-bootcamp-verify.sh <home>/share/tmp/
# run:    python3 scripts/sandbox.py --disk <home>/share/dl/bootcamp.qcow2
# expect: console ends with "BOOTCAMP VERIFY OK"; host file
#         <home>/share/tmp/bootcamp-result.txt has "root: ... ext4" and
#         /tmp on the same filesystem as /.
out=/mnt/share/tmp/bootcamp-result.txt
rootline=$(mount | grep ' on / ' | head -1)
tmpline=$(mount | grep ' on /tmp ' | head -1)
echo "shell:  $(sh --version 2>&1 | head -1)"
echo "root:   $rootline"
if [ -n "$tmpline" ]; then
    echo "tmpmnt: $tmpline"
else
    echo "tmpmnt: /tmp is not a separate mount (directory on /)"
fi

fail=""
if ! echo "$rootline" | grep -q ext4; then
    fail="root is not ext4"
fi
if [ ! -d /tmp ]; then
    fail="${fail:+$fail; }/tmp MISSING"
fi
# A tmpfs (or any non-ext4) mount on /tmp means /tmp is not on the disk.
if echo "$tmpline" | grep -q tmpfs; then
    fail="${fail:+$fail; }/tmp is tmpfs, not on the disk"
fi
if [ -n "$tmpline" ] && ! echo "$tmpline" | grep -q ext4; then
    fail="${fail:+$fail; }/tmp mount is not ext4 on the disk"
fi

# Same filesystem as / is the proof: a tmpfs /tmp has a different device.
# Word-split so a padded df first column still yields the device.
set -- $(df / | tail -1)
root_dev=$1
set -- $(df /tmp | tail -1)
tmp_dev=$1
echo "rootdev: $root_dev"
echo "tmpdev:  $tmp_dev"
if [ -z "$root_dev" ] || [ -z "$tmp_dev" ] || [ "$root_dev" != "$tmp_dev" ]; then
    fail="${fail:+$fail; }/tmp is not on the same filesystem as /"
fi
if ! echo "$root_dev" | grep -q '/dev/vda'; then
    fail="${fail:+$fail; }root filesystem is not /dev/vda"
fi

if [ -z "$fail" ]; then
    echo "tmp:    /tmp is on the disk (same filesystem as /, $tmp_dev)"
    echo "BOOTCAMP VERIFY OK"
    {
        echo "shell: $(sh --version 2>&1 | head -1)"
        echo "root:  $rootline"
        echo "tmp:   /tmp on the disk ($tmp_dev, same filesystem as /)"
    } > "$out" 2>&1
    exit 0
fi
echo "BOOTCAMP VERIFY FAILED: $fail"
{
    echo "shell: $(sh --version 2>&1 | head -1)"
    echo "root:  $rootline"
    echo "tmp:   /tmp present: $([ -d /tmp ] && echo yes || echo no); device $tmp_dev"
    echo "verify: FAILED ($fail)"
} > "$out" 2>&1
exit 1

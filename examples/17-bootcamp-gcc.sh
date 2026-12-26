#!/bin/sh
# 17 Install the C compiler INTO the BOOTCAMP disk: gcc + musl-dev unpacked
#    into the mounted image with SBX_ROOT, so the disk carries its own
#    toolchain. ~70 MB of packages; can take a minute. --guide disk-gcc.
# prep:   python3 scripts/sandbox.py --fetch-apk gcc musl-dev
# run:    python3 scripts/sandbox.py --run-script examples/17-bootcamp-gcc.sh --attach <home>/share/dl/bootcamp.qcow2 --timeout 600
# expect: exit_code 0, "gcc installed in the bootcamp disk".
sbx-apk add gcc musl-dev > /tmp/apk.log 2>&1 || { tail -3 /tmp/apk.log >&2; exit 1; }
[ -b /dev/vda ] || { echo "no /dev/vda -- pass --attach <home>/share/dl/bootcamp.qcow2" >&2; exit 2; }
mount -t ext4 /dev/vda /mnt/disk
SBX_ROOT=/mnt/disk sbx-apk add gcc musl-dev > /tmp/apk2.log 2>&1 || {
    tail -3 /tmp/apk2.log >&2
    umount /mnt/disk
    exit 1
}
if [ ! -x /mnt/disk/usr/bin/gcc ]; then
    echo "gcc missing after install into the disk" >&2
    umount /mnt/disk
    exit 1
fi
mkdir -p /mnt/disk/tmp          # keep /tmp on the disk even if baselayout changed
umount /mnt/disk
echo "gcc installed in the bootcamp disk"

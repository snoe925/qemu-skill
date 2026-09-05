#!/bin/sh
# 08 Attach a disk image as /dev/vda: format it, mount it, write to it.
#    Run twice: the second boot finds the file from the first (disk persists).
# prep:   python3 scripts/sandbox.py --fetch-apk e2fsprogs
#         qemu-img create -f qcow2 share/dl/scratch.qcow2 256M
# run:    python3 scripts/sandbox.py --run-script examples/08-scratch-disk.sh --attach share/dl/scratch.qcow2
# expect: 1st run "formatted ... boots=1"; 2nd run "boots=2" (no reformat).
sbx-apk add e2fsprogs > /tmp/apk.log 2>&1 || { cat /tmp/apk.log >&2; exit 1; }
[ -b /dev/vda ] || { echo "no /dev/vda -- pass --attach IMAGE" >&2; exit 2; }
if ! mount -t ext4 /dev/vda /mnt/disk 2>/dev/null; then
    sbx-chroot mkfs.ext4 -q -L scratch /dev/vda
    mount -t ext4 /dev/vda /mnt/disk
    echo "formatted $(sbx-chroot blkid /dev/vda | cut -d' ' -f2-)"
fi
n=$(cat /mnt/disk/boots 2>/dev/null || echo 0); n=$((n + 1)); echo "$n" > /mnt/disk/boots
echo "$(date) boot $n" >> /mnt/disk/log.txt
echo "boots=$n  entries=$(wc -l < /mnt/disk/log.txt)  $(df -h /mnt/disk | tail -1 | sed 's/  */ /g' | cut -d' ' -f2-5)"
umount /mnt/disk

#!/bin/sh
# 10 Extra kernel modules from the host + image tooling: build an ext4 image
#    file and loop-mount it, then pack a directory into a squashfs and mount
#    that read-only. The images land in ./share/dl for the host.
# prep:   python3 scripts/sandbox.py --fetch-modules loop squashfs
#         python3 scripts/sandbox.py --fetch-apk e2fsprogs squashfs-tools
# run:    python3 scripts/sandbox.py --run-script examples/10-loop-and-squashfs.sh --timeout 300
# expect: exit_code 0; "loop ok", "squashfs ok", two image files listed.
sbx-apk add e2fsprogs squashfs-tools > /tmp/apk.log 2>&1 || { cat /tmp/apk.log >&2; exit 1; }
insmod /mnt/share/modules/loop.ko && insmod /mnt/share/modules/squashfs.ko || { echo "modules missing (see prep)" >&2; exit 2; }
# ext4 image file (/tmp is shared with the chroot)
dd if=/dev/zero of=/tmp/data.ext4 bs=1M count=16 2>/dev/null
sbx-chroot mkfs.ext4 -q -F /tmp/data.ext4
mkdir -p /mnt/loop && mount -o loop /tmp/data.ext4 /mnt/loop
for i in 1 2 3; do echo "record $i" > /mnt/loop/rec$i.txt; done
echo "loop ok: $(ls /mnt/loop/*.txt | wc -l) records on $(df -h /mnt/loop | tail -1 | sed 's/  */ /g' | cut -d' ' -f2) image"
umount /mnt/loop
# squashfs of a directory tree
mkdir -p /tmp/tree/docs && echo "hello squash" > /tmp/tree/docs/readme.txt && cp /bin/toybox /tmp/tree/
sbx-chroot mksquashfs /tmp/tree /tmp/tree.squashfs -quiet -no-progress -comp gzip
mkdir -p /mnt/sq && mount -t squashfs -o loop /tmp/tree.squashfs /mnt/sq
echo "squashfs ok: $(cat /mnt/sq/docs/readme.txt); toybox inside is $(stat -c %s /mnt/sq/toybox) bytes"
umount /mnt/sq
cp /tmp/data.ext4 /tmp/tree.squashfs /mnt/share/dl/ && ls -la /mnt/share/dl/data.ext4 /mnt/share/dl/tree.squashfs

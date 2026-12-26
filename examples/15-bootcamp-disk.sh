#!/bin/sh
# 15 Build the BOOTCAMP disk: whole-disk ext4 with a busybox shell, the
#    Alpine base layout, /tmp as a real directory ON the disk (root / and
#    /tmp both live in the image), and a /sbin/init that runs one script
#    per boot (the disk one-run contract). Driven by --guide disk-build.
# prep:   python3 scripts/sandbox.py --fetch-apk e2fsprogs alpine-baselayout busybox
#         mkdir -p share/dl
#         qemu-img create -f qcow2 share/dl/bootcamp.qcow2 512M
# run:    python3 scripts/sandbox.py --run-script examples/15-bootcamp-disk.sh --attach share/dl/bootcamp.qcow2 --timeout 300
# expect: exit_code 0, "bootcamp disk ready"; sidecar share/dl/bootcamp.qcow2.json exists.
sbx-apk add e2fsprogs > /tmp/apk.log 2>&1 || { cat /tmp/apk.log >&2; exit 1; }
[ -b /dev/vda ] || { echo "no /dev/vda -- pass --attach <home>/share/dl/bootcamp.qcow2" >&2; exit 2; }
sbx-chroot mkfs.ext4 -q -F -L bootcamp /dev/vda
mount -t ext4 /dev/vda /mnt/disk
SBX_ROOT=/mnt/disk sbx-apk add alpine-baselayout busybox > /tmp/apk2.log 2>&1 || { cat /tmp/apk2.log >&2; exit 1; }
rm -f /mnt/disk/sbin/init          # busybox's trigger left a symlink there; replace it
cat > /mnt/disk/sbin/init <<'I'
#!/bin/sh
export PATH=/bin:/sbin:/usr/bin:/usr/sbin
mount -t proc proc /proc 2>/dev/null
mount -t sysfs sysfs /sys 2>/dev/null
mount -t devtmpfs devtmpfs /dev 2>/dev/null
# The boot initramfs mounts the 9p share inside the new root already; the
# fallback only matters if it warned instead.
mount -t 9p -o trans=virtio,version=9p2000.L share /mnt/share 2>/dev/null
if grep -q -w ONERUN_DEBUG=1 /proc/cmdline 2>/dev/null; then
    echo "bootcamp: ONERUN_DEBUG=1 -- console shell" >&2
    exec setsid sh -c 'exec sh </dev/console >/dev/console 2>&1'
fi
# The disk one-run contract: run the single script in /mnt/share/tmp.
count=0
script=""
for candidate in /mnt/share/tmp/*.sh; do
    script="$candidate"
    count=$((count + 1))
done
if [ "$count" -eq 1 ] && [ -f "$script" ]; then
    # 9p mapped-xattr often drops the execute bit, so copy onto the disk
    # and chmod before running (same pattern as the ramdisk one-run init).
    cp "$script" /tmp/.onerun-script
    chmod 755 /tmp/.onerun-script
    status=0
    /tmp/.onerun-script </dev/null || status=$?
    sync
    poweroff -f
    exit "$status"
fi
echo "bootcamp: no one-run script in /mnt/share/tmp -- console shell" >&2
exec setsid sh -c 'exec sh </dev/console >/dev/console 2>&1'
I
chmod 755 /mnt/disk/sbin/init
[ -d /mnt/disk/tmp ] || mkdir -p /mnt/disk/tmp    # /tmp lives ON the disk
umount /mnt/disk
# Tell sandbox.py how to boot it (whole-disk ext4, our init):
printf '{"kind": "custom", "root": "/dev/vda", "init": "/sbin/init"}\n' > /mnt/share/dl/bootcamp.qcow2.json
echo "bootcamp disk ready: share/dl/bootcamp.qcow2 (+ .json sidecar)"

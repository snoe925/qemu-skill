#!/bin/sh
# 09 Build a BOOTABLE Alpine disk from inside the sandbox: ext4 on /dev/vda,
#    Alpine busybox userland installed with apk into the disk (SBX_ROOT
#    points sbx-apk at another root), a custom /sbin/init, and the metadata
#    file sandbox.py needs to boot it afterwards.
# prep:   python3 scripts/sandbox.py --fetch-apk e2fsprogs alpine-baselayout busybox
#         qemu-img create -f qcow2 share/dl/alpine.qcow2 512M
# run:    python3 scripts/sandbox.py --run-script examples/09-bootable-disk.sh --attach share/dl/alpine.qcow2 --timeout 300
# then:   python3 scripts/sandbox.py --disk share/dl/alpine.qcow2 --shell     (interactive; Ctrl-] to quit)
# expect: exit_code 0, "disk ready"; the --shell boot shows the banner from /sbin/init.
sbx-apk add e2fsprogs > /tmp/apk.log 2>&1 || { cat /tmp/apk.log >&2; exit 1; }
[ -b /dev/vda ] || { echo "no /dev/vda -- pass --attach IMAGE" >&2; exit 2; }
sbx-chroot mkfs.ext4 -q -F -L alpine /dev/vda
mount -t ext4 /dev/vda /mnt/disk
SBX_ROOT=/mnt/disk sbx-apk add alpine-baselayout busybox > /tmp/apk2.log 2>&1 || { cat /tmp/apk2.log >&2; exit 1; }
tail -1 /tmp/apk2.log
rm -f /mnt/disk/sbin/init            # busybox installed a symlink there; replace it
cat > /mnt/disk/sbin/init <<'I'
#!/bin/sh
mount -t proc proc /proc; mount -t sysfs sysfs /sys; mount -t devtmpfs devtmpfs /dev
echo; echo "=== Alpine disk built by the sandbox: $(busybox | head -1 | cut -d" " -f1-2) on $(uname -m) ==="
echo "type 'poweroff -f' or press Ctrl-] to leave"
exec setsid sh -c 'exec sh </dev/console >/dev/console 2>&1'
I
chmod 755 /mnt/disk/sbin/init
umount /mnt/disk
# Tell sandbox.py how to boot it (whole-disk ext4, our init):
printf '{"kind": "custom", "root": "/dev/vda", "init": "/sbin/init"}\n' > /mnt/share/dl/alpine.qcow2.json
echo "disk ready: share/dl/alpine.qcow2 (+ .json). Boot: python3 scripts/sandbox.py --disk share/dl/alpine.qcow2 --shell"

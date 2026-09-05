# The guest environment

What a task script sees when it runs, what tools it has, what to avoid.

## Filesystem layout

| Path | What | Notes |
|---|---|---|
| `/` | rootfs (ramfs) from the initramfs | Writable, lives in RAM, discarded at poweroff. |
| `/bin` | ~245 toybox applets as symlinks to `/bin/toybox`, plus `sbx-apk`, `sbx-chroot` | `PATH=/bin:/sbin:/usr/bin:/usr/sbin`. |
| `/task` | the script being run | Direct-exec'd by `/init`. |
| `/tmp` | scratch | Also visible inside `sbx-chroot` at `/tmp`. Counts against RAM. |
| `/mnt/share` | host `<home>/share` via 9p (`trans=virtio, 9p2000.L`) | Read/write. Missing with `--no-9p`. |
| `/mnt/share/tmp` | **task cwd** (== host `<home>/share/tmp`) | With `--no-9p` the cwd is `/tmp`. |
| `/mnt/share/rootfs` | persistent Alpine root | Created by the first `sbx-apk add`. |
| `/mnt/share/{apk,dl,wheels,modules}` | what the host `--fetch*` commands produced | See [fetch-workflow.md](fetch-workflow.md). |
| `/mnt/disk` | empty mount point for your convenience | e.g. `mount -t ext4 /dev/vda /mnt/disk`. |
| `/dev/vda` | the `--attach` image | Block device, `virtio_blk`. Absent otherwise. |
| `/dev/vport0p1..3` | the task's own stdout/stderr/control channels | Do not open them yourself; `/init` already wired fds 1 and 2. |
| `/lib/modules/local/*.ko` | virtio_blk, 9p stack, ext4 | Already loaded by `/init` when shipped. |
| `/proc`, `/sys`, `/dev` | mounted | devtmpfs, no udev/mdev: no `/dev/stdin`, `/dev/fd`. |

Process context: PID 1 is `/init` (toybox sh), the task is its child. Runs
as root. `stdin` is `/dev/null`. Hostname is empty. The clock is set from the
host RTC (UTC).

## Resources

- CPU: 1 vCPU (`grep -c ^processor /proc/cpuinfo`). `nproc` in this toybox
  build reports nonsense (59); do not trust it.
- RAM: `--memory`, default 256 MB (~214 MB usable). The ramfs root and `/tmp`
  consume RAM; large installs into `<home>/share/rootfs` do not (that is 9p).
  Use `--memory 512` for gcc or anything that builds.
- Time: `--timeout`, default 300 s for the whole boot+run.
- Disk: none unless `--attach`. `<home>/share` is as large as the host filesystem.

## The toolset: toybox

The launcher userland is a single static toybox binary (`toybox-aarch64`,
~840 KB). The applet list in this build:

```
[ acpi arch ascii base32 base64 basename bash blkdiscard blkid blockdev bunzip2 bzcat cal cat
chattr chgrp chmod chown chroot chrt chvt cksum clear cmp comm count cp cpio crc32 cut date dd
deallocvt devmem df dirname dmesg dnsdomainname dos2unix du echo egrep eject env expand factor
fallocate false fgrep file find flock fmt fold free freeramdisk fsfreeze fstype fsync ftpget
ftpput getconf getopt gpiodetect gpiofind gpioget gpioinfo gpioset grep groups gunzip halt hd
head help hexedit host hostname httpd hwclock i2cdetect i2cdump i2cget i2cset i2ctransfer iconv
id ifconfig inotifyd insmod install ionice iorenice iotop kill killall killall5 link linux32 ln
logger login logname losetup ls lsattr lsmod lspci lsusb makedevs mcookie md5sum memeater
microcom mix mkdir mkfifo mknod mkpasswd mkswap mktemp modinfo mount mountpoint mv nbd-client
nbd-server nc netcat netstat nice nl nohup nologin nproc nsenter od oneit openvt partprobe paste
patch pgrep pidof ping ping6 pivot_root pkill pmap poweroff printenv printf prlimit ps pwd pwdx
pwgen readahead readelf readlink realpath reboot renice reset rev rfkill rm rmdir rmmod route
rtcwake sed seq setfattr setsid sh sha1sum sha224sum sha256sum sha384sum sha3sum sha512sum shred
shuf sleep sntp sort split stat strings su swapoff swapon switch_root sync sysctl tac tail tar
taskset tee test time timeout top touch toysh true truncate ts tsort tty tunctl uclampset ulimit
umount uname unicode uniq unix2dos unlink unshare uptime usleep uudecode uuencode uuidgen vconfig
vmstat w watch watchdog wc wget which who whoami xargs xxd yes zcat
```

**Not present:** `awk`, `tr`, `expr`, `gzip` (only `gunzip`/`zcat`),
`mkfs.*`, `python`, any compiler. `bash` is a symlink to toybox sh, not GNU
bash. Everything missing is one `sbx-apk add` away (busybox brings awk/tr/
expr/gzip; `e2fsprogs` brings mkfs.ext4; etc.).

## toybox sh: the pitfalls, with evidence

The task runs under toybox `sh`. It is adequate for a few lines of glue and
genuinely dangerous for logic. Each of these was hit while writing the
examples:

| Symptom | Cause | Fix |
|---|---|---|
| Task crashes / hangs when it runs `sh helper.sh` | toybox sh cannot fork a child `sh` (also `sh -c`) | `chmod +x helper.sh && ./helper.sh` -- the kernel honours `#!/bin/sh`. |
| `set: bad -e`, `set: bad --` | `set -e`, `set -u`, `set --` unsupported | Check `$?` / `\|\| exit 1` explicitly, or move the logic to busybox ash (below). |
| **Run times out** after `cmd \| grep ...` although cmd is fast | **a pipeline hangs the shell when a command in it exits non-zero** (`cat /missing \| cat` never returns; `apk add ... \| grep error` hung when apk failed) | Never pipe something that may fail: `cmd > /tmp/out 2>&1; rc=$?; grep x /tmp/out`. Pipelines of always-succeeding commands (`printf ... \| wc -l`) are fine. |
| `sh: awk: No such file`, `tr` | not in this build | `sed 's/  */ /g'`, `cut`, `sort`, `$(( ))`; or run inside `sbx-chroot` where busybox has them. |
| `bg=[]` | `$!` is empty | Do not try to `kill $!`; background jobs are abandoned when the guest powers off. |
| `sort: /dev/stdin: No such file` | no `/dev/stdin`, `/dev/fd` without udev | `echo "$var" \| sort`, or heredocs on the command itself. |
| `nproc` says 59 | toybox nproc bug | `grep -c ^processor /proc/cpuinfo` |
| insmod logs `unknown parameter ')arch64-unknown-linux' ignored` in console.log | toybox insmod passes garbage as module parameters | Harmless; ignore. |

### The escape hatch: busybox ash via `sbx-chroot`

After `sbx-apk add busybox` (which every `--fetch-apk` provides), the rootfs
has a correct POSIX shell. Pattern:

```sh
cat > /tmp/real.sh <<'S'
set -eu
people="alice 30
bob 25"
echo "$people" | awk '{ s += $2 } END { print "avg", s/NR }'
false | true                     # pipelines with failures are fine here
exit 3
S
sbx-chroot sh /tmp/real.sh
rc=$?; echo "inner rc=$rc"; exit $rc
```

`/tmp` is bound into the chroot, so the heredoc file is visible at the same
path. The inner exit status propagates through `sbx-chroot`. Rule of thumb
from the skill: more than ten lines of logic -> `sbx-chroot sh`.

Why not ship busybox instead of toybox as the launcher? It would remove this
whole table. The project chose toybox for the disk bootstrap and shells; the
task ramdisk reuses that machinery. Switching the task ramdisk alone to
`busybox-static` (downloadable with `--fetch-apk`, ~1 MB) is roughly a
40-line change in `create_oneshot_initramfs`/`create_oneshot_init_script`
and is the recommended next step if these pitfalls keep costing time.

## Attached disks

`--attach IMAGE` exposes a raw (`.img`, `.raw`, anything not `.qcow2`) or
qcow2 image as `/dev/vda`. The kernel modules for virtio_blk and ext4 are
loaded even with `--no-9p`.

Typical uses:

- **Scratch space that survives boots** -- format once, mount every run:
  ```sh
  mount -t ext4 /dev/vda /mnt/disk 2>/dev/null || {
      sbx-chroot mkfs.ext4 -q -L scratch /dev/vda; mount -t ext4 /dev/vda /mnt/disk; }
  ```
  (`mkfs.ext4` comes from `e2fsprogs`; toybox has none.) Verified: a counter
  file went 1 -> 2 across two boots.
- **Building a disk image** for something else to boot (below).
- Reading an image the host produced (`qemu-img convert` from vmdk etc.).

Only one disk can be attached per run. The image must exist; `sandbox.py`
does not create it (`qemu-img create -f qcow2 share/dl/x.qcow2 1G`).

## Building bootable disks

A task can build an Alpine disk that `sandbox.py` boots afterwards. Verified
recipe (`examples/09-bootable-disk.sh`):

```sh
sbx-apk add e2fsprogs > /tmp/apk.log 2>&1 || { cat /tmp/apk.log >&2; exit 1; }
sbx-chroot mkfs.ext4 -q -F -L alpine /dev/vda
mount -t ext4 /dev/vda /mnt/disk
SBX_ROOT=/mnt/disk sbx-apk add alpine-baselayout busybox > /tmp/apk2.log 2>&1
rm -f /mnt/disk/sbin/init          # busybox's trigger left "init -> /bin/busybox" there
cat > /mnt/disk/sbin/init <<'I'
#!/bin/sh
mount -t proc proc /proc; mount -t sysfs sysfs /sys; mount -t devtmpfs devtmpfs /dev
echo "=== Alpine disk built by the sandbox: $(busybox | head -1 | cut -d" " -f1-2) ==="
exec setsid sh -c 'exec sh </dev/console >/dev/console 2>&1'
I
chmod 755 /mnt/disk/sbin/init
umount /mnt/disk
printf '{"kind": "custom", "root": "/dev/vda", "init": "/sbin/init"}\n' > /mnt/share/dl/alpine.qcow2.json
```

Then on the host: `python3 scripts/sandbox.py --disk share/dl/alpine.qcow2 --shell`.

Pitfalls found while making this work:

- `cat > /mnt/disk/sbin/init` when that path is a symlink to `/bin/busybox`
  follows the **absolute** symlink in the *ramdisk's* namespace and writes
  to `/bin/busybox` on the ramdisk. Always `rm -f` first.
- `/etc/alpine-release` is in the `alpine-release` package, not
  `alpine-baselayout`; fetch it if you want the version string.
- Whole-disk ext4 (no partition table) is what the root-mount initramfs
  expects when the sidecar says `"root": "/dev/vda"`. Partitioned images use
  `/dev/vda2` etc.

### How the disk-boot path finds and runs your init

`--disk` boots via the *root-mount initramfs* (`create_root_mount_init_script`):
load modules, wait for the block device, `mount -t ext4`, mount the 9p share
inside the new root, then `switch_root`. Two details matter for disks you
build:

1. toybox `switch_root` `access()`-checks the exec target relative to the
   new root **before** switching. Alpine's `/bin/sh` is a symlink to the
   absolute path `/bin/busybox`, which does not resolve from the initramfs,
   so the naive `switch_root /newroot /bin/sh /sbin/init` failed with
   `switch_root: bad init` and a kernel panic. The initramfs now reads the
   symlink and execs the multiplexer directly:
   `switch_root /newroot /bin/busybox sh /sbin/init`.
2. If `/sbin/init` is a **binary** (e.g. you keep busybox `init` and write an
   `/etc/inittab`), it is exec'd directly; scripts (`#!` first bytes) are run
   through the root's `/bin/sh` because toybox switch_root cannot exec
   shebang scripts itself.

## Networking inside the guest

There is no NIC, but the TCP/IP stack is present. Loopback works after
`ifconfig lo 127.0.0.1 netmask 255.0.0.0 up`, so servers can be tested
against themselves (toybox `httpd` behind `netcat -L`, `wget` as the client
-- see `examples/11-http-loopback.sh`). Anything outside `127.0.0.0/8`
fails with "network unreachable".

## What a well-behaved task script looks like

```sh
#!/bin/sh
# 1. make sure tools exist (fail loudly with the host command that fixes it)
sbx-apk add python3 > /tmp/apk.log 2>&1 || { cat /tmp/apk.log >&2; exit 1; }
# 2. write inputs / helper scripts to /tmp (shared into the chroot)
cat > /tmp/prog.py <<'PY'
print("hello")
PY
# 3. do the real work under a real shell / interpreter
sbx-chroot python3 /tmp/prog.py
# 4. leave results where the host can see them, and exit with a verdict
cp /tmp/result.json /mnt/share/tmp/ 2>/dev/null
exit $?
```

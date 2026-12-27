---
name: qemu-vm
description: Run shell scripts, programs and builds inside an isolated QEMU aarch64 Linux VM via scripts/sandbox.py (no network in the guest, one boot per run, host fetches packages/files into the VM home directory for it). Use when the user asks to run, test, build or execute something in the QEMU sandbox / VM / guest / Alpine / toybox, mentions sandbox.py, wants isolated aarch64 or Linux execution from macOS or ARM64 Linux, or wants to install Alpine packages (apk), Python/uv, gcc, or build disk images, or wants step-by-step guidance for the bootable-disk + C compiler workflow (--guide, bootcamp disk). Keywords qemu vm, qemu-vm, sandbox.py, --run-script, -c, --fetch-apk, sbx-apk, ramdisk, attach disk, --guide, bootcamp, KVM, HVF.
---

# QEMU VM (pedantic runs)

An aarch64 Linux VM booted fresh for every task: Alpine "virt" kernel, toybox
ramdisk userland, **no network**, a host directory visible at `/mnt/share`.
The guest powers off when the task exits. Kernel/boot logs never mix with
program output: the task's stdout, stderr and exit code come back on their
own channels; the console is saved to a file for debugging.

**Mental model:** the host has the network, the guest has the CPU.
Fetch on the host into the VM home -> run in the guest -> fetch more -> run
again. Anything installed into `<home>/share/rootfs` persists across boots.

## Locating the script and its files

The script lives at `<skill-dir>/scripts/sandbox.py` (this directory).
Run it from anywhere -- all state (VM home) defaults to `~/.qemu-vm`:

- `--home DIR` or `QEMU_VM_HOME=DIR` chooses another VM home (per-project
  isolation, throwaway test homes, etc.).
- VM home layout: `share/` (the guest's `/mnt/share`), `tmp/runs/` (per-run
  logs; `tmp/runs/last` -> newest), `Image`, `toybox-aarch64`, disks.
- The task's host-visible cwd is `<home>/share/tmp`.
- `console_log` in the JSON is an absolute path -- no need to track the home.
- The VM home is created on first run; `--preflight` is the check that the
  environment (QEMU, kernel, toybox) is ready. Its `"accel"` field is the
  accelerator the next boot will use: `hvf` on Apple Silicon, `kvm` on
  ARM64 Linux when `/dev/kvm` is readable and writable, otherwise `tcg`.

## The one workflow

1. Write the task as a shell script file (anywhere, e.g. `/tmp/task.sh`).
2. Run it and parse the single JSON object on stdout:
   ```
   python3 <skill-dir>/scripts/sandbox.py --run-script /tmp/task.sh --timeout 120
   {"stdout": "...", "stderr": "...", "exit_code": 0, "console_log": "/home/you/.qemu-vm/tmp/runs/<id>/console.log"}
   ```
3. Report what the guest actually printed. Never guess or paraphrase output
   you did not see.

Quick one-liners: `python3 <skill-dir>/scripts/sandbox.py -c "uname -a"` prints raw stdout/stderr
and mirrors the exit code (add `--json` for the dict, `--no-9p` when the
share is not needed: fastest boot).

Boots take ~1 s with HVF or KVM; TCG software emulation is slower.
Installs of big packages take 10-30 s the first time (then cached).

## What is in the guest

| Where | What |
|---|---|
| `/bin` | ~245 toybox tools (sed, grep, sort, cut, wc, find, tar, gzip, wget, httpd, netcat, insmod, mount, chroot, ...). **No awk, tr, expr.** |
| `/mnt/share` | host `<home>/share` (read/write). Task cwd is `/mnt/share/tmp` (= `<home>/share/tmp` on the host). |
| `/mnt/share/rootfs` | persistent Alpine root, filled by `sbx-apk`; enter it with `sbx-chroot`. |
| `/mnt/share/apk`, `/mnt/share/dl`, `/mnt/share/wheels`, `/mnt/share/modules` | what the host `--fetch*` commands put there. |
| `/dev/vda` | only with `--attach IMAGE`: a raw/qcow2 disk for the task to format/use. |
| `/tmp` | ramdisk scratch, shared into `sbx-chroot`. RAM is 256 MB by default (`--memory 512` for gcc etc.). |

Two helpers are baked in for the common paths:

- `sbx-apk add PKG...` -- install Alpine packages into `/mnt/share/rootfs`
  from the offline repo (`sbx-apk info`, `sbx-apk del PKG` also work).
  `SBX_ROOT=/some/dir sbx-apk add ...` installs into another root.
- `sbx-chroot CMD...` -- run CMD inside the rootfs with /proc, /sys, /dev,
  /tmp and /mnt/share mounted inside; `sbx-chroot sh FILE` runs a script
  under busybox ash. No args = interactive-less `/bin/sh` (use with `-c`).

## Host-side fetch commands (run these when the guest lacks something)

| Need in guest | Host command (prints JSON) | Then in guest |
|---|---|---|
| Alpine package(s) | `python3 scripts/sandbox.py --fetch-apk python3 gcc musl-dev` | `sbx-apk add python3 gcc musl-dev` |
| Any URL | `python3 scripts/sandbox.py --fetch https://.../file.tar.gz` | `/mnt/share/dl/file.tar.gz` |
| PyPI wheels | `python3 scripts/sandbox.py --fetch-pypi rich pygments` | `uv pip install --offline --no-index --find-links /mnt/share/wheels rich` |
| Kernel modules | `python3 scripts/sandbox.py --fetch-modules loop squashfs overlay` | `insmod /mnt/share/modules/loop.ko` |
| A disk | `qemu-img create -f qcow2 <home>/share/dl/x.qcow2 1G` | `--attach <home>/share/dl/x.qcow2` -> `/dev/vda` |

`--fetch-apk` resolves the dependency closure from the Alpine index and
downloads `apk.static`; everything is cached, re-running is cheap.
`--fetch-pypi` does **not** resolve deps: read `requires` in its output and
fetch those too. If a guest run says `sh: X: No such file or directory`, the
fix is a host fetch, not a retry.

## Toybox sh pitfalls (the launcher shell) -- and the fix for each

The task script runs under toybox `sh`. It is fine for glue, wrong for logic:

| Never do this in the task script | Do this instead |
|---|---|
| `sh helper.sh` (crashes toybox sh) | `chmod +x helper.sh && ./helper.sh` |
| `set -e`, `set --` (unsupported) | check `$?` / `\|\| exit 1` explicitly, or write the logic for busybox: `sbx-chroot sh /tmp/real.sh` |
| `cmd_that_may_fail \| grep x` (**hangs** if the left side exits non-zero) | `cmd > /tmp/out 2>&1; rc=$?; grep x /tmp/out` |
| `awk`, `tr`, `expr` | `sed`, `cut`, `sort`, `$(( ))`; or use them inside `sbx-chroot` (busybox has them) |
| assume `nproc`, `$!`, `/dev/stdin` | `grep -c ^processor /proc/cpuinfo`; background jobs just get abandoned (guest powers off); pipe via `echo "$var" \|` |

Rule of thumb: **if the script is more than ten lines, put the real work in
a file and run it with `sbx-chroot sh /tmp/real.sh`** (after `sbx-apk add
busybox`, which the host `--fetch-apk` always includes). Busybox ash is a
correct POSIX shell; its exit status propagates.

## Reading results

- `exit_code >= 0` -- the task's own status. Non-zero is the task's verdict,
  not a harness problem; `stderr` has its diagnostics.
- `exit_code == -1` -- the harness failed: `stderr` ends with `sandbox: ...`
  (timed out / guest did not report / kernel missing) and the last 40 console
  lines are printed to stderr. Partial `stdout` is still delivered. Read
  `console_log` (or `<home>/tmp/runs/last/console.log`) before retrying. On a
  timeout raise `--timeout` once; if it times out again, report, don't loop.
- Every run keeps `<home>/tmp/runs/<stamp>-<pid>/` (last 10; `<home>/tmp/runs/last`):
  `task.sh`, `console.log`, `qemu.log`, `stdout`, `stderr`, `control`.
- `-v` dumps the full console log to stderr. `--dry-run` prints the QEMU
  command without booting.

## Examples (full runnable versions in `examples/`; each file header has prep/run/expect; 15-18 are the bootcamp-disk series behind `--guide`)

### 1. Inspect the guest (`examples/01-hello-system.sh`, `--no-9p`)
```sh
echo "kernel:  $(uname -sr)"; echo "arch: $(uname -m)"
echo "cpus:    $(grep -c ^processor /proc/cpuinfo)"
echo "memory:  $(free -m | sed -n 2p | sed 's/  */ /g' | cut -d' ' -f2) MB total"
grep -v -e cgroup -e devpts /proc/mounts | cut -d' ' -f1-3
```
-> `Linux 6.18.48-0-virt`, `aarch64`, 1 cpu, ~214 MB, rootfs/proc/sysfs/devtmpfs.

### 2. Files in, files out via the share (`02-share-files.sh`)
Host: `printf 'banana\napple\ncherry\napple\n' > <home>/share/tmp/input.txt`
```sh
[ -f input.txt ] || { echo "input.txt missing in <home>/share/tmp" >&2; exit 2; }
sort -u input.txt > result.txt          # cwd is /mnt/share/tmp == <home>/share/tmp
echo "$(wc -l < result.txt) unique words"
```
-> `3 unique words`; host now has `<home>/share/tmp/result.txt`.

### 3. A test runner with a real verdict (`03-test-runner.sh`)
```sh
fails=0
check() { if [ "$2" = "$3" ]; then echo "PASS $1"; else echo "FAIL $1"; echo "  $1: expected [$2] got [$3]" >&2; fails=$((fails+1)); fi; }
check "arithmetic" "42"  "$((6 * 7))"
check "pipes"      "3"   "$(printf 'x\ny\nz\n' | wc -l | sed 's/ //g')"
check "deliberate" "1"   "2"
echo "$fails failure(s)"; exit "$fails"
```
-> `exit_code: 1`, stdout `PASS/PASS/FAIL`, stderr explains the failure.

### 4. Helper scripts the safe way (`04-helper-scripts.sh`)
```sh
cat > /tmp/helper <<'H'
#!/bin/sh
echo "helper: args=$# first=$1"
H
chmod +x /tmp/helper
/tmp/helper alpha beta          # RIGHT: direct exec
# sh /tmp/helper alpha beta     # WRONG: crashes toybox sh
```

### 5. Install Python from Alpine and run a program (`05-python.sh`)
Host once: `python3 scripts/sandbox.py --fetch-apk python3`
```sh
sbx-apk add python3 > /tmp/apk.log 2>&1 || { cat /tmp/apk.log >&2; exit 1; }
cat > /tmp/prog.py <<'PY'
import json, platform, sqlite3
db = sqlite3.connect(":memory:"); db.execute("create table t(n)")
db.executemany("insert into t values (?)", [(i,) for i in range(10)])
print(json.dumps({"python": platform.python_version(), "sum": db.execute("select sum(n) from t").fetchone()[0]}))
PY
sbx-chroot python3 /tmp/prog.py
```
-> `{"python": "3.14.7", "sum": 45}`. Second run: no install, just output.

### 6. uv venv + offline wheels (`06-uv-offline.sh`)
Host: `--fetch-apk uv python3` and `--fetch-pypi rich markdown-it-py pygments mdurl`
(rich's `requires` listed the other three).
```sh
sbx-apk add uv python3 > /tmp/apk.log 2>&1 || { cat /tmp/apk.log >&2; exit 1; }
cat > /tmp/uv.sh <<'S'
set -e
cd /tmp && rm -rf venv
uv venv -q --python /usr/bin/python3 venv
uv pip install -q --python venv/bin/python --offline --no-index --find-links /mnt/share/wheels rich
venv/bin/python -c 'from rich import print; print("[bold green]rich works offline[/]")'
S
sbx-chroot sh /tmp/uv.sh
```

### 7. Real shell logic under busybox ash (`07-busybox-sh.sh`)
```sh
cat > /tmp/real.sh <<'S'
set -eu
people="alice 30
bob 25"
echo "$people" | awk '{ s += $2 } END { print "avg", s/NR }'
false | true; echo "failing pipelines are fine here"
exit 3
S
sbx-chroot sh /tmp/real.sh; rc=$?; echo "inner rc=$rc"; exit $rc
```
-> `avg 27.5`, `exit_code: 3` (propagated).

### 8. Scratch disk that persists between boots (`08-scratch-disk.sh`)
Host: `--fetch-apk e2fsprogs`; `qemu-img create -f qcow2 <home>/share/dl/scratch.qcow2 256M`;
run with `--attach <home>/share/dl/scratch.qcow2`, twice.
```sh
sbx-apk add e2fsprogs > /tmp/apk.log 2>&1 || { cat /tmp/apk.log >&2; exit 1; }
[ -b /dev/vda ] || { echo "no /dev/vda -- pass --attach <home>/share/dl/<name>.qcow2" >&2; exit 2; }
mount -t ext4 /dev/vda /mnt/disk 2>/dev/null || { sbx-chroot mkfs.ext4 -q -L scratch /dev/vda; mount -t ext4 /dev/vda /mnt/disk; }
n=$(cat /mnt/disk/boots 2>/dev/null || echo 0); n=$((n+1)); echo "$n" > /mnt/disk/boots
echo "boots=$n"; umount /mnt/disk
```
-> `boots=1` then `boots=2`.

### 9. Build a bootable Alpine disk, then boot it (`09-bootable-disk.sh`)
Host: `--fetch-apk e2fsprogs alpine-baselayout busybox`; `qemu-img create -f qcow2 <home>/share/dl/alpine.qcow2 512M`
```sh
sbx-apk add e2fsprogs > /tmp/apk.log 2>&1 || { cat /tmp/apk.log >&2; exit 1; }
sbx-chroot mkfs.ext4 -q -F -L alpine /dev/vda && mount -t ext4 /dev/vda /mnt/disk
SBX_ROOT=/mnt/disk sbx-apk add alpine-baselayout busybox > /tmp/apk2.log 2>&1 || { cat /tmp/apk2.log >&2; exit 1; }
rm -f /mnt/disk/sbin/init          # busybox left a symlink there
cat > /mnt/disk/sbin/init <<'I'
#!/bin/sh
mount -t proc proc /proc; mount -t sysfs sysfs /sys; mount -t devtmpfs devtmpfs /dev
echo "=== Alpine disk built by the sandbox: $(busybox | head -1 | cut -d" " -f1-2) ==="
exec setsid sh -c 'exec sh </dev/console >/dev/console 2>&1'
I
chmod 755 /mnt/disk/sbin/init; umount /mnt/disk
printf '{"kind": "custom", "root": "/dev/vda", "init": "/sbin/init"}\n' > /mnt/share/dl/alpine.qcow2.json
```
Then (interactive, only if the user wants it): `python3 scripts/sandbox.py --disk <home>/share/dl/alpine.qcow2 --shell`
prints `=== Alpine disk built by the sandbox: BusyBox v1.37.0 ===`. Ctrl-] exits.

### 10. Loop devices and squashfs (`10-loop-and-squashfs.sh`)
Host: `--fetch-modules loop squashfs`; `--fetch-apk e2fsprogs squashfs-tools`
```sh
sbx-apk add e2fsprogs squashfs-tools > /tmp/apk.log 2>&1 || { cat /tmp/apk.log >&2; exit 1; }
insmod /mnt/share/modules/loop.ko && insmod /mnt/share/modules/squashfs.ko
dd if=/dev/zero of=/tmp/data.ext4 bs=1M count=16 2>/dev/null && sbx-chroot mkfs.ext4 -q -F /tmp/data.ext4
mkdir -p /mnt/loop && mount -o loop /tmp/data.ext4 /mnt/loop && echo hi > /mnt/loop/a && umount /mnt/loop
mkdir -p /tmp/tree && echo "hello squash" > /tmp/tree/readme.txt
sbx-chroot mksquashfs /tmp/tree /tmp/tree.squashfs -quiet -no-progress
mkdir -p /mnt/sq && mount -t squashfs -o loop /tmp/tree.squashfs /mnt/sq && cat /mnt/sq/readme.txt && umount /mnt/sq
cp /tmp/data.ext4 /tmp/tree.squashfs /mnt/share/dl/      # images now on the host
```

### 11. Networking without a network (`11-http-loopback.sh`, `--no-9p`)
```sh
ifconfig lo 127.0.0.1 netmask 255.0.0.0 up
mkdir -p /tmp/www && echo "served by toybox httpd" > /tmp/www/index.html
netcat -p 8080 -s 127.0.0.1 -L httpd /tmp/www 2>/dev/null &
sleep 1
wget -O - http://127.0.0.1:8080/index.html 2>/dev/null
exit 0      # no need to kill the server: the guest powers off after the task
```
-> `served by toybox httpd`. Loopback works; the outside world does not.

### 12. Fetch any URL on the host, verify/process in the guest (`12-fetch-and-verify.sh`)
Host: `python3 scripts/sandbox.py --fetch https://dl-cdn.alpinelinux.org/alpine/latest-stable/releases/aarch64/latest-releases.yaml`
```sh
f=/mnt/share/dl/latest-releases.yaml
[ -f "$f" ] || { echo "$f missing -- run the --fetch on the host" >&2; exit 2; }
echo "sha256: $(sha256sum "$f" | cut -d' ' -f1)"
grep -E '^\s*title:' "$f" | sed 's/.*title: */  /' | sort -u
```

### 13. Compile and run C (`13-compile-c.sh`, `--timeout 300 --memory 512`)
Host: `--fetch-apk gcc musl-dev` (~70 MB once)
```sh
sbx-apk add gcc musl-dev > /tmp/apk.log 2>&1 || { tail -3 /tmp/apk.log >&2; exit 1; }
cat > /tmp/fact.c <<'C'
#include <stdio.h>
int main(void){ unsigned long long f=1; for(int i=1;i<=20;i++) f*=i; printf("20! = %llu\n", f); return 0; }
C
sbx-chroot sh -c 'cd /tmp && gcc -O2 -Wall -Werror -static fact.c -o fact && ./fact'
```
-> `20! = 2432902008176640000`.

### 14. Telling failures apart (`14-debug-a-failure.sh`)
```sh
cat /nonexistent > /tmp/out 2>&1; echo "(a) cat rc=$? -> $(cat /tmp/out)" >&2
python3 --version > /tmp/out 2>&1; echo "(c) python3 rc=$? -> $(cat /tmp/out)" >&2
exit 4
```
-> `exit_code: 4` (a: the task's verdict). `rc=127 ... No such file` (c: fetch it
on the host with `--fetch-apk python3`, then `sbx-apk add python3`).
`python3 scripts/sandbox.py -c "echo partial; sleep 60" --no-9p --timeout 5` shows (b):
`exit_code: -1`, `stdout: "partial\n"`, console tail on stderr.

## Guided mode for small models (--guide)

For a small model, do not load this whole file: ask the script for one step
at a time. `--guide` prints a single step -- its GOAL, one concrete RUN
command (absolute paths, nothing to substitute, and `--home` for the
active VM home), what to EXPECT, the IF/THEN branches for failures, and a
NEXT line naming the following call. It boots nothing.

```
python3 scripts/sandbox.py --guide             # the step list
python3 scripts/sandbox.py --guide start       # the choice: quick C compile, or full disk
python3 scripts/sandbox.py --guide disk-build  # one step, one command
```

The `disk-*` steps build and exercise a bootable qemu disk (busybox shell
on the disk, gcc installed into the disk, `/` and `/tmp` on the disk, hello
world compiled while booted from it) via `examples/15`-`18`. The whole
workflow can be driven from `--guide` calls alone.

## Setup (only when missing -- say what you are doing)

- `python3 scripts/sandbox.py --preflight` -- JSON environment report; run once per session.
  `"accel"` is `hvf`, `kvm`, or `tcg`. ARM64 Linux uses KVM automatically
  when `/dev/kvm` is readable and writable by the current user.
- `python3 scripts/sandbox.py --download-kernel` -- Alpine linux-virt apk (~40 MB) -> `<home>/Image` + modules.
- `python3 scripts/sandbox.py --download-toybox` -- static toybox -> `<home>/toybox-aarch64`.
- Task runs never download anything themselves; a missing piece gives
  `exit_code: -1` with a `sandbox: ... (run --download-...)` hint.

## Strict rules

- The guest has **no network**; only `<home>/share` and the script content reach it.
- One script per run; keep `<home>/share/tmp` tidy; leave `<home>/share/rootfs`,
  `<home>/share/apk`, `<home>/share/wheels` alone (they are the caches).
- Never use `--install`, `--shell`, `--ramdisk-shell`, `--snapshot`, or
  `--bootstrap-disk` unless the user asks (interactive / repo-changing).
- Never delete or overwrite disks, `<home>/Image`, or the VM home caches.
- The task's stdin is `/dev/null`; interactive programs are not supported yet.

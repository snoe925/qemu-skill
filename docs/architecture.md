# Architecture of a task run

This document explains what happens between `python3 scripts/sandbox.py -c "echo hi"`
and `hi` appearing on your terminal, and why it is built that way.

## The problem this design solves

The first version of the sandbox let the guest program share the kernel's
serial console (`ttyAMA0`). The only way to see program output was to relay
the entire serial stream, so every run printed ~180 lines of kernel boot log
around a single `hello`, and the host-side status chatter was interleaved
with it. Worse, output was not machine-separable: there was no reliable way
to tell program stdout from stderr or from a kernel warning that happened to
fire at the same time.

The fix is to give the program its own devices and treat the console as a
log file.

## Components

```
host                                   guest (QEMU -M virt, aarch64; HVF, KVM, or TCG)
─────────────────────────────────      ──────────────────────────────────────────
tmp/runs/<id>/
  initramfs.cpio.gz  ───────────────►  toybox rootfs, /init, /task, /bin/sbx-*
  console.log        ◄──── -serial ──  ttyAMA0: kernel printk + /init messages
  stdout             ◄─ virtserialport  "sandbox.stdout"   ◄── /task's fd 1
  stderr             ◄─ virtserialport  "sandbox.stderr"   ◄── /task's fd 2
  control            ◄─ virtserialport  "sandbox.control"  ◄── /init: start / exit=N
  qemu.log           ◄── QEMU's own stderr
./share              ◄──── 9p ───────►  /mnt/share (task cwd = /mnt/share/tmp)
image.qcow2 (opt.)   ◄─ virtio-blk ──►  /dev/vda (--attach)
```

### The task ramdisk (`create_oneshot_initramfs`)

Every run builds a fresh cpio.gz (~540 KB with modules) from pure Python --
no external `cpio` tool. It contains:

- `bin/toybox` (static aarch64 multicall binary) and a handful of bootstrap
  symlinks (`sh`, `mount`, `insmod`, `basename`, ...).
- `/init`: the shim described below.
- `/task`: the user's script, normalized to have a `#!/bin/sh` line and a
  trailing newline. For `-c CMD`, the command text *is* the script body.
  Baking the script in (instead of passing it on the kernel command line, as
  the old `-c` did) removes every quoting problem and the 4 KB cmdline limit.
- `/bin/sbx-apk`, `/bin/sbx-chroot`: guest helpers (see
  [fetch-workflow.md](fetch-workflow.md)).
- `/lib/modules/local/*.ko`: `virtio_blk`, `netfs`, `9pnet`, `9pnet_virtio`,
  `9p`, `crc16`, `mbcache`, `jbd2`, `ext4`, decompressed from the cached
  Alpine kernel apk. Included whenever the 9p share **or** `--attach` is in
  use; omitted with `--no-9p` and no attach (smallest, fastest boot).

Why toybox: it is one static binary, boots in milliseconds, and the project
already used it for the disk bootstrap. Its shell has real problems, which
are documented in [guest-environment.md](guest-environment.md); the
recommended pattern for non-trivial logic is to run busybox ash inside the
persistent rootfs via `sbx-chroot`.

### `/init` (`create_oneshot_init_script`)

Runs as PID 1. In order:

1. `for a in $(/bin/toybox); do ln -s toybox /bin/$a; done` -- expose all
   ~245 applets by name. Sub-millisecond.
2. Mount `/proc`, `/sys`, `/dev` (devtmpfs). Create `/tmp`, `/mnt/share`,
   `/mnt/disk`.
3. `insmod` the modules in dependency order (if shipped); mount the 9p share
   at `/mnt/share` (if enabled). A failed share mount is reported on the
   console and the task still runs.
4. **Discover the channels by name.** For each
   `/sys/class/virtio-ports/vportNpM/name`, match `sandbox.stdout`,
   `sandbox.stderr`, `sandbox.control` and remember `/dev/vportNpM`. Name
   lookup instead of hard-coded `vport0p1` keeps this correct if the set of
   virtio devices ever changes (the N is a global virtio device index). If
   any channel is missing, log to console and power off -- the host will
   report "guest did not report an exit code".
5. `cd /mnt/share/tmp` if the share is mounted, else `/tmp`.
6. `echo start > $ctl`, then `/task </dev/null >$out 2>$err || status=$?`.
   `/task` is *direct-exec'd*, never `sh /task`, because toybox sh crashes
   when it forks a child `sh` (see pitfalls).
7. `echo exit=$status > $ctl`, `sync`, `poweroff -f`.

Everything `/init` itself prints goes to fd 1/2 = `/dev/console` = the
console log. Nothing it prints can ever land in the task's stdout/stderr.

### The channels: why virtio-serial

Three options were considered for getting program output out:

| Option | Verdict |
|---|---|
| In-band markers on the console | Rejected: kernel `printk` can interleave mid-line; a program could emit the markers; needs `quiet` which kills the debug value of the log. |
| `pci-serial-2x` (16550 UARTs, `/dev/ttyS0-1`) | Works (driver built in) but they are ttys: `onlcr` turns `\n` into `\r\n`, byte-at-a-time emulation is slow for bulk output. |
| `virtio-serial-pci` + `virtserialport` | Chosen. `CONFIG_VIRTIO_CONSOLE=y` in the Alpine virt kernel, so no module. Ports are raw character devices (no line discipline), bulk-efficient, named, and the guest blocks (never drops) if the host side is not yet connected. |

Host side each port is a `-chardev file` today. QEMU's file chardev writes
through with no buffering and truncates on open, so the files are complete
and exact when QEMU exits. Ports are `nr=1,2,3` on bus `vser0.0`.

The kernel console is `-serial file:console.log`. Kernel `loglevel` is left
at the default 7 on purpose: the log is for debugging, so it should be
complete.

### The control channel protocol

Plain text, one event per line, written by `/init`:

```
start
exit=<n>
```

The host takes the **last** `exit=` line. Having a dedicated control channel
(rather than parsing the exit code out of the console log) means a kernel
message can never corrupt it, and it is the natural place for future events
(`ready`, heartbeats, a request for stdin) without touching stdout/stderr.

### Kernel command line

```
HOST=aarch64 console=ttyAMA0 rdinit=/init panic=1
```

`panic=1` plus QEMU's `-no-reboot` turns a kernel panic (including "attempted
to kill init" if `/init` ever exits) into a prompt QEMU exit instead of a hang
until the harness timeout. The host then reports `exit_code -1, guest did not
report an exit code (QEMU exited 0)` and points at the console log where the
panic is.

## Host side

### `prepare_task_run` / `run_task_in_ramdisk` (`sandbox.py`)

1. Validate: kernel present, toybox present, modules present (when needed),
   `--attach` file exists. **Never downloads.** Missing pieces return
   `exit_code -1` with a `sandbox: ... (run --download-...)` hint; downloads
   are explicit user-visible steps.
2. `new_run_dir()`: create `tmp/runs/<YYYYmmdd-HHMMSS>-<pid>/`, repoint the
   `tmp/runs/last` symlink, delete all but the 10 newest run directories.
3. Write `task.sh` (for the human) and build `initramfs.cpio.gz`.
4. Build the QEMU command (`build_qemu_command(ramdisk_task=True, ...)`).
5. `Popen` QEMU with stdin `/dev/null`, stdout+stderr to `qemu.log`; wait
   with `--timeout`. On timeout: SIGTERM, 5 s grace, SIGKILL.
6. Read `stdout`, `stderr`, `control`. Decide `exit_code`:
   - timed out -> `-1`, `sandbox: guest timed out after Ns`
   - `exit=N` found -> `N`
   - otherwise -> `-1`, `sandbox: guest did not report an exit code (QEMU exited R)`

   On `-1` the reason is appended to the `stderr` field followed by
   `; see <console_log>`. Partial stdout is always returned.

Result dict: `{"stdout", "stderr", "exit_code", "console_log"}`.

### Per-run directory

```
tmp/runs/20260902-083407-45876/
├── task.sh              the exact script that ran (post-normalization)
├── initramfs.cpio.gz    the ramdisk that booted
├── console.log          ttyAMA0: kernel + /init (+ sbx-* helper) messages
├── qemu.log             QEMU's own stdout/stderr (e.g. "terminating on signal 15")
├── stdout               task fd 1, raw bytes
├── stderr               task fd 2, raw bytes
└── control              "start\nexit=0\n"
tmp/runs/last -> 20260902-083407-45876
```

A run costs ~600 KB (mostly the initramfs); 10 are kept.

### What the CLI shows

- `-c`: task stdout to stdout, task stderr to stderr, exit code mirrored
  (`-1` becomes `1`). Nothing else.
- `--run-script` (or `-c --json`): exactly one JSON object on stdout.
- Console log: never, unless `-v` (full log to stderr after the run) or the
  harness failed (last 40 lines of `qemu.log` and `console.log` to stderr).
  Non-zero task exit codes are the task's verdict, not a failure, and do not
  trigger the dump.

## Performance

- `-c "echo hi" --no-9p`: ~1.1 s wall with HVF or KVM (QEMU start, boot,
  run, poweroff). TCG is slower.
- With the 9p share: ~1.3 s with hardware acceleration.
- First `sbx-apk add python3` (18 packages, 72 MB unpacked onto 9p): ~15 s;
  later runs skip it (apk sees them installed).
- `gcc musl-dev` install: ~30 s once; compiling a small file afterwards: ~2 s.

Acceleration is chosen automatically:

- Apple Silicon: HVF (`-accel hvf -cpu host`) on the default `virt` machine.
- ARM64 Linux, when `/dev/kvm` is readable and writable by the current
  user: KVM (`-accel kvm -cpu host`) with `-M virt,gic-version=host` so
  the guest GIC matches the host (GICv3 on machines such as NVIDIA DGX
  Spark).
- Otherwise: TCG software emulation with `-cpu cortex-a57`.

`--preflight` reports the choice in `"accel"` (`hvf`, `kvm`, or `tcg`)
and the QEMU flags in `"accel_args"`.

## The interactive hook ("Part II")

Nothing in the guest needs to change to support interactive programs. The
`stdout` channel's chardev is a `file` today; making it
`-chardev socket,...,server=on,wait=on` and relaying the host terminal to
that socket gives bidirectional stdin/stdout for the task, with the kernel
console still safely in its file. `wait=on` makes QEMU pause until the relay
connects, so no early output is lost. The control channel is where a
`stdin-wanted`/`ready` handshake would go. `run_task_in_ramdisk` would need a
relay thread instead of reading files after exit.

## Other boot modes (unchanged by the task design)

The task ramdisk is one of several modes; the others still use the original
serial-socket relay because they are interactive by nature:

- **Default / `--shell`**: boot `sandbox.qcow2` (or `--disk FILE`) via the
  *root-mount initramfs*, which loads ext4/virtio modules, mounts the disk,
  and `switch_root`s into the disk's init. `--shell` sets `ONERUN_DEBUG=1` so
  the bootstrapped toybox init drops to a shell.
- **`--ramdisk-shell`**: toybox shell in a plain initramfs.
- **`--bootstrap-disk`**, **`--install`**: create/patch disk images.

See [guest-environment.md](guest-environment.md#booting-disks-you-built) for
how disks built by a task fit into this path.

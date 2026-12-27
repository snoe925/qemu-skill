# Troubleshooting

## First: which of the three things failed?

| Signal | Meaning | What to do |
|---|---|---|
| `exit_code` 1-255, `stderr` has the program's own message | **The task failed.** The sandbox worked perfectly. | Read stderr, fix the script. Do not look at the console log; it will not help. |
| `exit_code` -1, `stderr` ends `sandbox: ...; see tmp/runs/<id>/console.log`, 40 console lines printed | **The harness failed**: timeout, guest never reported, kernel panic, missing kernel/toybox/modules, bad `--attach` path. | Read the reason, then the console log. |
| `sh: X: No such file or directory` (rc 127) in stderr | **A tool is missing** in the guest. | Fetch it on the host (`--fetch-apk X`), install in the task (`sbx-apk add X`), run through `sbx-chroot`. Retrying without fetching cannot succeed. |

## Harness failure reasons and their usual causes

### `sandbox: guest timed out after Ns`

QEMU was still running when `--timeout` expired. Partial `stdout` is
returned; use it to see how far the task got.

1. **toybox sh pipeline hang** -- by far the most common. A pipeline whose
   left-hand command exited non-zero never returns (`cat /missing | grep
   x`, `apk add ... | grep error`). The console log shows nothing after
   `Run /init as init process`, because the task is simply stuck. Rewrite
   with a temp file: `cmd > /tmp/out 2>&1; grep x /tmp/out`.
2. The task genuinely needs longer (first `sbx-apk add gcc`, big compiles).
   Raise `--timeout` **once**. If it times out again, report; do not loop.
3. A server or `sleep` left in the foreground. Background it (`&`) and let
   the task exit; the guest powers off regardless of leftover processes.
4. Waiting on stdin. Task stdin is `/dev/null`; anything interactive
   (`read`, `less`, `python` REPL) must be avoided or given input.

### `sandbox: guest did not report an exit code (QEMU exited R)`

QEMU exited but the control channel has no `exit=` line.

- Kernel panic: look for `Kernel panic - not syncing` in `console.log`. With
  `panic=1 -no-reboot` this is fast (~1 s) rather than a timeout. Common
  cause: `/init` died (`Attempted to kill init`) -- e.g. a task did
  `kill -9 1` or `exec`'d away. `switch_root: bad init` here means a disk
  boot, not a task run.
- The task called `poweroff -f` or `reboot` itself. Don't; just `exit N`.
- `sandbox: task channels missing (...)` in console.log: the virtio-serial
  ports were not found. Should not happen with the stock kernel; would
  indicate a QEMU without `virtio-serial-pci` or a kernel without
  `CONFIG_VIRTIO_CONSOLE`.
- QEMU failed to start at all (`qemu.log` has the reason: bad image path,
  HVF or KVM unavailable, port already in use). `--preflight` shows the
  accelerator that will be used (`hvf`, `kvm`, or `tcg`). On ARM64 Linux
  the sandbox selects KVM only when `/dev/kvm` is readable and writable;
  otherwise it falls back to TCG. If KVM is selected but QEMU still
  fails, check that the user can open `/dev/kvm` (often membership in
  the `kvm` group) and read `qemu.log`.

### `sandbox: kernel not found` / `toybox not found` / `guest modules unavailable`

Run the corresponding setup command: `--download-kernel` (also provides the
modules), `--download-toybox`. Task runs never download implicitly.

### `sandbox: --attach disk not found: X`

Create it first: `qemu-img create -f qcow2 X 1G`.

## Reading the logs

```
tmp/runs/last/
├── task.sh        what actually ran (after #! normalization)
├── console.log    kernel + /init + sbx-* helper messages
├── qemu.log       QEMU's own messages
├── stdout, stderr the task's streams, raw
└── control        "start" then "exit=N" -- if "exit=" is absent the task never finished
```

Useful greps in `console.log`:

| Pattern | Means |
|---|---|
| `Run /init as init process` | kernel finished booting; everything after is userspace |
| `sandbox: 9p share mount failed` | `/mnt/share` is not there; `--no-9p`? host `./share` missing? |
| `sandbox: task channels missing` | see above |
| `Kernel panic` | see above |
| `switch_root: bad init` | disk boot: the disk's init or its `/bin/sh` is not exec-able from the initramfs (see [guest-environment.md](guest-environment.md#how-the-disk-boot-path-finds-and-runs-your-init)) |
| `unknown parameter ')arch64-unknown-linux' ignored` | toybox insmod noise; harmless |

`-v` prints both logs to stderr after any run; `--dry-run` prints the QEMU
command line so you can check devices, memory and paths without booting.

## Common task-level mistakes

| You wrote | What happens | Write instead |
|---|---|---|
| `sh /tmp/helper.sh` | toybox sh crash / hang | `chmod +x /tmp/helper.sh; /tmp/helper.sh` |
| `set -e` at the top of the task | `set: bad -e`, script continues | put logic in `/tmp/real.sh` and `sbx-chroot sh /tmp/real.sh` |
| `sbx-apk add gcc \| tail -1` | hangs if apk fails | `sbx-apk add gcc > /tmp/l 2>&1 \|\| { cat /tmp/l >&2; exit 1; }; tail -1 /tmp/l` |
| `sbx-chroot gcc` before `sbx-apk add gcc` | `sh: gcc: not found` (rc 127) | fetch on host, `sbx-apk add`, then use |
| `sbx-chroot python3 /mnt/share/tmp/x.py` after writing x.py to the host's `share/tmp` | works -- but note the task cwd is `/mnt/share/tmp`, so `python3 x.py` fails inside the chroot (chroot cwd is `/`) | use absolute paths inside `sbx-chroot`, or `sbx-chroot sh -c 'cd /mnt/share/tmp && python3 x.py'` |
| `cat > /mnt/disk/sbin/init` on a fresh Alpine disk | writes through the absolute symlink into the ramdisk | `rm -f` the symlink first |
| `--fetch-pypi rich` then `uv pip install rich` | `No solution found`: deps not fetched | read `requires`, fetch those too |
| `uv python install 3.12` | needs network | use Alpine `python3` as the interpreter |
| Expecting `awk`/`tr` | not in toybox | `sed`/`cut`, or inside `sbx-chroot` |
| `kill $!` | `$!` is empty | let the guest power off |

## Host-side problems

- **`--fetch-apk` reports `missing: [...]`**: no package in main/community
  provides that name for aarch64 -- typo, or a testing-only package. Check
  <https://pkgs.alpinelinux.org>.
- **apk in the guest says `package mentioned in index not found`**: the
  resolver missed something apk wants. Re-run `--fetch-apk` with the package
  apk named (it will be fetched directly), and please note the case: the
  resolver already handles `so:`/`cmd:` providers (all of them), `install_if`
  packages and constraints; a new kind of dependency would need adding to
  `resolve_apk_closure`.
- **APKINDEX stale vs. CDN moved on**: Alpine's `latest-stable` rolls; a
  package version in a day-old index may have been replaced (404 on
  download). `--refresh-index` fixes it.
- **`qemu-img: Could not create ... No such file or directory`**: create the
  parent directory (`share/dl/`) first; `--fetch` creates it, `qemu-img`
  does not.
- **Two runs at once**: safe. Each run has its own `tmp/runs/<id>` and no
  shared sockets. Two runs installing into the same `./share/rootfs`
  simultaneously are not safe (apk database).

## Known bugs in the guest toolchain (upstream, worked around)

| Component | Bug | Workaround in place |
|---|---|---|
| toybox sh | hangs when any pipeline command exits non-zero | documented; examples use temp files |
| toybox sh | crashes forking a child `sh` | `/init` direct-execs `/task`; docs say chmod +x |
| toybox sh | no `set -e/-u/--`, `$!` empty | `sbx-chroot sh` for logic |
| toybox chroot | re-dispatches applet names (`sh`, `env`, ...) to toybox instead of the new root's binaries | `sbx-chroot` trampolines through `/bin/busybox sh -c 'exec "$@"'` |
| toybox switch_root | cannot exec shebang scripts; `access()` check fails through absolute symlinks | root-mount initramfs execs the multiplexer binary as `sh` (or the binary init directly) |
| toybox insmod | passes garbage module parameters | harmless kernel warning |
| toybox nproc | wrong count | use `/proc/cpuinfo` |

## Things fixed along the way (for the changelog)

- Boot logs no longer share the program's console; program output is on
  virtio-serial channels, the console is a file.
- `-c` no longer passes the command on the kernel cmdline (quoting bugs,
  length limit); it is baked into the ramdisk like `--run-script`.
- `--run-script` no longer requires `sandbox.qcow2`; both task modes use the
  ramdisk.
- `--ramdisk-shell` raised `KeyError: 'disk'` (pre-existing; the disk block
  was only skipped for `-c`). Fixed.
- `SKILL.md` referred to a non-existent `src/sandbox.py`. Fixed.
- Disk boots of Alpine-style roots (`/bin/sh -> /bin/busybox`) panicked with
  `switch_root: bad init`. Fixed in the root-mount initramfs; binary inits
  are now supported too.

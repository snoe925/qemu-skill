# CLI reference

`scripts/sandbox.py` runs from any directory; see [README](README.md#path-conventions)
for where its files live (VM home, default `~/.qemu-vm`).

## Task runs (the normal way to use the sandbox)

| Flag | Meaning |
|---|---|
| `-c CMD`, `--oneshot CMD` | Run CMD as the body of a shell script in the task ramdisk. Prints task stdout to stdout, task stderr to stderr, mirrors the exit code. |
| `--run-script FILE` | Run the script file. Always prints one JSON object (below). The file is baked into the ramdisk; it does not need to live under `./share`. |
| `--json` | With `-c`: print the JSON object instead of raw output. |
| `--no-9p` | Do not expose `./share`; also skips the 9p/ext4 modules. Fastest boot. Task cwd becomes `/tmp`. |
| `--attach IMAGE` | Attach a raw or qcow2 image (by extension) as `/dev/vda`. Loads the virtio_blk/ext4 modules even with `--no-9p`. Create images with `qemu-img create -f qcow2 FILE 1G`. |
| `--memory MB` | Guest RAM, default 256. Use 512 for gcc/large installs; the ramdisk `/tmp` lives in RAM. |
| `--timeout SEC` | Wall-clock limit for the whole run, default 300. On expiry QEMU is terminated and `exit_code` is `-1`. |
| `-v`, `--verbose` | After the run, dump `qemu.log` and `console.log` to stderr. |
| `--dry-run` | Build the run directory and initramfs, print the QEMU command, do not boot. |
| `--toybox FILE` | Use a specific toybox binary for the ramdisk. |

### JSON result

```json
{"stdout": "hello\n", "stderr": "", "exit_code": 0,
 "console_log": "/home/you/.qemu-vm/tmp/runs/20260902-083407-45876/console.log"}
```

- `stdout`, `stderr`: the task's streams, decoded as UTF-8 with replacement.
- `exit_code`: the task's exit status (0-255), or `-1` when the harness
  failed. On `-1`, `stderr` ends with a line of the form
  `sandbox: <reason>; see <home>/tmp/runs/<id>/console.log` (`console_log` is absolute).
- `console_log`: path to the kernel/init log for this run.

### Process exit code

| Situation | `exit_code` in JSON | Process exit |
|---|---|---|
| task exited N | N | N (clamped 0-255) |
| timeout, guest died, kernel/toybox missing, bad `--attach` | -1 | 1 |
| `--dry-run` | n/a | 0 |

### What appears on stderr besides the task's stderr

Only when the harness failed (`exit_code -1`), or with `-v`: the last 40
lines (or all, with `-v`) of `qemu.log` and `console.log`, each preceded by a
`--- path ---` header. A task exiting non-zero is its verdict, not a harness
failure, and prints nothing extra.

## Host-side fetch commands

The guest has no network. These download into `./share` so the guest can use
the results offline. Each prints a JSON report on stdout and exits 0 only if
everything succeeded. They can be combined in one invocation.

| Flag | Destination | Notes |
|---|---|---|
| `--fetch URL [URL...]` | `./share/dl/<basename>` | Skips files that already exist (`"status": "cached"`). |
| `--fetch-apk PKG [PKG...]` | `./share/apk/{main,community}/aarch64/*.apk`, `./share/apk/apk.static` | Downloads the APKINDEX for both repos (refreshed after 24 h or with `--refresh-index`), resolves the full dependency closure, always includes `busybox`. See [fetch-workflow.md](fetch-workflow.md). |
| `--fetch-pypi PKG[==VER] [...]` | `./share/wheels/*.whl` | Uses the PyPI JSON API; picks `py3-none-any` or a `musllinux` aarch64 wheel for `cp314`. Does **not** resolve dependencies; reports `requires`. |
| `--fetch-modules MOD [MOD...]` | `./share/modules/<mod>.ko` | Extracts from the cached kernel apk in `./tmp`. Requires `--download-kernel` to have run. |
| `--refresh-index` | | With `--fetch-apk`: re-download APKINDEX. |

Example output of `--fetch-apk python3`:

```json
{"fetch_apk": {"ok": true, "requested": ["python3"],
  "packages": ["python3-3.14.7-r1", "busybox-1.37.0-r31", "libssl3-3.5.8-r0", "..."],
  "downloaded": ["..."], "cached": ["..."], "missing": [], "errors": [],
  "download_bytes": 24700000, "apk_static": "share/apk/apk.static (cached)",
  "repo_dir": "share/apk", "guest_usage": "sbx-apk add python3"}}
```

`guest_usage` is always present: it is the literal line to put in the task.

## Setup and downloads

| Flag | Meaning |
|---|---|
| `--preflight` | JSON report: QEMU path/version, kernel, toybox, disk, cached modules, and the accelerator (`accel`: `hvf`, `kvm`, or `tcg`; `accel_args`: the QEMU flags). `ok` is false only if QEMU itself is missing. |
| `--download-kernel` | Fetch the Alpine `linux-virt` apk (~40 MB) into `./tmp`, unwrap the zboot image to `./Image`, extract the 9p/ext4/virtio modules to `./tmp/9p-modules/`. Never overwrites. |
| `--kernel-apk URL` | Override the apk URL for `--download-kernel`. |
| `--download-toybox` | Fetch the prebuilt static aarch64 toybox to `./toybox-aarch64`. Never overwrites. |

Task runs never trigger these implicitly. A missing piece yields
`exit_code -1` with a `sandbox: ... (run --download-...)` hint.

## Guided steps (--guide)

Documentation as a tool call for small models: each call prints one step and
boots nothing. Every step states its GOAL, one concrete RUN command (paths
already resolved against the VM home and the skill directory), what to
EXPECT, the IF/THEN branches for failures, and a NEXT line naming the
following call. The steps are also plain text in `sandbox.py`
(`guide_steps`), so they can never drift further than one file.

| Flag | Meaning |
|---|---|
| `--guide [STEP]` | No STEP: print the step list. A STEP id (`start`, `preflight`, `fetch`, `gcc-quick`, `disk-create`, `disk-build`, `disk-verify`, `disk-gcc`, `disk-hello`, `done`, `troubleshoot`): print that step. Exit 0; unknown step prints the list and exits 2. Mutually exclusive with every other mode, including `--fetch*` and the download flags. Printed commands include `--home`. |

The `disk-*` steps walk through `examples/15`-`18`: mkdir of `share/dl`
then an empty qcow2, a whole-disk ext4 with busybox shell + `/tmp` on the
disk + a one-run init, a first boot that verifies `/` and `/tmp` share the
disk filesystem, gcc unpacked into the image, and a hello-world compile
booted from the disk. Every printed `sandbox.py` command includes `--home`
for the active VM home. Choice A (`gcc-quick`) runs example 13 (20!
factorial).

## Interactive and disk modes

These use the original serial-console relay: the whole console (boot log
included) goes to your terminal, and stdin is forwarded when it is a TTY.
Ctrl-] detaches and powers the guest off.

| Flag | Meaning |
|---|---|
| (no mode flag) | Disk one-run: boot `--disk` (default `sandbox.qcow2`), run the single `./share/tmp/*.sh`, power off. |
| `--shell` | Boot the disk with `ONERUN_DEBUG=1`: the bootstrapped init drops to `/bin/sh` on the console. Works with any disk whose init honours the flag, or whose init is itself a shell. |
| `--disk FILE` | Which disk image to boot. A sidecar `FILE.json` (`{"root": "/dev/vda", "init": "/sbin/init"}`) tells the root-mount initramfs where the root filesystem and init are; defaults are `/dev/vda2` and `/sbin/init`. |
| `--ramdisk-shell` | Toybox shell in a plain initramfs, no disk. |
| `--bootstrap-disk` | Create `sandbox.qcow2` from scratch (ext4, toybox, one-run init). Refuses to overwrite. |
| `--install` | Patch a user-provided systemd rootfs image with one-run units. Takes a `preinstall-*` snapshot first. Mutates the disk. |
| `--snapshot NAME` | Create a qcow2 snapshot before booting a disk. |
| `--nographic` | Console on the terminal via QEMU `-nographic` instead of the socket relay. |
| `--qmp-socket PATH`, `--serial-socket PATH` | Override the UNIX socket paths (default `./tmp/qmp-<pid>-<time>.sock` etc.). |

## Mutual exclusion

`--run-script`, `-c`, `--preflight`, `--install`, `--bootstrap-disk`,
`--ramdisk-shell`, `--shell`, and `--guide` are mutually exclusive.
`--guide` also rejects `--fetch`, `--fetch-apk`, `--fetch-pypi`,
`--fetch-modules`, `--download-kernel`, `--download-toybox`, `--attach`,
`--json`, `--verbose`, `--no-9p`, `--dry-run`, and `--snapshot` (it
prints a step and would otherwise skip those modes). `--json`,
`--verbose`, `--attach`, `--no-9p` are only valid with `-c`/`--run-script`.
`--snapshot` is rejected with ramdisk modes.

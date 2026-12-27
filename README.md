# qemu-skill

Run shell scripts, programs and builds inside an isolated QEMU aarch64 Linux
VM — one fresh boot per task, no network in the guest, program output kept
separate from kernel logs. The host downloads what the guest needs
(Alpine packages, Python wheels, kernel modules, files) and the guest
consumes it offline.

This repo **is** the `qemu-vm` agent skill (for OpenCode, Claude Code, and
anything else that reads Agent Skills): `SKILL.md` at the top level,
`scripts/` with the implementation, `examples/` with task scripts (15-18
are the bootcamp-disk series behind `--guide`), `docs/` with the full
documentation.

> Naming note: "sandbox" here means an isolated playground, not a security
> boundary. The guest is unprivileged-user-code isolation via QEMU, not a
> hardened security sandbox.

## Requirements

- **Host:** macOS on Apple Silicon (HVF acceleration) or Linux on ARM64
  (KVM when `/dev/kvm` is readable and writable by the current user,
  otherwise TCG software emulation); Python 3 (standard library only —
  no pip packages); QEMU with `qemu-system-aarch64`; `qemu-img` for the
  disk examples. `--preflight` reports the chosen accelerator in
  `"accel"` (`hvf`, `kvm`, or `tcg`).
- **Guest needs nothing** — kernel, toybox and modules are fetched by
  `--download-kernel` / `--download-toybox` into the VM home.
- About 1 GB free for a fully-loaded VM home (Python + gcc caches); the
  minimum (kernel + toybox + busybox) is ~50 MB.

## Install

Clone this repo **as a directory named `qemu-vm`** inside the skills
directory of your tool. The directory name must match the skill name.

```sh
# OpenCode (global)
git clone https://github.com/snoe925/qemu-skill.git ~/.config/opencode/skills/qemu-vm

# OpenCode (this project only)
git clone https://github.com/snoe925/qemu-skill.git .opencode/skills/qemu-vm

# Claude Code (global) — same layout
git clone https://github.com/snoe925/qemu-skill.git ~/.claude/skills/qemu-vm
```

No build step, no dependencies. Update with `git pull` in that directory.
Remove the directory to uninstall (your VM homes live outside it, see below).

First run (downloads the ~40 MB kernel and the toybox binary):

```sh
~/.config/opencode/skills/qemu-vm/scripts/sandbox.py --preflight
~/.config/opencode/skills/qemu-vm/scripts/sandbox.py --download-kernel
~/.config/opencode/skills/qemu-vm/scripts/sandbox.py --download-toybox
~/.config/opencode/skills/qemu-vm/scripts/sandbox.py -c "uname -a"
```

## Where files live

The script keeps all of its state in a **VM home**, default `~/.qemu-vm`
(override with `--home DIR` or `QEMU_VM_HOME=DIR`):

```
~/.qemu-vm/
├── share/        the guest's /mnt/share: dl/ apk/ wheels/ modules/ rootfs/ tmp/
├── tmp/runs/     per-run logs (tmp/runs/last -> newest); last 10 kept
├── Image         the Alpine virt kernel
├── toybox-aarch64
└── *.qcow2       disk images you create/attach
```

Input file arguments (`--run-script`, `--attach`, `--toybox`, `--disk`) are
resolved against your current directory; `console_log` in the JSON output is
always absolute. The skill directory itself stays clean — only the repo
files live there.

## 30-second tour

```sh
S=~/.config/opencode/skills/qemu-vm/scripts/sandbox.py
python3 $S -c "uname -a && echo done"            # boot, run, print, exit (~1 s)
python3 $S --run-script task.sh --timeout 120    # JSON: {stdout, stderr, exit_code, console_log}

python3 $S --fetch-apk python3                   # host downloads Alpine pkgs
python3 $S -c 'sbx-apk add python3 >/tmp/l 2>&1 && sbx-chroot python3 -c "print(6*7)"'
                                                 # guest installs offline, runs
cat ~/.qemu-vm/tmp/runs/last/console.log        # kernel log, when you need it
```

The pattern is always **fetch on the host → run in the guest → repeat**.
The guest has no network; `./share` (of the VM home) is the courier.

## Repo layout

```
SKILL.md            the qemu-vm skill (what agents load)
scripts/sandbox.py  the whole implementation (stdlib only); --guide prints
                    one workflow step at a time for small models
examples/           runnable task scripts, each header documents prep/run/expect
docs/               full documentation (architecture, CLI, fetch workflow, guest env, troubleshooting)
```

| Example | What it shows |
|---|---|
| `01-hello-system.sh` | inspect the guest (kernel, cpu, mounts) |
| `02-share-files.sh` | files in/out through the share |
| `03-test-runner.sh` | assertions with a real exit-code verdict |
| `04-helper-scripts.sh` | multi-file tasks done safely |
| `05-python.sh` | install Python from Alpine, run a program |
| `06-uv-offline.sh` | uv venv + offline wheels from PyPI |
| `07-busybox-sh.sh` | real shell logic under busybox ash |
| `08-scratch-disk.sh` | attached disk persisting across boots |
| `09-bootable-disk.sh` | build a bootable Alpine disk, then boot it |
| `10-loop-and-squashfs.sh` | loop devices, squashfs images |
| `11-http-loopback.sh` | TCP works on loopback (no outside network) |
| `12-fetch-and-verify.sh` | host fetches a URL, guest verifies/processes |
| `13-compile-c.sh` | compile and run C with gcc |
| `14-debug-a-failure.sh` | telling task, harness and tool failures apart |
| `15-bootcamp-disk.sh` | build the bootcamp disk: shell + baselayout + /tmp on the disk |
| `16-bootcamp-verify.sh` | first boot of the disk; / and /tmp verified on it |
| `17-bootcamp-gcc.sh` | install gcc + musl-dev into the disk |
| `18-bootcamp-hello.sh` | compile hello world while booted from the disk |

Run one from the repo root, e.g.:

```sh
python3 scripts/sandbox.py --run-script examples/01-hello-system.sh --no-9p
```

(most need a `--fetch*` prep step first — see each file's header).

## Docs

- [docs/README.md](docs/README.md) — index and design principles
- [docs/architecture.md](docs/architecture.md) — how a run works (ramdisk, channels, console capture, run dirs)
- [docs/cli.md](docs/cli.md) — every flag, JSON shapes, exit codes
- [docs/fetch-workflow.md](docs/fetch-workflow.md) — host-fetch/guest-consume, the apk resolver, caches
- [docs/guest-environment.md](docs/guest-environment.md) — what a task sees, toybox pitfalls, building boot disks
- [docs/troubleshooting.md](docs/troubleshooting.md) — failure taxonomy, log reading, known bugs

## Contributing

The skill, the examples and the docs must agree with each other and with the
tool. If you change `scripts/sandbox.py` behaviour, update `SKILL.md`,
`examples/` and `docs/` to match — and actually run the examples you touch.
The toybox-sh pitfalls table in `docs/guest-environment.md` is hard-won;
extend it when you find a new one.

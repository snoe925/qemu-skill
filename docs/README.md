# sandbox.py documentation

A pedantic QEMU aarch64 sandbox: one fresh Linux boot per task, no network in
the guest, clean separation between program output and kernel logs, and a
host-side fetch layer so the offline guest can still install Alpine packages,
Python wheels, kernel modules and arbitrary files.

| Document | What it covers |
|---|---|
| [architecture.md](architecture.md) | How a task run works end to end: ramdisk, virtio-serial channels, console capture, run directories, the control protocol, and the hook for interactive runs. |
| [cli.md](cli.md) | Every command-line flag, the JSON shapes each mode prints, exit codes. |
| [fetch-workflow.md](fetch-workflow.md) | The host-fetch / guest-consume cycle: `--fetch`, `--fetch-apk` (dependency resolver details), `--fetch-pypi`, `--fetch-modules`, the persistent rootfs, `sbx-apk`, `sbx-chroot`, caches on disk. |
| [guest-environment.md](guest-environment.md) | What a task sees inside the VM: filesystem layout, the toybox toolset and its pitfalls, memory, attached disks, building bootable disks, the disk-boot path. |
| [troubleshooting.md](troubleshooting.md) | Telling task failures from harness failures, reading `console.log`, known bugs and their workarounds, things that were fixed along the way. |

Related: the agent skill in `SKILL.md` at the repo root is the
condensed, example-driven version of these docs meant for a model to load;
its `examples/` directory holds the task scripts (15-18 are the
bootcamp-disk series driven step by step by `sandbox.py --guide`, the
documentation-as-a-tool-call mode for small models).

## Path conventions

Host paths in these docs (`./share`, `./tmp`, `./Image`, `sandbox.qcow2`)
are relative to the **VM home**, which defaults to `~/.qemu-vm` and can be
changed with `--home DIR` / `QEMU_VM_HOME=DIR`. The script itself
(`scripts/sandbox.py` in this repo) can be invoked from any directory; input
file arguments (`--run-script`, `--attach`, `--toybox`, `--disk`) are
resolved against your current directory, and `console_log` in the JSON is
always an absolute path.

## Thirty-second tour

```sh
python3 scripts/sandbox.py --preflight                 # environment report (JSON), including accel
python3 scripts/sandbox.py -c "uname -a"               # boot, run, print, exit -- ~1 s
python3 scripts/sandbox.py --run-script task.sh        # same, JSON result for tooling

python3 scripts/sandbox.py --fetch-apk python3 gcc musl-dev     # host downloads
python3 scripts/sandbox.py -c 'sbx-apk add python3 >/tmp/l 2>&1 && sbx-chroot python3 -c "print(6*7)"'
                                                        # guest installs offline, runs
cat tmp/runs/last/console.log                  # kernel log of the last run, when needed
```

## Design principles

1. **Pedantic.** One boot per run, script baked into the initramfs, guest
   powers off when done. No state leaks between runs except what the task
   deliberately writes to `./share`.
2. **No network in the guest.** Ever. The host is the network; `./share` is
   the courier.
3. **Program output is sacred.** stdout, stderr and exit code travel on their
   own devices. Kernel and init chatter go to a log file.
4. **Never guess.** The tool reports what the guest printed and where the
   logs are; it does not invent an outcome on timeout or failure.

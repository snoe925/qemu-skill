# The fetch workflow: host downloads, guest consumes

The guest has no network interface at all (`-nic none`). This is a feature:
whatever runs inside cannot phone home, exfiltrate, or pull surprises. It
also means the guest cannot `apk add` or `pip install` on its own.

The solution is a division of labour:

```
host (has network)                        guest (has CPU, no network)
──────────────────────────────────        ─────────────────────────────────────
python3 scripts/sandbox.py --fetch-apk gcc   ──►  ./share/apk/...        (offline repo)
python3 scripts/sandbox.py --fetch-pypi rich ──►  ./share/wheels/...
python3 scripts/sandbox.py --fetch URL       ──►  ./share/dl/...
python3 scripts/sandbox.py --fetch-modules   ──►  ./share/modules/...
                                          │
python3 scripts/sandbox.py --run-script t.sh ──►  sbx-apk add gcc  (installs into ./share/rootfs)
                                          sbx-chroot gcc ...
                                          guest exits
python3 scripts/sandbox.py --fetch-apk more  ──►  ...
python3 scripts/sandbox.py --run-script u.sh ──►  sbx-apk add more; rootfs still has gcc
```

Because `./share/rootfs` lives on the host filesystem (via 9p), installs
persist across boots. The ramdisk is thrown away every run; the rootfs is not.

## `--fetch-apk`: an offline Alpine repository

### What it produces

```
share/apk/
├── apk.static                       static apk-tools 3.x binary, extracted from apk-tools-static
├── main/aarch64/
│   ├── APKINDEX.tar.gz              the real index from dl-cdn.alpinelinux.org (latest-stable)
│   ├── busybox-1.37.0-r31.apk
│   ├── musl-1.2.6-r2.apk
│   └── ...
└── community/aarch64/
    ├── APKINDEX.tar.gz
    └── uv-0.11.19-r0.apk ...
```

This mirrors the CDN layout exactly, so `apk.static --repository
/mnt/share/apk/main` finds `<repo>/aarch64/APKINDEX.tar.gz` the same way it
would online. apk only opens the `.apk` files it decides to install, so a
partial mirror is fine as long as everything apk *wants* is present -- which
is the resolver's job.

### The resolver (`resolve_apk_closure`)

APKINDEX is a text file of records with one-letter keys. The ones used:

| Key | Meaning | Example |
|---|---|---|
| `P` | package name | `python3` |
| `V` | version | `3.14.7-r1` |
| `D` | dependencies | `libssl3>=3.3.0 so:libc.musl-aarch64.so.1 !conflicting-pkg` |
| `p` | provides | `so:libpython3.14.so.1.0=1.0 cmd:python3=3.14.7-r1` |
| `i` | install_if | `python3=3.14.7-r1 pyc` |
| `S` | download size | `10852594` |

Algorithm:

1. Breadth-first over `D:` starting from the requested names (plus `busybox`,
   see below). Version constraints are stripped (`libssl3>=3.3.0` ->
   `libssl3`); with a single index there is only one version anyway.
   `!name` entries are conflicts, skipped.
2. A dependency that is not a package name is looked up in the provides map
   (`so:`, `cmd:`, `pc:`, virtual names). If **several** packages provide it
   (e.g. `so:libisl.so.23` from both `isl25` and `isl26`), **all of them are
   fetched**. Replicating apk's tiebreak is fragile; downloading a spare
   1 MB package is not. apk installs whichever it prefers.
3. `i:` install_if fixpoint: any package whose install_if conditions are all
   satisfied by the chosen set is added (with its deps), repeat until stable.
   This is how apk silently pulls in `ssl_client` (when busybox+libssl3 are
   present) and `python3-pyc`/`pyc`/`python3-pycache-pyc0` (when python3 is).
   Packages already on disk from earlier fetches count toward the conditions,
   mirroring apk's view of the installed world.
4. Download everything not already present; report `missing` (names no
   package provides) and `errors` (download failures).

Both `main` and `community` are indexed; indexes are refreshed when older
than 24 hours or on `--refresh-index`.

### Why `busybox` is always included

`sbx-apk` seeds every fresh rootfs with busybox before running the requested
command, because a rootfs without `/bin/sh` cannot run package triggers or
be entered with `sbx-chroot`. So `--fetch-apk anything` always fetches
`busybox` (and its `musl` dependency) too.

### Sizes that were measured

| Request | Packages | Download | Installed |
|---|---|---|---|
| `busybox` | 2 | 0.9 MB | 1.6 MB |
| `python3` | 19 (+4 install_if) | 24 MB | 72 MB |
| `python3 uv` | 24 | 35 MB | 73 MB |
| `gcc musl-dev` | +18 | 69 MB | 238 MB |
| `e2fsprogs squashfs-tools alpine-baselayout` | small | <5 MB | |

## `sbx-apk`: install offline inside the guest

Baked into the ramdisk at `/bin/sbx-apk`:

```sh
ROOT=${SBX_ROOT:-/mnt/share/rootfs}
APK=/mnt/share/apk/apk.static
# fresh root -> seed busybox with --initdb first
exec "$APK" --root "$ROOT" --arch aarch64 --allow-untrusted --no-cache \
    --repository /mnt/share/apk/main --repository /mnt/share/apk/community "$@"
```

- Any apk subcommand works: `sbx-apk add python3`, `sbx-apk info`,
  `sbx-apk del gcc`, `sbx-apk list --installed`.
- `--allow-untrusted` because the rootfs has no `/etc/apk/keys`. The packages
  came over HTTPS from the official CDN via the host; signature checking is
  skipped in the guest.
- `SBX_ROOT=/mnt/disk sbx-apk add alpine-baselayout busybox` installs into
  a different root -- this is how a task populates a disk image it is
  building.
- Package triggers (e.g. busybox creating its symlinks) run inside the
  target root via chroot, so they use the root's own busybox sh and work.
- Output is verbose (`(1/22) Installing ...`). Redirect it to a file and
  `tail -1` for the `OK: 72 MiB in 22 packages` line; never pipe it (see the
  toybox pipeline hang in [guest-environment.md](guest-environment.md)).

Re-running `sbx-apk add X` when X is installed is fast (apk sees the
database in `$ROOT/lib/apk/db`).

## `sbx-chroot`: run things inside the rootfs

```sh
ROOT=${SBX_ROOT:-/mnt/share/rootfs}
# bind /proc /sys /dev /tmp /mnt/share into $ROOT (idempotent)
exec chroot "$ROOT" /bin/busybox sh -c 'exec "$@"' sbx-chroot "$@"
```

- `sbx-chroot python3 prog.py`, `sbx-chroot gcc ...`, `sbx-chroot sh
  /tmp/real.sh`, `sbx-chroot sh -c '...'`. No arguments -> `/bin/sh`.
- `/tmp` is the ramdisk `/tmp`, bound into the chroot, so a file written by
  the task at `/tmp/x` is `/tmp/x` inside too. `/mnt/share` likewise.
  `/dev` is bound so `/dev/vda` (attached disk) is usable inside for `mkfs`.
- The `busybox sh -c 'exec "$@"'` trampoline exists because toybox's
  `chroot` re-dispatches command names that are toybox applets (`sh`, `env`,
  `cat`, ...) to toybox itself *before* looking at the new root's PATH. Going
  through `/bin/busybox` (not an applet name) guarantees the new root's
  binaries run.
- `SBX_ROOT=/mnt/disk sbx-chroot ...` enters another root.

## `--fetch-pypi`: wheels for uv

PyPI download URLs embed a content hash, so an agent cannot construct them.
`--fetch-pypi PKG[==VER]` queries `https://pypi.org/pypi/PKG/json`, picks a
wheel, and downloads it to `./share/wheels/`:

1. prefer `py3-none-any` / `py2.py3-none-any` (pure Python)
2. else a `musllinux_*_aarch64` wheel tagged `cp314` (Alpine's Python 3.14)
3. else `error: no py3-none-any or musllinux aarch64 wheel` with the list of
   what exists.

Dependencies are **not** resolved; the JSON `requires` field lists them
(markers stripped). Fetch them explicitly:

```
$ python3 scripts/sandbox.py --fetch-pypi rich
  ... "requires": ["markdown-it-py>=2.2.0", "pygments<3.0.0,>=2.13.0"]
$ python3 scripts/sandbox.py --fetch-pypi markdown-it-py pygments
  ... markdown-it-py requires ["mdurl~=0.1"]
$ python3 scripts/sandbox.py --fetch-pypi mdurl
```

In the guest (after `sbx-apk add uv python3`):

```sh
uv venv -q --python /usr/bin/python3 /tmp/venv
uv pip install -q --python /tmp/venv/bin/python --offline --no-index --find-links /mnt/share/wheels rich
```

Note `uv python install` (managed interpreters) cannot work offline; use
Alpine's `python3` package as the interpreter.

## `--fetch-modules`: extra kernel modules

The ramdisk ships only the modules needed for 9p and block devices. The
kernel apk cached in `./tmp` contains ~1000 more. `--fetch-modules loop
squashfs overlay` decompresses the named `.ko.gz` files into
`./share/modules/`. The guest loads them with `insmod
/mnt/share/modules/loop.ko`. Dependencies are not resolved; `loop`,
`squashfs`, `overlay`, `tun`, `virtio_net` have none beyond what is built in.

## `--fetch`: any URL

`--fetch URL...` saves each to `./share/dl/<basename>` and skips existing
files. Use it for tarballs, data files, static binaries. The guest sees
`/mnt/share/dl/`.

## Caches on disk and how to manage them

| Path | Contents | Safe to delete? |
|---|---|---|
| `share/apk/` | offline Alpine repo + `apk.static` | Yes; re-fetch is cheap (cached on CDN side, tens of MB). |
| `share/rootfs/` | the persistent Alpine root | Yes; the next `sbx-apk add` rebuilds it (~1 s for busybox, ~15-30 s for python/gcc). |
| `share/wheels/` | PyPI wheels | Yes. |
| `share/dl/` | fetched files, disk images | Yes, but disk images built by tasks live here too. |
| `share/modules/` | extra `.ko` files | Yes. |
| `tmp/runs/` | last 10 run directories | Automatically pruned. |
| `tmp/*.apk`, `tmp/9p-modules/` | kernel apk cache | Deleting forces `--download-kernel` again. |

Measured after the full example suite: `share/apk` 101 MB, `share/rootfs`
253 MB (gcc dominates), `share/dl` 23 MB (two qcow2 images), `share/wheels`
1.6 MB.

## Why not just give the guest a NIC?

QEMU user-mode networking (`-nic user`) would work technically:
`CONFIG_VIRTIO_NET=m` is in the kernel apk, toybox has `ifconfig`/`route`,
and `apk.static` speaks HTTPS. It was deliberately not done:

- The isolation guarantee is the point of the sandbox. "No network" is easy
  to reason about; "network but only for apk" is not.
- Every download becomes visible and auditable on the host as a file in
  `./share`, with a JSON report of what was fetched.
- Reproducibility: a task that ran once runs again from the same cache.

If a specific workflow ever needs it, the right shape is an explicit
`--net` opt-in flag on task runs, defaulting off, and documented as breaking
the isolation guarantee for that run.

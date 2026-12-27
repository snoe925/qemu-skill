#!/usr/bin/env python3
"""
Run scripts in QEMU pedantically.

One guest boot = one script run. No network in the guest. The ./share
directory is exposed to the guest at /mnt/share via 9p.

Modes
-----

-c CMD / --run-script FILE (task ramdisk -- what the qemu-vm skill uses):
    The script is baked into a toybox cpio.gz initramfs as /task and booted
    with no disk. The kernel console (ttyAMA0) goes to a file; the task's
    stdout/stderr/exit code travel over dedicated virtio-serial channels, so
    program output is never mixed with boot logs. Each run leaves its
    artifacts in ./tmp/runs/<stamp>-<pid>/ (./tmp/runs/last -> newest):
        task.sh  initramfs.cpio.gz  console.log  qemu.log  stdout  stderr  control
    -c prints raw stdout/stderr and mirrors the exit code (--json for the
    dict); --run-script always prints one JSON object
    {"stdout", "stderr", "exit_code", "console_log"}. exit_code -1 means the
    harness failed (timeout, guest never reported); the console tail is then
    shown on stderr. -v dumps the console log on every run.
    --attach IMAGE exposes a raw/qcow2 disk to the task as /dev/vda.
    The ramdisk carries two helpers: `sbx-apk add PKG` installs Alpine
    packages into the persistent ./share/rootfs from the offline repo, and
    `sbx-chroot CMD` runs CMD inside that rootfs (busybox ash, gcc, python3,
    uv, ... whatever was installed).

Host-side fetch helpers (the guest has no network; fetch -> run -> fetch):
    --fetch URL...        -> ./share/dl/<name>
    --fetch-apk PKG...    -> ./share/apk/{main,community}/aarch64/*.apk
                             (dependency closure from APKINDEX) + apk.static
    --fetch-pypi PKG...   -> ./share/wheels/*.whl (pure-Python / musllinux)
    --fetch-modules M...  -> ./share/modules/*.ko from the cached kernel apk

Default (disk one-run, interactive console):
    Boots sandbox.qcow2, runs the single /mnt/share/tmp/*.sh via an init
    script inside the guest, then powers off. The disk can be either a
    bootstrapped toybox rootfs (see --bootstrap-disk, described by
    sandbox.qcow2.json) or a user-provided systemd rootfs (see --install).

--bootstrap-disk:
    Creates sandbox.qcow2 from scratch inside the guest: partitions not
    needed, we mkfs the whole disk, install toybox, the 9p modules, and a
    one-run /sbin/init. Written by pure-Python + toybox + Alpine e2fsprogs,
    no macOS loop mounts involved.

--install:
    For user-provided systemd rootfs images (e.g. ArchLinuxARM): patches
    one-run systemd files into /dev/vda2. Creates an automatic preinstall
    snapshot first.

--ramdisk-shell / --shell / --nographic:
    Interactive escape hatches on the serial console (Ctrl-] detaches and
    powers off).

Bootstrap downloads (never overwrite, cached in ./tmp):
    --download-kernel   Alpine linux-virt apk -> ./Image + 9p modules
    --download-toybox   prebuilt static aarch64 toybox -> ./toybox-aarch64

Example runs
------------

    python scripts/sandbox.py --preflight
    python scripts/sandbox.py --download-kernel
    python scripts/sandbox.py --download-toybox

    # Ad-hoc one-liner: raw stdout/stderr, exit code mirrored
    python scripts/sandbox.py -c "uname -a && echo done"
    python scripts/sandbox.py -c "echo hi" --no-9p          # fastest, no share

    # Headless: run one script file, get JSON
    python scripts/sandbox.py --run-script ./share/tmp/demo.sh

    # Debug a run: full console on stderr, or read the saved log
    python scripts/sandbox.py -c "..." -v
    cat tmp/runs/last/console.log

    # Inspect the QEMU command line without booting
    python scripts/sandbox.py -c "echo hi" --dry-run
"""

import argparse
import gzip
import json
import os
import platform
import re
import select
import shlex
import shutil
import socket
import stat
import subprocess
import sys
import tarfile
import termios
import threading
import time
import tty
import urllib.parse
import urllib.request
import zlib
from pathlib import Path

# Ctrl-] (ASCII 0x1d) is the standard telnet-style escape used to detach
# from the console and request a graceful guest shutdown.
CONSOLE_ESCAPE_BYTE = 0x1D

# Alpine linux-virt apk: single download containing boot/vmlinuz-virt plus
# the matching /lib/modules tree (9p modules must share the kernel's exact
# vermagic, so kernel and modules always come from the same apk).
DEFAULT_ALPINE_BASE_URL = (
    "https://dl-cdn.alpinelinux.org/alpine/latest-stable/main/aarch64/"
)
DEFAULT_KERNEL_APK_PREFIX = "linux-virt-"
DEFAULT_KERNEL_APK_URL = DEFAULT_ALPINE_BASE_URL + "linux-virt-6.18.48-r0.apk"

# The apk carries the kernel as an EFI zboot image ("MZ" ... "zimg" ... gzip
# payload). QEMU's aarch64 -kernel loader wants a raw Image, so we unwrap
# the gzip payload and verify the ARM64 boot header magic before saving.
ZBOOT_IMAGE_TYPE = b"zimg"
GZIP_MAGIC = b"\x1f\x8b\x08"
ARM64_IMAGE_MAGIC = b"ARM\x64"
ARM64_IMAGE_MAGIC_OFFSET = 0x38

# Modules extracted from the apk and baked into every 9p/disk-capable
# initramfs (insmod order matters: dependencies first). The Alpine virt
# kernel builds virtio_blk, ext4 (with jbd2/mbcache/crc16), and the 9p
# stack as modules.
GUEST_MODULE_NAMES = (
    "virtio_blk",
    "netfs",
    "9pnet",
    "9pnet_virtio",
    "9p",
    "crc16",
    "mbcache",
    "jbd2",
    "ext4",
)
NINEP_MODULE_NAMES = GUEST_MODULE_NAMES
MODULE_CACHE_DIR = Path("./tmp/9p-modules")
GUEST_MODULES_DIR = "/lib/modules/local"

# Upstream for a prebuilt static aarch64 toybox binary. Used by every
# initramfs-based mode; auto-fetched into the repo root if missing.
DEFAULT_TOYBOX_URL = "https://landley.net/toybox/downloads/binaries/latest/toybox-aarch64"
DEFAULT_TOYBOX_PATH = Path("./toybox-aarch64")

# Default disk image and its metadata sidecar (written by --bootstrap-disk).
DEFAULT_DISK_PATH = Path("sandbox.qcow2")
DEFAULT_DISK_SIZE = "2G"
DISK_METADATA_SUFFIX = ".json"

# Name of the aarch64 QEMU binary the sandbox drives.
SANDBOX_QEMU_BINARY = "qemu-system-aarch64"

# Ramdisk task runs (-c / --run-script) keep the kernel console and the task's
# own stdio on separate devices so program output is never mixed with boot
# logs. The console (ttyAMA0) is captured to console.log; the task talks over
# three virtio-serial ports that the guest /init locates by name:
#   sandbox.stdout   task stdout (and, later, stdin for interactive runs)
#   sandbox.stderr   task stderr
#   sandbox.control  harness protocol, one line per event ("exit=N")
# virtio_console is built into the Alpine virt kernel, so no modules needed.
TASK_CHANNEL_PREFIX = "sandbox"
TASK_CHANNELS = ("stdout", "stderr", "control")

# Every task run gets its own directory under ./tmp/runs (task.sh, the
# initramfs, console.log, qemu.log, and the channel captures). ./tmp/runs/last
# points at the most recent one; older runs are pruned.
RUNS_DIR = Path("./tmp/runs")
RUNS_KEEP = 10


class QMPClient:
    """Minimal QMP client over a UNIX socket."""

    def __init__(self, socket_path):
        self.socket_path = str(socket_path)
        self.sock = None
        self._recv_buffer = ""
        self._lock = threading.Lock()

    def is_connected(self):
        return self.sock is not None

    def connect(self, timeout=10.0, retry_interval=0.1):
        """Connect and negotiate QMP capabilities."""
        deadline = time.monotonic() + timeout
        last_error = None

        while time.monotonic() < deadline:
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                sock.connect(self.socket_path)
                self.sock = sock

                greeting = self._read_message(timeout=2.0)
                if "QMP" not in greeting:
                    raise RuntimeError(f"Invalid QMP greeting: {greeting}")

                self.execute("qmp_capabilities", timeout=2.0)
                return greeting

            except (
                FileNotFoundError,
                ConnectionRefusedError,
                TimeoutError,
                OSError,
                RuntimeError,
                json.JSONDecodeError,
            ) as exc:
                last_error = exc
                sock.close()
                self.sock = None
                time.sleep(retry_interval)

        raise RuntimeError(
            f"Failed to connect to QMP socket {self.socket_path}: {last_error}"
        )

    def close(self):
        if self.sock is not None:
            self.sock.close()
            self.sock = None

    def execute(self, command, arguments=None, timeout=5.0):
        """Execute a QMP command and return its result."""
        with self._lock:
            if self.sock is None:
                raise RuntimeError("QMP socket is not connected")

            payload = {"execute": command}
            if arguments:
                payload["arguments"] = arguments

            self.sock.sendall((json.dumps(payload) + "\r\n").encode("utf-8"))

            deadline = time.monotonic() + timeout
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError(f"Timed out waiting for QMP command '{command}'")

                msg = self._read_message(timeout=remaining)
                if "event" in msg:
                    continue

                if "error" in msg:
                    err = msg["error"]
                    raise RuntimeError(
                        f"QMP {command} failed ({err.get('class', 'Error')}): {err.get('desc', 'unknown')}"
                    )

                if "return" in msg:
                    return msg["return"]

    def _read_message(self, timeout=5.0):
        if self.sock is None:
            raise RuntimeError("QMP socket is not connected")

        deadline = time.monotonic() + timeout
        while True:
            newline_index = self._recv_buffer.find("\n")
            if newline_index != -1:
                line = self._recv_buffer[:newline_index].strip()
                self._recv_buffer = self._recv_buffer[newline_index + 1 :]
                if not line:
                    continue
                return json.loads(line)

            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("Timed out waiting for QMP response")

            self.sock.settimeout(min(0.2, remaining))
            chunk = self.sock.recv(4096)
            if not chunk:
                raise RuntimeError("QMP socket closed by peer")
            self._recv_buffer += chunk.decode("utf-8")


def build_default_qmp_socket_path():
    qmp_dir = Path("./tmp")
    qmp_dir.mkdir(parents=True, exist_ok=True)
    return qmp_dir / f"qmp-{os.getpid()}-{int(time.time())}.sock"


def build_default_serial_socket_path():
    serial_dir = Path("./tmp")
    serial_dir.mkdir(parents=True, exist_ok=True)
    return serial_dir / f"serial-{os.getpid()}-{int(time.time())}.sock"


def _request_guest_shutdown(qmp, qemu_proc):
    """Try to shut down the guest gracefully; fall back to terminating QEMU."""
    if qmp is not None and qmp.is_connected():
        try:
            qmp.execute("system_powerdown", timeout=2.0)
            return
        except Exception as exc:
            print(
                f"Warning: QMP system_powerdown failed: {exc}",
                file=sys.stderr,
            )

    if qemu_proc.poll() is None:
        try:
            qemu_proc.terminate()
        except Exception as exc:
            print(f"Warning: terminate failed: {exc}", file=sys.stderr)


def relay_serial_console(
    socket_path,
    qemu_proc,
    qmp=None,
    stop_event=None,
    timeout=10.0,
    retry_interval=0.1,
):
    """Connect to the QEMU serial socket and relay it to the local terminal.

    If stdin is a TTY, Ctrl-] triggers a graceful guest shutdown and detaches
    from the console.
    """
    path_str = str(socket_path)
    deadline = time.monotonic() + timeout
    sock = None
    last_error = None

    while time.monotonic() < deadline and qemu_proc.poll() is None:
        if stop_event is not None and stop_event.is_set():
            return
        candidate = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            candidate.connect(path_str)
            sock = candidate
            break
        except (FileNotFoundError, ConnectionRefusedError, OSError) as exc:
            last_error = exc
            candidate.close()
            time.sleep(retry_interval)

    if sock is None:
        if qemu_proc.poll() is None:
            print(
                f"Warning: Could not connect to serial console socket {path_str}: {last_error}",
                file=sys.stderr,
            )
        return

    stdin_fd = None
    stdin_is_tty = False
    restore_tty = None

    try:
        if sys.stdin.isatty():
            stdin_fd = sys.stdin.fileno()
            stdin_is_tty = True
            restore_tty = termios.tcgetattr(stdin_fd)
            # Raw mode: forward all keys (including Ctrl-C) to the guest.
            # Ctrl-] is intercepted by this relay as the detach/poweroff key.
            tty.setraw(stdin_fd)
        elif not sys.stdin.closed:
            try:
                stdin_fd = sys.stdin.fileno()
            except (ValueError, OSError):
                stdin_fd = None

        banner = f"[serial] Connected to {path_str}"
        if stdin_is_tty:
            banner += " (press Ctrl-] to detach / power off)"
        print(banner + "\r")

        sock_fd = sock.fileno()

        while qemu_proc.poll() is None:
            if stop_event is not None and stop_event.is_set():
                break

            read_fds = [sock_fd]
            if stdin_fd is not None:
                read_fds.append(stdin_fd)

            try:
                ready, _, _ = select.select(read_fds, [], [], 0.2)
            except (OSError, ValueError):
                break

            if sock_fd in ready:
                try:
                    data = sock.recv(4096)
                except (ConnectionResetError, BrokenPipeError, OSError):
                    break
                if not data:
                    break
                try:
                    os.write(sys.stdout.fileno(), data)
                except (BrokenPipeError, OSError):
                    break

            if stdin_fd is not None and stdin_fd in ready:
                try:
                    data = os.read(stdin_fd, 1024)
                except (OSError, ValueError):
                    stdin_fd = None
                    continue

                if not data:
                    stdin_fd = None
                    continue

                if stdin_is_tty and CONSOLE_ESCAPE_BYTE in data:
                    prefix = data.split(bytes([CONSOLE_ESCAPE_BYTE]), 1)[0]
                    if prefix:
                        try:
                            sock.sendall(prefix)
                        except (
                            ConnectionResetError,
                            BrokenPipeError,
                            OSError,
                        ):
                            pass
                    # Restore the tty before printing so the message renders
                    # normally and the user regains line-buffered input.
                    if restore_tty is not None and stdin_fd is not None:
                        termios.tcsetattr(stdin_fd, termios.TCSADRAIN, restore_tty)
                        restore_tty = None
                    print("\r\n[serial] Detach requested, powering off guest...")
                    _request_guest_shutdown(qmp, qemu_proc)
                    break

                try:
                    sock.sendall(data)
                except (ConnectionResetError, BrokenPipeError, OSError):
                    break

    finally:
        if restore_tty is not None and stdin_fd is not None:
            try:
                termios.tcsetattr(stdin_fd, termios.TCSADRAIN, restore_tty)
            except termios.error:
                pass
        try:
            sock.close()
        except OSError:
            pass


def cleanup_socket_file(path):
    socket_path = Path(path)
    if socket_path.exists() or socket_path.is_socket():
        socket_path.unlink()


def run_qemu_with_qmp(
    cmd,
    qmp_socket_path,
    serial_socket_path=None,
    timeout=None,
    quiet=False,
):
    """Start QEMU, control it through QMP where possible, wait for exit.

    When ``timeout`` is set, QEMU is terminated after that many seconds
    (used by --run-script and --bootstrap-disk).
    """
    qemu_proc = subprocess.Popen(cmd)
    qmp = QMPClient(qmp_socket_path)
    qmp_connected = False
    relay_thread = None
    stop_event = threading.Event()
    timed_out = False

    try:
        # Start the serial relay early so early boot output is visible even
        # while QMP capability negotiation is still in progress.
        if serial_socket_path is not None:
            relay_thread = threading.Thread(
                target=relay_serial_console,
                name="serial-relay",
                args=(serial_socket_path, qemu_proc),
                kwargs={"qmp": qmp, "stop_event": stop_event},
                daemon=True,
            )
            relay_thread.start()

        try:
            greeting = qmp.connect(timeout=10.0)
            qmp_connected = True

            if not quiet:
                qemu_version = (
                    greeting.get("QMP", {}).get("version", {}).get("qemu", {})
                )
                if qemu_version:
                    print(
                        "QMP connected to QEMU "
                        f"{qemu_version.get('major', 0)}."
                        f"{qemu_version.get('minor', 0)}."
                        f"{qemu_version.get('micro', 0)}"
                    )

                status = qmp.execute("query-status")
                runstate = status.get("status")
                if runstate:
                    print(f"QMP runstate: {runstate}")

        except Exception as exc:
            print(
                f"Warning: Could not establish QMP control ({exc}). "
                "QEMU will continue without QMP commands.",
                file=sys.stderr,
            )

        try:
            qemu_proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
            if qemu_proc.poll() is None:
                qemu_proc.terminate()
                try:
                    qemu_proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    qemu_proc.kill()
                    qemu_proc.wait()

        # 124 is the conventional timeout exit code (like timeout(1)). QEMU
        # exits 0 on SIGTERM, which would otherwise mask the failure.
        return 124 if timed_out else qemu_proc.wait()

    except KeyboardInterrupt:
        print("\nInterrupted by user")

        if qmp_connected:
            try:
                print("Sending QMP system_powerdown request...")
                qmp.execute("system_powerdown", timeout=2.0)
                try:
                    return qemu_proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    pass

                print("Guest did not power down in time. Sending QMP quit...")
                qmp.execute("quit", timeout=2.0)
            except Exception as exc:
                print(f"Warning: QMP shutdown failed: {exc}", file=sys.stderr)

        if qemu_proc.poll() is None:
            qemu_proc.terminate()
            try:
                qemu_proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                qemu_proc.kill()
                qemu_proc.wait()
        return 130

    finally:
        stop_event.set()
        if relay_thread is not None:
            relay_thread.join(timeout=2.0)
        qmp.close()
        cleanup_socket_file(qmp_socket_path)
        if serial_socket_path is not None:
            cleanup_socket_file(serial_socket_path)
        if timed_out:
            print(f"QEMU timed out after {timeout}s and was terminated.")


# ---------------------------------------------------------------------------
# Filesystem helpers shared by all modes.
# ---------------------------------------------------------------------------


def check_directories():
    """Ensure ./share and ./share/tmp exist (creating them if missing)."""
    share_dir = Path("./share")
    tmp_dir = share_dir / "tmp"
    share_dir.mkdir(parents=True, exist_ok=True)
    tmp_dir.mkdir(parents=True, exist_ok=True)
    return share_dir, tmp_dir


def check_onerun_script(tmp_dir):
    """Ensure exactly one shell script exists in the ./share/tmp directory."""
    scripts = sorted(path for path in tmp_dir.glob("*.sh") if path.is_file())

    if len(scripts) == 1:
        return scripts[0]

    if len(scripts) == 0:
        detail = "none"
    else:
        detail = ", ".join(path.name for path in scripts)

    print(
        "Error: Expected exactly one *.sh in ./share/tmp for one-run boot, "
        f"found {len(scripts)} ({detail})",
        file=sys.stderr,
    )
    sys.exit(1)


def _append_newc_entry(archive, name, mode, mtime, data=b"", inode=1, nlink=1):
    """Append one cpio newc entry to an in-memory archive."""
    if "/" in name:
        name = name.lstrip("/")

    payload = bytes(data)
    name_bytes = name.encode("utf-8") + b"\0"
    fields = (
        inode,
        mode,
        0,  # uid
        0,  # gid
        nlink,
        mtime,
        len(payload),
        0,  # devmajor
        0,  # devminor
        0,  # rdevmajor
        0,  # rdevminor
        len(name_bytes),
        0,  # check
    )
    header = "070701" + "".join(f"{value:08x}" for value in fields)

    archive.extend(header.encode("ascii"))
    archive.extend(name_bytes)
    archive.extend(b"\0" * ((4 - (len(archive) % 4)) % 4))
    archive.extend(payload)
    archive.extend(b"\0" * ((4 - (len(archive) % 4)) % 4))


def _append_module_entries(archive, modules, mtime, inode):
    """Append the 9p kernel modules under /lib/modules/local in the guest."""
    for name, data in modules.items():
        _append_newc_entry(
            archive,
            name=f"lib/modules/local/{name}.ko",
            mode=stat.S_IFREG | 0o644,
            mtime=mtime,
            data=data,
            inode=inode,
            nlink=1,
        )
        inode += 1
    return inode


# ---------------------------------------------------------------------------
# Downloads: shared streaming helper.
# ---------------------------------------------------------------------------


def _format_bytes(n):
    if n is None:
        return "?"
    units = ("B", "KiB", "MiB", "GiB")
    value = float(n)
    for unit in units:
        if value < 1024.0 or unit == units[-1]:
            return f"{value:.1f} {unit}"
        value /= 1024.0
    return f"{value:.1f} GiB"


def _stream_download(url, dest_path, chunk_size=64 * 1024):
    """Stream a URL to dest_path with a simple progress indicator."""
    request = urllib.request.Request(
        url, headers={"User-Agent": "qemu-vm-skill/1.0"}
    )
    with urllib.request.urlopen(request) as response:
        total_header = response.headers.get("Content-Length")
        total = int(total_header) if total_header else None

        downloaded = 0
        last_report = 0.0
        with open(dest_path, "wb") as out:
            while True:
                chunk = response.read(chunk_size)
                if not chunk:
                    break
                out.write(chunk)
                downloaded += len(chunk)

                now = time.monotonic()
                if now - last_report > 0.5:
                    if total:
                        pct = downloaded / total * 100
                        sys.stdout.write(
                            f"\r  {_format_bytes(downloaded)} / "
                            f"{_format_bytes(total)} ({pct:.1f}%)"
                        )
                    else:
                        sys.stdout.write(f"\r  {_format_bytes(downloaded)}")
                    sys.stdout.flush()
                    last_report = now

        # Final newline after progress line.
        if last_report > 0.0:
            sys.stdout.write("\n")
            sys.stdout.flush()


# ---------------------------------------------------------------------------
# Toybox.
# ---------------------------------------------------------------------------


def download_toybox(url=DEFAULT_TOYBOX_URL, dest_path=DEFAULT_TOYBOX_PATH):
    """Download a prebuilt aarch64 toybox binary into ``dest_path``.

    Never overwrites an existing file. Marks the result executable on success.
    Returns the resolved Path on success; exits the process on failure.
    """
    dest_path = Path(dest_path)
    if dest_path.exists():
        print(f"toybox already present at {dest_path.absolute()}; refusing to overwrite.")
        return dest_path

    tmp_dir = Path("./tmp")
    tmp_dir.mkdir(parents=True, exist_ok=True)
    temp_dest = tmp_dir / f"toybox-{os.getpid()}-{int(time.time())}.partial"

    print(f"Downloading toybox: {url}")
    print(f"  -> {dest_path}")
    try:
        _stream_download(url, temp_dest)
    except Exception as exc:
        if temp_dest.exists():
            try:
                temp_dest.unlink()
            except OSError:
                pass
        print(f"Error: failed to download {url}: {exc}", file=sys.stderr)
        sys.exit(1)

    # Re-check destination just before renaming so a concurrent writer cannot
    # be silently replaced.
    if dest_path.exists():
        print(
            f"toybox appeared at {dest_path.absolute()} during download; "
            "leaving existing file in place."
        )
        try:
            temp_dest.unlink()
        except OSError:
            pass
        return dest_path

    try:
        os.replace(temp_dest, dest_path)
        dest_path.chmod(0o755)
    except OSError as exc:
        if temp_dest.exists():
            try:
                temp_dest.unlink()
            except OSError:
                pass
        print(f"Error installing toybox: {exc}", file=sys.stderr)
        sys.exit(1)

    print(f"Installed toybox: {dest_path.absolute()}")
    return dest_path


def find_toybox_binary():
    """Locate the local toybox binary, or None if absent (never downloads)."""
    for candidate in (Path("./toybox-aarch64"), Path("./toybox-arm64"), Path("./toybox")):
        if candidate.is_file():
            return candidate
    return None


def resolve_toybox_binary_path(configured_path=None, auto_download=True):
    """Resolve the toybox binary path, optionally auto-downloading it."""
    if configured_path is not None:
        toybox_path = Path(configured_path)
        if toybox_path.exists() and toybox_path.is_file():
            return toybox_path

        print(f"Error: toybox binary not found: {toybox_path}", file=sys.stderr)
        sys.exit(1)

    toybox_path = find_toybox_binary()
    if toybox_path is not None:
        return toybox_path

    if auto_download:
        print(
            "No local toybox binary found; downloading a prebuilt aarch64 "
            "toybox to ./toybox-aarch64..."
        )
        return download_toybox()

    print(
        "Error: toybox binary not found. Checked ./toybox-aarch64, "
        "./toybox-arm64, and ./toybox.",
        file=sys.stderr,
    )
    sys.exit(1)


# ---------------------------------------------------------------------------
# Kernel + 9p modules from the Alpine linux-virt apk.
# ---------------------------------------------------------------------------


def resolve_kernel_apk_url(explicit_url=None):
    """Return the linux-virt apk URL (explicit, cached, or resolved)."""
    if explicit_url:
        return explicit_url

    cached = sorted(Path("./tmp").glob("linux-virt-*.apk"))
    if cached:
        return str(cached[-1])

    listing_error = None
    try:
        with urllib.request.urlopen(DEFAULT_ALPINE_BASE_URL, timeout=30) as response:
            html = response.read().decode("utf-8", "replace")
        names = sorted(
            set(
                re.findall(
                    DEFAULT_KERNEL_APK_PREFIX + r"[0-9][0-9A-Za-z._-]*\.apk", html
                )
            )
        )
        if names:
            name = names[-1]
            print(f"Resolved kernel apk: {name}")
            return DEFAULT_ALPINE_BASE_URL + name
    except Exception as exc:
        listing_error = exc

    print(
        "Warning: could not list Alpine packages "
        f"({listing_error}); using pinned default apk URL.",
        file=sys.stderr,
    )
    return DEFAULT_KERNEL_APK_URL


def unwrap_kernel_payload(data):
    """Normalize a kernel binary to a raw ARM64 Image.

    Handles EFI zboot containers (MZ/zimg with a gzip payload), plain gzip,
    and already-raw Images. Returns the raw Image bytes, or None if no
    candidate carries the ARM64 boot magic.
    """
    candidates = []

    if data[:2] == b"MZ" and data[4:8] == ZBOOT_IMAGE_TYPE:
        offset = data.find(GZIP_MAGIC)
        if offset != -1:
            decompressed = _gunzip_quiet(data[offset:])
            if decompressed is not None:
                candidates.append(decompressed)
    elif data[:3] == GZIP_MAGIC:
        decompressed = _gunzip_quiet(data)
        if decompressed is not None:
            candidates.append(decompressed)

    candidates.append(data)

    for candidate in candidates:
        if _is_arm64_image(candidate):
            return candidate
    return None


def _gunzip_quiet(data):
    decompressor = zlib.decompressobj(wbits=31)
    try:
        return decompressor.decompress(data)
    except zlib.error:
        return None


def _is_arm64_image(data):
    return len(data) > ARM64_IMAGE_MAGIC_OFFSET + 4 and (
        data[ARM64_IMAGE_MAGIC_OFFSET : ARM64_IMAGE_MAGIC_OFFSET + 4]
        == ARM64_IMAGE_MAGIC
    )


def extract_kernel_payload_from_apk(apk_path):
    """Extract boot/vmlinuz-virt from an apk and unwrap it to a raw Image."""
    with tarfile.open(apk_path, "r:*") as tar:
        member = None
        for entry in tar.getmembers():
            if entry.isfile() and Path(entry.name).name == "vmlinuz-virt":
                member = entry
                break
        if member is None:
            print(
                f"Error: no boot/vmlinuz-virt member in {apk_path}", file=sys.stderr
            )
            sys.exit(1)
        extracted = tar.extractfile(member)
        if extracted is None:
            print(f"Error: tar member {member.name} is not a regular file", file=sys.stderr)
            sys.exit(1)
        raw = extracted.read()

    payload = unwrap_kernel_payload(raw)
    if payload is None:
        print("Error: kernel payload lacks ARM64 boot magic", file=sys.stderr)
        sys.exit(1)
    return payload


def extract_modules_from_apk(apk_path, module_names=NINEP_MODULE_NAMES):
    """Extract the 9p modules from the apk, decompressed and in insmod order."""
    wanted = {}
    with tarfile.open(apk_path, "r:*") as tar:
        for entry in tar.getmembers():
            if not entry.isfile() or not entry.name.endswith(".ko.gz"):
                continue
            basename = Path(entry.name).name
            if not basename.endswith(".ko.gz"):
                continue
            module_name = basename[: -len(".ko.gz")]
            if module_name in module_names:
                extracted = tar.extractfile(entry)
                if extracted is None:
                    continue
                wanted[module_name] = gzip.decompress(extracted.read())

    missing = [name for name in module_names if name not in wanted]
    if missing:
        print(
            f"Error: kernel apk is missing modules: {', '.join(missing)}",
            file=sys.stderr,
        )
        sys.exit(1)

    return {name: wanted[name] for name in NINEP_MODULE_NAMES if name in wanted}


def download_kernel_from_apk(apk_url=None):
    """Fetch the Alpine linux-virt apk, cache it, and install ./Image.

    Modules land in ./tmp/9p-modules/<name>.ko in insmod order. Never
    overwrites an existing ./Image.
    """
    apk_url = resolve_kernel_apk_url(apk_url)
    apk_name = apk_url.rstrip("/").rsplit("/", 1)[-1]
    tmp_dir = Path("./tmp")
    tmp_dir.mkdir(parents=True, exist_ok=True)
    apk_path = tmp_dir / Path(apk_url).name
    is_cached = apk_path.exists() and apk_url.startswith(str(tmp_dir))

    dest_path = Path("./Image")
    if dest_path.exists():
        print(f"Kernel already present at {dest_path.absolute()}; refusing to overwrite.")
        _install_modules_from_cached_apk(apk_path)
        return dest_path

    if not apk_path.exists():
        print(f"Downloading kernel apk: {apk_url}")
        print(f"  -> {apk_path}")
        temp_dest = tmp_dir / f"kernel-{os.getpid()}-{int(time.time())}.apk.partial"
        try:
            _stream_download(apk_url, temp_dest)
            os.replace(temp_dest, apk_path)
        except Exception as exc:
            if temp_dest.exists():
                try:
                    temp_dest.unlink()
                except OSError:
                    pass
            print(f"Error: failed to download {apk_url}: {exc}", file=sys.stderr)
            sys.exit(1)
    else:
        print(f"Using cached kernel apk: {apk_path}")

    try:
        payload = extract_kernel_payload_from_apk(apk_path)
    except tarfile.TarError as exc:
        print(f"Error: unreadable kernel apk {apk_path}: {exc}", file=sys.stderr)
        sys.exit(1)

    temp_image = Path("./Image.partial")
    try:
        with open(temp_image, "wb") as f:
            f.write(payload)
        os.replace(temp_image, dest_path)
    except OSError as exc:
        if temp_image.exists():
            try:
                temp_image.unlink()
            except OSError:
                pass
        print(f"Error installing kernel: {exc}", file=sys.stderr)
        sys.exit(1)

    print(f"Installed kernel: {dest_path.absolute()} ({_format_bytes(len(payload))})")

    try:
        modules = extract_modules_from_apk(apk_path)
    except tarfile.TarError as exc:
        print(f"Warning: could not extract 9p modules: {exc}", file=sys.stderr)
        modules = {}
    install_9p_modules(modules)

    return dest_path


def _install_modules_from_cached_apk(apk_path):
    """Best-effort module refresh from a cached apk (used when Image exists)."""
    try:
        modules = extract_modules_from_apk(apk_path)
        install_9p_modules(modules)
    except (tarfile.TarError, OSError):
        pass


def install_9p_modules(modules):
    """Write the extracted modules into ./tmp/9p-modules in insmod order."""
    if not modules:
        return
    MODULE_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    for name, data in modules.items():
        target = MODULE_CACHE_DIR / f"{name}.ko"
        with open(target, "wb") as f:
            f.write(data)
    print(f"Installed 9p modules: {MODULE_CACHE_DIR.absolute()} (insmod order)")


def load_cached_9p_modules():
    """Load the full module set from the cache, apk, or a fresh download."""
    modules = {}
    if MODULE_CACHE_DIR.is_dir():
        for name in NINEP_MODULE_NAMES:
            candidate = MODULE_CACHE_DIR / f"{name}.ko"
            if candidate.is_file():
                modules[name] = candidate.read_bytes()
    if modules and set(modules) == set(NINEP_MODULE_NAMES):
        return modules

    apk_candidates = sorted(Path("./tmp").glob("linux-virt-*.apk"))
    if apk_candidates:
        try:
            modules = extract_modules_from_apk(apk_candidates[-1])
            install_9p_modules(modules)
            return modules
        except tarfile.TarError:
            pass

    apk_url = resolve_kernel_apk_url()
    apk_path = Path("./tmp") / Path(apk_url).name
    if not apk_path.exists():
        print(f"Downloading kernel apk (for 9p modules): {apk_url}")
        temp_dest = Path("./tmp") / f"kernel-{os.getpid()}-{int(time.time())}.apk.partial"
        try:
            _stream_download(apk_url, temp_dest)
            os.replace(temp_dest, apk_path)
        except Exception as exc:
            if temp_dest.exists():
                try:
                    temp_dest.unlink()
                except OSError:
                    pass
            print(f"Warning: 9p module fetch failed: {exc}", file=sys.stderr)
            return {}
        modules = extract_modules_from_apk(apk_path)
        install_9p_modules(modules)
    return modules


def find_kernel_image():
    """Return the kernel image path (Image preferred, Image.gz fallback)."""
    for candidate in (Path("./Image"), Path("./Image.gz")):
        if candidate.is_file():
            return candidate
    return None


# ---------------------------------------------------------------------------
# e2fsprogs payload for --bootstrap-disk (mke2fs + musl + libs).
# ---------------------------------------------------------------------------

E2FSPROGS_APK_NAMES = (
    "musl",
    "e2fsprogs",
    "e2fsprogs-libs",
    "libblkid",
    "libuuid",
    "libcom_err",
)


def resolve_apk_url(name, explicit_url=None):
    """Resolve a package apk URL by name from the Alpine CDN listing."""
    if explicit_url:
        return explicit_url

    cached = sorted(Path("./tmp").glob(f"{name}-[0-9]*.apk"))
    if cached:
        return cached[-1]

    listing_error = None
    try:
        with urllib.request.urlopen(DEFAULT_ALPINE_BASE_URL, timeout=30) as response:
            html = response.read().decode("utf-8", "replace")
        names = sorted(set(re.findall(rf"{re.escape(name)}-[0-9][0-9A-Za-z._-]*\.apk", html)))
        if names:
            return DEFAULT_ALPINE_BASE_URL + names[-1]
        raise RuntimeError(f"no {name}-*.apk found in index")
    except Exception as exc:
        listing_error = exc
        raise RuntimeError(f"could not resolve {name} apk: {listing_error}") from exc


def _extract_apk_payload(apk_path, wanted):
    """Merge one apk's mke2fs + /lib shared objects into ``wanted``."""
    with tarfile.open(apk_path, "r:*") as tar:
        for entry in tar.getmembers():
            basename = Path(entry.name).name
            if basename == "mke2fs" and entry.isfile():
                extracted = tar.extractfile(entry)
                if extracted is not None:
                    wanted["bin/mke2fs"] = ("file", extracted.read())
                continue
            normalized = "/" + entry.name.lstrip("/")
            if "/lib/" not in normalized:
                continue
            relative = normalized.split("/lib/", 1)[1]
            if not relative or relative.endswith("/"):
                continue
            # Keep shared objects and the musl dynamic loader only.
            if ".so" not in basename and not basename.startswith("ld-musl"):
                continue
            if entry.issym():
                wanted[f"lib/{relative}"] = (
                    "link",
                    entry.linkname.encode("utf-8"),
                )
            elif entry.isfile():
                extracted = tar.extractfile(entry)
                if extracted is not None:
                    wanted[f"lib/{relative}"] = (
                        "file",
                        extracted.read(),
                    )


def _elf_needed_libraries(data):
    """Return the DT_NEEDED shared library names of an ELF file.

    Minimal ELF64 parser: section headers -> SHT_DYNAMIC -> DT_NEEDED
    entries, resolved against the linked string table section.
    """
    import struct

    if len(data) < 64 or data[:4] != b"\x7fELF":
        return []
    e_shoff, = struct.unpack_from("<Q", data, 0x28)
    e_shentsize, e_shnum = struct.unpack_from("<HH", data, 0x3A)
    if e_shoff == 0 or e_shentsize < 64 or e_shnum == 0:
        return []

    def section(i):
        base = e_shoff + i * e_shentsize
        return struct.unpack_from("<IIQQQQIIQQ", data, base)

    dynamic = None
    sections = [section(i) for i in range(e_shnum)]
    for sec in sections:
        if sec[1] == 6:  # SHT_DYNAMIC
            dynamic = sec
            break
    if dynamic is None:
        return []
    strtab = sections[dynamic[6]]  # sh_link -> string table section

    str_off, str_size = strtab[4], strtab[5]
    str_data = data[str_off : str_off + str_size]

    def cstr(offset):
        end = str_data.find(b"\x00", offset)
        return str_data[offset:end].decode("utf-8", "replace")

    off, size = dynamic[4], dynamic[5]
    needed = []
    for pos in range(off, off + size, 16):
        d_tag, d_val = struct.unpack_from("<QQ", data, pos)
        if d_tag == 0:  # DT_NULL
            break
        if d_tag == 1:  # DT_NEEDED
            needed.append(cstr(d_val))
    return needed


def _resolve_symlink_name(wanted, basename):
    """Resolve a staged symlink name to its ultimate target's basename."""
    seen = set()
    current = basename
    while current not in seen:
        seen.add(current)
        entry = next(
            (
                (kind, data)
                for name, (kind, data) in wanted.items()
                if Path(name).name == current
            ),
            None,
        )
        if entry is None:
            return None
        kind, data = entry
        if kind == "file":
            return current
        if kind == "link":
            current = Path(data.decode("utf-8", "replace")).name
            continue
        return None
    return None


def _missing_libraries(wanted):
    """Find DT_NEEDED library names referenced by staged ELF payloads but
    not present in the staged file set (following staged symlinks)."""
    missing = set()
    for name, (kind, data) in wanted.items():
        if kind != "file":
            continue
        for lib in _elf_needed_libraries(data):
            if _resolve_symlink_name(wanted, Path(lib).name) is None:
                missing.add(Path(lib).name)
    return missing


def fetch_e2fsprogs_payload(apk_urls=None):
    """Download and stage mke2fs + musl libs for the bootstrap initramfs.

    Dependencies are resolved transitively: after each extraction round the
    staged ELF files are scanned for needed shared libraries, and any
    missing library triggers a fetch of the apk named after it (e.g.
    libeconf.so.0 -> libeconf apk). Returns a dict of archive entries:
    path -> ("file" | "link", data).
    """
    names = list(E2FSPROGS_APK_NAMES)
    if apk_urls:
        names = list(apk_urls)

    wanted = {}
    tmp_dir = Path("./tmp")
    tmp_dir.mkdir(parents=True, exist_ok=True)

    def download_and_extract(name):
        apk_url = resolve_apk_url(name)
        apk_path = tmp_dir / Path(apk_url).name
        if not apk_path.exists():
            print(f"Downloading {name} apk: {apk_url}")
            temp_dest = tmp_dir / f"{name}-{os.getpid()}-{int(time.time())}.partial"
            try:
                _stream_download(apk_url, temp_dest)
                os.replace(temp_dest, apk_path)
            except Exception as exc:
                if temp_dest.exists():
                    try:
                        temp_dest.unlink()
                    except OSError:
                        pass
                print(f"Error: failed to download {apk_url}: {exc}", file=sys.stderr)
                sys.exit(1)
        _extract_apk_payload(apk_path, wanted)

    for name in names:
        download_and_extract(name)

    if "bin/mke2fs" not in wanted:
        print("Error: e2fsprogs apk did not contain sbin/mke2fs", file=sys.stderr)
        sys.exit(1)

    # Transitive dependency resolution (bounded).
    fetched = set(names)
    for _ in range(10):
        missing = sorted(
            lib for lib in _missing_libraries(wanted)
            if lib.split(".so")[0] not in fetched
        )
        if not missing:
            break
        for lib in missing:
            apk_name = lib.split(".so")[0]
            if apk_name in fetched:
                continue
            fetched.add(apk_name)
            try:
                download_and_extract(apk_name)
            except SystemExit:
                print(
                    f"Warning: could not resolve dependency {lib} "
                    f"(apk {apk_name})",
                    file=sys.stderr,
                )

    still_missing = _missing_libraries(wanted)
    if still_missing:
        print(
            "Error: unresolved shared libraries for the bootstrap payload: "
            f"{', '.join(sorted(still_missing))}",
            file=sys.stderr,
        )
        sys.exit(1)

    if "bin/mke2fs" not in wanted:
        print("Error: e2fsprogs apk did not contain sbin/mke2fs", file=sys.stderr)
        sys.exit(1)

    return wanted


# ---------------------------------------------------------------------------
# Guest scripts.
# ---------------------------------------------------------------------------


def create_onerun_init_script():
    """The /sbin/init baked into bootstrapped disks.

    Runs the single /mnt/share/tmp/*.sh script once, then powers off.
    ONERUN_DEBUG=1 on the kernel cmdline drops into an interactive shell on
    the console instead.
    """
    modules = "\n".join(insmod_lines("/lib/modules/local"))
    return f"""#!/bin/sh
export PATH=/bin:/sbin:/usr/bin:/usr/sbin

mkdir -p /proc /sys /dev /tmp /mnt /mnt/share
mount -t proc proc /proc 2>/dev/null
mount -t sysfs sysfs /sys 2>/dev/null
mount -t devtmpfs devtmpfs /dev 2>/dev/null

{modules}

mount -t 9p -o trans=virtio,version=9p2000.L share /mnt/share 2>/dev/null
if ! grep -q -w ONERUN_DEBUG=1 /proc/cmdline 2>/dev/null; then
    if ! mountpoint -q /mnt/share 2>/dev/null; then
        echo "onerun: failed to mount 9p share at /mnt/share" >&2
        sync
        poweroff -f
        sleep 5
    fi
fi

if grep -q -w ONERUN_DEBUG=1 /proc/cmdline 2>/dev/null; then
    echo "onerun: ONERUN_DEBUG=1 detected -- starting /bin/sh on the console" >&2
    exec setsid /bin/sh -i </dev/console >/dev/console 2>&1
fi

# Toybox sh does not support `set --`, so count matches manually.
count=0
script=""
for candidate in /mnt/share/tmp/*.sh; do
    script="$candidate"
    count=$((count + 1))
done

if [ "$count" -ne 1 ] || [ ! -f "$script" ]; then
    echo "onerun: expected exactly one script in /mnt/share/tmp, found $count" >&2
    sync
    poweroff -f
    exit 1
fi

# toybox sh segfaults on forked child `sh` invocations, so direct-exec
# the script (kernel binfmt handles the interpreter correctly).
cp "$script" /tmp/.onerun-script
chmod 755 /tmp/.onerun-script
status=0
/tmp/.onerun-script || status=$?

sync
poweroff -f
exit "$status"
"""


def insmod_lines(modules_dir):
    """Shell lines that insmod the guest modules in dependency order."""
    return [
        f"insmod {modules_dir}/{name}.ko 2>/dev/null"
        for name in GUEST_MODULE_NAMES
    ]


def create_root_mount_init_script(root_device, init_path):
    """The /init script for the disk-boot initramfs.

    The Alpine virt kernel ships ext4 and virtio_blk as modules, so the
    kernel itself cannot mount the rootfs. This init loads the modules,
    mounts the disk, mounts the 9p share inside the new root, then
    switch_roots into the real init.
    """
    modules = "\n".join(insmod_lines("/lib/modules/local"))
    return f"""#!/bin/sh
export PATH=/bin:/sbin:/usr/bin:/usr/sbin

mkdir -p /proc /sys /dev /newroot
mount -t proc proc /proc 2>/dev/null || true
mount -t sysfs sysfs /sys 2>/dev/null || true
mount -t devtmpfs devtmpfs /dev 2>/dev/null || true

{modules}

i=0
while [ "$i" -lt 50 ] && [ ! -b {root_device} ]; do
    sleep 0.1
    i=$((i + 1))
done

if [ ! -b {root_device} ]; then
    echo "root-mount: {root_device} never appeared" >&2
    exit 1
fi

if ! mount -t ext4 -o rw {root_device} /newroot; then
    echo "root-mount: failed to mount {root_device}" >&2
    exit 1
fi

mkdir -p /newroot/mnt /newroot/mnt/share
mount -t 9p -o trans=virtio,version=9p2000.L share /newroot/mnt/share 2>/dev/null || \\
    echo "root-mount: warning: 9p share not mounted" >&2

# Scripts: exec the interpreter and let it run the init script (toybox
# switch_root's direct exec of a shebang script fails with ENOEXEC).
# Binaries (e.g. busybox init): exec directly.
if [ "$(head -c 2 /newroot{init_path} 2>/dev/null)" = "#!" ]; then
    # toybox switch_root access()-checks the exec target inside /newroot.
    # An absolute /bin/sh symlink (Alpine: /bin/sh -> /bin/busybox) does
    # not resolve from here, so exec the multiplexer binary as "sh".
    link=$(readlink /newroot/bin/sh 2>/dev/null)
    if [ -n "$link" ] && [ "${{link#/}}" != "$link" ]; then
        exec switch_root /newroot "$link" sh {init_path}
    fi
    exec switch_root /newroot /bin/sh {init_path}
fi
exec switch_root /newroot {init_path}
"""


def create_oneshot_init_script(with_9p=True, with_modules=True):
    """The /init script baked into the ramdisk task initramfs.

    Mounts the pseudo filesystems (insmod-ing the 9p modules first when
    available), optionally mounts the 9p share, locates the virtio-serial
    task channels by name, runs /task with its stdio on those channels,
    reports the exit status on the control channel, and powers off.

    Everything this script prints itself goes to the kernel console
    (ttyAMA0), i.e. into console.log on the host -- never into the task's
    stdout/stderr.
    """
    lines = [
        "#!/bin/sh",
        "export PATH=/bin:/sbin:/usr/bin:/usr/sbin",
        # Expose every toybox applet by name (the cpio only ships a few
        # bootstrap symlinks) so tasks can use the full toolbox.
        "for a in $(/bin/toybox); do [ -e /bin/$a ] || /bin/ln -s toybox /bin/$a; done",
        "/bin/mkdir -p /proc /sys /dev /tmp /mnt /mnt/share /mnt/disk",
        "/bin/mount -t proc proc /proc 2>/dev/null",
        "/bin/mount -t sysfs sysfs /sys 2>/dev/null",
        "/bin/mount -t devtmpfs devtmpfs /dev 2>/dev/null",
    ]
    if with_modules:
        lines.extend(insmod_lines("/lib/modules/local"))
    if with_9p:
        lines.append(
            "/bin/mount -t 9p -o trans=virtio,version=9p2000.L share /mnt/share "
            '|| /bin/echo "sandbox: 9p share mount failed" >&2'
        )

    body = "\n".join(lines)
    p = TASK_CHANNEL_PREFIX
    return f"""{body}

# Locate the virtio-serial channels QEMU attached (see build_qemu_command).
out=""
err=""
ctl=""
for port in /sys/class/virtio-ports/*; do
    [ -f "$port/name" ] || continue
    name=$(/bin/cat "$port/name")
    dev=/dev/$(/bin/basename "$port")
    [ "$name" = "{p}.stdout" ] && out=$dev
    [ "$name" = "{p}.stderr" ] && err=$dev
    [ "$name" = "{p}.control" ] && ctl=$dev
done
if [ -z "$out" ] || [ -z "$err" ] || [ -z "$ctl" ]; then
    /bin/echo "sandbox: task channels missing (stdout=$out stderr=$err control=$ctl)" >&2
    /bin/sync
    /bin/poweroff -f
    /bin/sleep 5
fi

# Task cwd: the shared ./share/tmp when available, else the ramdisk /tmp.
cd /tmp
if /bin/mountpoint -q /mnt/share 2>/dev/null; then
    /bin/mkdir -p /mnt/share/tmp
    cd /mnt/share/tmp
fi

/bin/echo "start" > "$ctl"
# toybox sh crashes on forked `sh file` children, so direct-exec /task
# (the kernel handles its #! interpreter line).
status=0
/task </dev/null >"$out" 2>"$err" || status=$?
/bin/echo "exit=$status" > "$ctl"
/bin/sync
/bin/poweroff -f
/bin/sleep 5
"""


# Guest-side helpers baked into the task ramdisk as /bin/sbx-*. They exist so
# task scripts stay short and so weaker models have one obvious way to do
# the common things. Paths are shared with the host: ./share/apk (offline
# repo, written by --fetch-apk) and ./share/rootfs (persistent Alpine root).
SBX_APK_SCRIPT = """#!/bin/sh
# sbx-apk ARGS...  -- run apk.static against the persistent rootfs using the
# offline repo the host filled with `sandbox.py --fetch-apk PKG...`.
# Example: sbx-apk add python3 ; sbx-apk info ; sbx-apk del python3
ROOT=${SBX_ROOT:-/mnt/share/rootfs}
APK=/mnt/share/apk/apk.static
if [ ! -x "$APK" ]; then
    echo "sbx-apk: $APK missing -- run on the host: python3 scripts/sandbox.py --fetch-apk PKG..." >&2
    exit 2
fi
mkdir -p "$ROOT"
if [ ! -d "$ROOT/lib/apk/db" ]; then
    # Fresh root: a rootfs without a shell is useless, so seed busybox
    # (the host's --fetch-apk always downloads it).
    "$APK" --root "$ROOT" --arch aarch64 --allow-untrusted --no-cache --initdb \\
        --repository /mnt/share/apk/main add busybox >/tmp/.sbx-apk-init.log 2>&1 \\
        || { cat /tmp/.sbx-apk-init.log >&2; exit 1; }
fi
exec "$APK" --root "$ROOT" --arch aarch64 --allow-untrusted --no-cache \\
    --repository /mnt/share/apk/main --repository /mnt/share/apk/community "$@"
"""

SBX_CHROOT_SCRIPT = """#!/bin/sh
# sbx-chroot [CMD ARGS...]  -- enter the persistent rootfs with /proc, /sys,
# /dev, /tmp and /mnt/share bind-mounted inside. No args -> /bin/sh.
ROOT=${SBX_ROOT:-/mnt/share/rootfs}
if [ ! -x "$ROOT/bin/busybox" ] && [ ! -x "$ROOT/bin/sh" ]; then
    echo "sbx-chroot: $ROOT has no /bin/sh -- first: sbx-apk add busybox" >&2
    exit 2
fi
for d in proc sys dev mnt/share tmp; do mkdir -p "$ROOT/$d"; done
mountpoint -q "$ROOT/proc" || mount -t proc proc "$ROOT/proc"
mountpoint -q "$ROOT/sys" || mount -t sysfs sysfs "$ROOT/sys"
mountpoint -q "$ROOT/dev" || mount -o bind /dev "$ROOT/dev"
mountpoint -q "$ROOT/mnt/share" || mount -o bind /mnt/share "$ROOT/mnt/share"
mountpoint -q "$ROOT/tmp" || mount -o bind /tmp "$ROOT/tmp"
[ "$#" -gt 0 ] || set -- /bin/sh
export PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
# toybox chroot re-dispatches applet names (sh, env, ...) to toybox itself,
# so trampoline through the rootfs' busybox to get the real PATH lookup.
exec chroot "$ROOT" /bin/busybox sh -c 'exec "$@"' sbx-chroot "$@"
"""


def create_install_mount_script(bootstrap=False):
    """The rdinit script for the installer initramfs (used by --install and
    --bootstrap-disk).

    With ``bootstrap`` it formats the whole disk and installs a toybox
    one-run rootfs. Without it, it patches an existing systemd rootfs with
    the one-run service files.
    """
    if bootstrap:
        modules = "\n".join(insmod_lines("/lib/modules/local"))
        return f"""#!/bin/sh
export PATH=/bin:/sbin:/usr/bin:/usr/sbin
export LD_LIBRARY_PATH=/lib

mkdir -p /proc /sys /dev /tmp /newroot
mount -t proc proc /proc 2>/dev/null || true
mount -t sysfs sysfs /sys 2>/dev/null || true
mount -t devtmpfs devtmpfs /dev 2>/dev/null || true

{modules}

i=0
while [ "$i" -lt 50 ] && [ ! -b /dev/vda ]; do
    sleep 0.1
    i=$((i + 1))
done

if [ ! -b /dev/vda ]; then
    echo "disk-bootstrap: /dev/vda never appeared" >&2
    exit 1
fi

echo "disk-bootstrap: mkfs.ext4 on whole-disk /dev/vda"
if ! mke2fs -q -t ext4 -F /dev/vda; then
    echo "disk-bootstrap: mke2fs failed" >&2
    exit 1
fi

if ! mount -t ext4 -o rw /dev/vda /newroot; then
    echo "disk-bootstrap: mount failed" >&2
    exit 1
fi
echo "disk-bootstrap: mounted /dev/vda at /newroot"

mkdir -p /newroot/bin /newroot/sbin /newroot/lib /newroot/etc /newroot/proc /newroot/sys /newroot/dev /newroot/tmp /newroot/mnt /newroot/mnt/share /newroot/lib/modules/local
cat /bin/toybox > /newroot/bin/toybox
chmod 755 /newroot/bin/toybox
for applet in sh cat mount mkdir ln rm sync sleep echo grep poweroff reboot mknod ls chmod setsid oneit mountpoint uname date; do
    ln -sf toybox "/newroot/bin/$applet"
done

for module in /lib/modules/local/*.ko; do
    cat "$module" > "/newroot/lib/modules/local/$(basename "$module")"
done

cat /onerun-init > /newroot/sbin/init
chmod 755 /newroot/sbin/init

sync

# Report success through the 9p share when available.
mkdir -p /mnt/share
mount -t 9p -o trans=virtio,version=9p2000.L share /mnt/share 2>/dev/null || true
if mountpoint -q /mnt/share 2>/dev/null && [ -d /mnt/share/tmp ]; then
    echo ok > /mnt/share/tmp/.bootstrap-ok
    sync
    sleep 1
fi

echo "disk-bootstrap: installed; powering off"
poweroff -f || true
echo "disk-bootstrap: poweroff did not trigger; dropping to shell"
exec /bin/sh
"""
    return f"""#!/bin/sh
export PATH=/bin:/sbin:/usr/bin:/usr/sbin
{chr(10).join(insmod_lines("/lib/modules/local"))}

mkdir -p /proc /sys /dev /newroot
mount -t proc proc /proc 2>/dev/null || true
mount -t sysfs sysfs /sys 2>/dev/null || true
mount -t devtmpfs devtmpfs /dev 2>/dev/null || true

i=0
while [ "$i" -lt 50 ] && [ ! -b /dev/vda2 ]; do
    sleep 0.1
    i=$((i + 1))
done

if [ ! -b /dev/vda2 ]; then
    echo "install-mount: missing /dev/vda2" >&2
    exit 1
fi

mkdir -p /newroot
if ! mount -t ext4 -o rw /dev/vda2 /newroot; then
    echo "install-mount: mount failed" >&2
    exit 1
fi
echo "install-mount: mounted /dev/vda2 at /newroot"

if [ -f /onerun-init ] && [ -f /onerun-service ]; then
    if [ -d /newroot/etc/systemd/system ]; then
        mkdir -p /newroot/usr/local/bin
        mkdir -p /newroot/usr/lib/modules/local
        mkdir -p /newroot/etc/systemd/system/multi-user.target.wants

        cat /onerun-runner > /newroot/usr/local/bin/onerun-runner
        cat /onerun-service > /newroot/etc/systemd/system/onerun.service
        chmod 755 /newroot/usr/local/bin/onerun-runner
        ln -sf /etc/systemd/system/onerun.service /newroot/etc/systemd/system/multi-user.target.wants/onerun.service
        echo "install-mount: installed onerun service in /newroot"
        for module in /lib/modules/local/*.ko; do
            cat "$module" > "/newroot/usr/lib/modules/local/$(basename "$module")"
        done
        cat /onerun-modules > /newroot/etc/systemd/system/onerun-modules.service
        ln -sf /etc/systemd/system/onerun-modules.service /newroot/etc/systemd/system/multi-user.target.wants/onerun-modules.service
        echo "install-mount: installed 9p module loader in /newroot"
    else
        echo "install-mount: /newroot/etc/systemd/system missing; skipping service install" >&2
    fi
else
    echo "install-mount: service payload files missing on ramdisk; skipping service install" >&2
fi

sync
poweroff -f || true
echo "install-mount: poweroff did not trigger; dropping to shell"
exec /bin/sh
"""


def create_onerun_runner_script():
    """Guest script for user-provided systemd images (installed by --install)."""
    return """#!/bin/sh
set -eu

if grep -q -w ONERUN_DEBUG=1 /proc/cmdline 2>/dev/null; then
    echo "onerun: ONERUN_DEBUG=1 detected -- starting /bin/sh on /dev/ttyAMA0" >&2
    if command -v setsid >/dev/null 2>&1; then
        exec setsid -c /bin/sh -i </dev/ttyAMA0 >/dev/ttyAMA0 2>&1
    fi
    exec /bin/sh -i </dev/ttyAMA0 >/dev/ttyAMA0 2>&1
fi

set -- /mnt/share/tmp/*.sh
if [ "$1" = "/mnt/share/tmp/*.sh" ]; then
    echo "onerun: expected exactly one script in /mnt/share/tmp, found none" >&2
    shutdown -P now
    exit 1
fi

if [ "$#" -ne 1 ]; then
    echo "onerun: expected exactly one script in /mnt/share/tmp, found $#" >&2
    shutdown -P now
    exit 1
fi

script="$1"
if [ ! -x "$script" ]; then
    chmod +x "$script" || true
fi

status=0
"$script" || status=$?

shutdown -P now
exit "$status"
"""


def create_onerun_systemd_service():
    """systemd unit that runs the one-run script at boot (user images)."""
    return """[Unit]
Description=Run /mnt/share/tmp script once and power off
After=local-fs.target

[Service]
Type=oneshot
ExecStart=/usr/local/bin/onerun-runner
TTYPath=/dev/ttyAMA0
TTYReset=yes
TTYVHangup=yes
StandardInput=tty-force
StandardOutput=tty
StandardError=journal+console
RemainAfterExit=no

[Install]
WantedBy=multi-user.target
"""


def create_onerun_modules_service():
    """systemd unit that insmods the baked 9p modules before local-fs.target."""
    modules = " ".join(
        f"/usr/lib/modules/local/{name}.ko" for name in NINEP_MODULE_NAMES
    )
    return f"""[Unit]
Description=Load 9p kernel modules from /usr/lib/modules/local
DefaultDependencies=no
After=systemd-modules-load.service
Before=local-fs.target
ConditionPathIsDirectory=/usr/lib/modules/local

[Service]
Type=oneshot
ExecStart=/bin/sh -c 'for m in {modules}; do insmod "$m" 2>/dev/null; done'
RemainAfterExit=yes

[Install]
WantedBy=multi-user.target
"""


# ---------------------------------------------------------------------------
# Initramfs builders (all toybox-based).
# ---------------------------------------------------------------------------


def create_toybox_initramfs(
    toybox_path,
    output_dir,
    modules=None,
    e2fs_payload=None,
    bootstrap=False,
    install=False,
    with_9p=True,
    root_mount=False,
    root_device="/dev/vda",
    init_path="/sbin/init",
):
    """Create a gzip-compressed cpio initramfs around a toybox root.

    ``modules`` maps module name -> .ko bytes (baked under /lib/modules/local).
    ``e2fs_payload`` carries mke2fs + musl libs for --bootstrap-disk.
    ``install`` adds the install-mount payload (for --install / bootstrap).
    ``bootstrap`` additionally stages onerun-init + the e2fs payload.
    ``root_mount`` bakes a /init that insmods the ext4 stack, mounts
    ``root_device``, and switch_roots into ``init_path`` (disk boots).
    """
    toybox_path = Path(toybox_path)
    if not toybox_path.is_file():
        print(f"Error: toybox binary not found: {toybox_path}", file=sys.stderr)
        sys.exit(1)

    try:
        toybox_data = toybox_path.read_bytes()
    except OSError as exc:
        print(f"Error reading toybox binary: {exc}", file=sys.stderr)
        sys.exit(1)

    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    initramfs_path = output_dir / "toybox-initramfs.cpio.gz"

    now = int(time.time())
    archive = bytearray()
    inode = 1

    dir_entries = ["bin", "proc", "sys", "dev", "tmp", "mnt"]
    if with_9p:
        dir_entries.append("mnt/share")
    dir_entries.append("lib")
    if modules:
        dir_entries.extend(["lib/modules", "lib/modules/local"])

    for dirname in dir_entries:
        _append_newc_entry(
            archive,
            name=dirname,
            mode=stat.S_IFDIR | 0o755,
            mtime=now,
            inode=inode,
            nlink=2,
        )
        inode += 1

    _append_newc_entry(
        archive,
        name="bin/toybox",
        mode=stat.S_IFREG | 0o755,
        mtime=now,
        data=toybox_data,
        inode=inode,
        nlink=1,
    )
    inode += 1

    applets = [
        "sh", "oneit", "mount", "mkdir", "ln", "rm", "sync", "sleep",
        "echo", "grep", "poweroff", "reboot", "mknod", "ls", "chmod",
        "setsid", "insmod", "mountpoint", "uname", "date", "cat",
        "switch_root",
    ]
    for applet in applets:
        _append_newc_entry(
            archive,
            name=f"bin/{applet}",
            mode=stat.S_IFLNK | 0o777,
            mtime=now,
            data=b"toybox",
            inode=inode,
            nlink=1,
        )
        inode += 1

    if modules:
        inode = _append_module_entries(archive, modules, now, inode)

    if root_mount:
        root_mount_data = create_root_mount_init_script(
            root_device, init_path
        ).encode("utf-8")
        _append_newc_entry(
            archive,
            name="init",
            mode=stat.S_IFREG | 0o755,
            mtime=now,
            data=root_mount_data,
            inode=inode,
            nlink=1,
        )
        inode += 1

    if install:
        install_data = create_install_mount_script(bootstrap=bootstrap).encode("utf-8")
        _append_newc_entry(
            archive,
            name="install-mount",
            mode=stat.S_IFREG | 0o755,
            mtime=now,
            data=install_data,
            inode=inode,
            nlink=1,
        )
        inode += 1

    if bootstrap:
        runner_data = create_onerun_init_script().encode("utf-8")
        _append_newc_entry(
            archive,
            name="onerun-init",
            mode=stat.S_IFREG | 0o755,
            mtime=now,
            data=runner_data,
            inode=inode,
            nlink=1,
        )
        inode += 1

        for entry_name, (kind, payload) in sorted(e2fs_payload.items()):
            if kind == "dir":
                _append_newc_entry(
                    archive,
                    name=entry_name,
                    mode=stat.S_IFDIR | 0o755,
                    mtime=now,
                    inode=inode,
                    nlink=2,
                )
            elif kind == "link":
                _append_newc_entry(
                    archive,
                    name=entry_name,
                    mode=stat.S_IFLNK | 0o777,
                    mtime=now,
                    data=payload,
                    inode=inode,
                    nlink=1,
                )
            else:
                _append_newc_entry(
                    archive,
                    name=entry_name,
                    mode=stat.S_IFREG | 0o755,
                    mtime=now,
                    data=payload,
                    inode=inode,
                    nlink=1,
                )
            inode += 1

    _append_newc_entry(
        archive,
        name="TRAILER!!!",
        mode=0,
        mtime=now,
        inode=inode,
        nlink=1,
    )

    try:
        with gzip.open(initramfs_path, "wb") as f:
            f.write(archive)
    except OSError as exc:
        print(f"Error writing initramfs: {exc}", file=sys.stderr)
        sys.exit(1)

    return initramfs_path


def create_oneshot_initramfs(
    toybox_path, output_path, task_script, with_9p=True, modules=None
):
    """Create the toybox cpio root ramdisk for one task run.

    ``task_script`` (bytes) is baked in as /task; the /init shim runs it with
    stdio on the virtio-serial task channels. Returns ``output_path``.
    """
    toybox_path = Path(toybox_path)
    if not toybox_path.is_file():
        print(f"Error: toybox binary not found: {toybox_path}", file=sys.stderr)
        sys.exit(1)

    try:
        toybox_data = toybox_path.read_bytes()
    except OSError as exc:
        print(f"Error reading toybox binary: {exc}", file=sys.stderr)
        sys.exit(1)

    initramfs_path = Path(output_path)
    initramfs_path.parent.mkdir(parents=True, exist_ok=True)

    now = int(time.time())
    archive = bytearray()
    inode = 1

    init_script = create_oneshot_init_script(
        with_9p=with_9p, with_modules=bool(modules)
    ).encode("utf-8")

    # Directories must precede their contents in cpio order.
    dir_entries = [
        ("bin", 2),
        ("proc", 2),
        ("sys", 2),
        ("dev", 2),
        ("tmp", 2),
    ]
    if with_9p:
        dir_entries.extend([("mnt", 2), ("mnt/share", 2)])
    if modules:
        dir_entries.extend([("lib", 2), ("lib/modules", 2), ("lib/modules/local", 2)])

    for dirname, nlink in dir_entries:
        _append_newc_entry(
            archive,
            name=dirname,
            mode=stat.S_IFDIR | 0o755,
            mtime=now,
            inode=inode,
            nlink=nlink,
        )
        inode += 1

    # The toybox multicall binary.
    _append_newc_entry(
        archive,
        name="bin/toybox",
        mode=stat.S_IFREG | 0o755,
        mtime=now,
        data=toybox_data,
        inode=inode,
        nlink=1,
    )
    inode += 1

    # Symlinks for the applets the /init script (and oneit) needs by basename.
    for applet in (
        "sh",
        "oneit",
        "mount",
        "mkdir",
        "echo",
        "ln",
        "cat",
        "sync",
        "poweroff",
        "reboot",
        "insmod",
        "mountpoint",
        "grep",
        "sleep",
        "rm",
        "chmod",
        "mknod",
        "setsid",
        "uname",
        "date",
        "ls",
        "basename",
    ):
        _append_newc_entry(
            archive,
            name=f"bin/{applet}",
            mode=stat.S_IFLNK | 0o777,
            mtime=now,
            data=b"toybox",
            inode=inode,
            nlink=1,
        )
        inode += 1

    # /init script at the root of the cpio (kernel default rdinit path).
    _append_newc_entry(
        archive,
        name="init",
        mode=stat.S_IFREG | 0o755,
        mtime=now,
        data=init_script,
        inode=inode,
        nlink=1,
    )
    inode += 1

    # The task itself, direct-exec'd by /init, plus the sbx-* helpers.
    for name, data in (
        ("task", task_script),
        ("bin/sbx-apk", SBX_APK_SCRIPT.encode("utf-8")),
        ("bin/sbx-chroot", SBX_CHROOT_SCRIPT.encode("utf-8")),
    ):
        _append_newc_entry(
            archive,
            name=name,
            mode=stat.S_IFREG | 0o755,
            mtime=now,
            data=data,
            inode=inode,
            nlink=1,
        )
        inode += 1

    if modules:
        inode = _append_module_entries(archive, modules, now, inode)

    _append_newc_entry(
        archive,
        name="TRAILER!!!",
        mode=0,
        mtime=now,
        inode=inode,
        nlink=1,
    )

    try:
        with gzip.open(initramfs_path, "wb") as f:
            f.write(archive)
    except OSError as exc:
        print(f"Error writing task initramfs: {exc}", file=sys.stderr)
        sys.exit(1)

    return initramfs_path


# ---------------------------------------------------------------------------
# Disk metadata + snapshots.
# ---------------------------------------------------------------------------


def disk_metadata_path(disk_path):
    return Path(str(disk_path) + ".json")


def load_disk_metadata(disk_path):
    """Load sidecar metadata for a disk image, or None."""
    metadata_path = disk_metadata_path(disk_path)
    if not metadata_path.is_file():
        return None
    try:
        with open(metadata_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else None
    except (OSError, json.JSONDecodeError):
        return None


def write_disk_metadata(disk_path, kind, root_device, init_path):
    metadata = {
        "disk": str(disk_path),
        "kind": kind,
        "root": root_device,
        "init": init_path,
        "created": int(time.time()),
    }
    with open(disk_metadata_path(disk_path), "w", encoding="utf-8") as f:
        json.dump(metadata, f, indent=2)
        f.write("\n")
    return metadata


def create_snapshot(disk_path, snapshot_name):
    """Create a QEMU internal snapshot of the disk image."""
    cmd = ["qemu-img", "snapshot", "-c", snapshot_name, str(disk_path)]

    print(f"Creating snapshot '{snapshot_name}' on {disk_path}...")
    try:
        subprocess.run(cmd, capture_output=True, text=True, check=True)
        print("Snapshot created successfully")
    except subprocess.CalledProcessError as e:
        print(f"Error creating snapshot: {e.stderr}", file=sys.stderr)
        sys.exit(1)
    except FileNotFoundError:
        print("Error: qemu-img command not found in PATH", file=sys.stderr)
        sys.exit(1)


# ---------------------------------------------------------------------------
# QEMU command assembly.
# ---------------------------------------------------------------------------


# Host architectures that can run the aarch64 guest with a hardware
# accelerator. Darwin reports "arm64"; Linux reports "aarch64".
ARM64_HOST_MACHINES = ("arm64", "aarch64")
KVM_DEVICE = "/dev/kvm"


def host_is_arm64(machine=None):
    """True when the host CPU is AArch64 (Apple Silicon or ARM64 Linux)."""
    if machine is None:
        machine = platform.machine()
    return machine.lower() in ARM64_HOST_MACHINES


def kvm_device_usable(path=KVM_DEVICE):
    """True when ``path`` exists and the current user can read and write it.

    KVM needs both: QEMU opens ``/dev/kvm`` read-write. A missing device,
    or one the user cannot access, means the sandbox should stay on TCG.
    """
    return os.access(path, os.R_OK) and os.access(path, os.W_OK)


def detect_accel():
    """Pick QEMU accelerator flags for this host.

    Apple Silicon keeps HVF (``-accel hvf -cpu host``). ARM64 Linux uses
    KVM when ``/dev/kvm`` is readable and writable by the current user
    (``-accel kvm -cpu host``). Every other host, and ARM64 Linux without
    usable KVM, falls back to TCG with ``-cpu cortex-a57``.
    """
    system = platform.system().lower()
    if host_is_arm64():
        if system == "darwin":
            return ["-accel", "hvf", "-cpu", "host"]
        if system == "linux" and kvm_device_usable():
            return ["-accel", "kvm", "-cpu", "host"]
    return ["-cpu", "cortex-a57"]


def accel_name(accel_args=None):
    """Short accelerator name: ``hvf``, ``kvm``, or ``tcg``."""
    if accel_args is None:
        accel_args = detect_accel()
    if "-accel" in accel_args:
        return accel_args[accel_args.index("-accel") + 1]
    return "tcg"


def qemu_machine_type(accel_args=None):
    """``virt`` machine string for the chosen accelerator.

    KVM on ARM64 needs the host GIC. DGX Spark / GB10 is GICv3-only, and
    ``gic-version=host`` asks QEMU to match whatever the host provides.
    HVF and TCG keep the historical ``virt`` default (GICv2).
    """
    if accel_name(accel_args) == "kvm":
        return "virt,gic-version=host"
    return "virt"


def build_qemu_command(
    files,
    share_dir,
    qmp_socket_path=None,
    serial_socket_path=None,
    nographic=False,
    memory="256",
    initrd_path=None,
    onerun_debug=False,
    ramdisk_task=False,
    enable_9p_share=True,
    root_device="/dev/vda2",
    init_path=None,
    rdinit_path=None,
    root_mount=False,
    console_log_path=None,
    channel_files=None,
    attach_disk=None,
):
    """Build the qemu-system-aarch64 command line.

    ``ramdisk_task`` boots the toybox task ramdisk as the only rootfs (no
    disk); its /init runs the baked-in /task. ``attach_disk`` additionally
    exposes a raw/qcow2 image to a ramdisk task as /dev/vda (scratch space,
    or a disk image the task is building). ``root_mount`` boots via the
    disk-boot initramfs whose /init loads the ext4/virtio modules, mounts
    ``root_device``, and switch_roots into ``init_path`` (the Alpine virt
    kernel cannot mount an ext4 root itself). Otherwise the kernel boots the
    disk directly with ``root=root_device``.

    Console: ``console_log_path`` sends ttyAMA0 to a file (headless runs);
    ``nographic`` puts it on the terminal; otherwise it is exposed on the
    ``serial_socket_path`` UNIX socket for the interactive relay.

    ``channel_files`` maps a TASK_CHANNELS name to a host file; each becomes
    a named virtserialport the guest finds under /sys/class/virtio-ports.
    Switching a channel's chardev from ``file`` to ``socket`` is all that is
    needed host-side to make that channel interactive later on.
    """
    accel_args = detect_accel()
    cmd = [
        SANDBOX_QEMU_BINARY,
        "-M",
        qemu_machine_type(accel_args),
        *accel_args,
        "-m",
        memory,
    ]

    if not ramdisk_task and "disk" in files:
        # Disk configuration is only used when booting the on-disk rootfs.
        cmd.extend(
            [
                "-device",
                "virtio-blk-pci,drive=rootdisk,bootindex=1",
                "-drive",
                f"if=none,media=disk,id=rootdisk,file={files['disk']},discard=unmap,detect-zeroes=unmap",
            ]
        )
    elif ramdisk_task and attach_disk is not None:
        attach_path = Path(attach_disk)
        fmt = "qcow2" if attach_path.suffix == ".qcow2" else "raw"
        cmd.extend(
            [
                "-device",
                "virtio-blk-pci,drive=attach0",
                "-drive",
                f"if=none,media=disk,id=attach0,format={fmt},file={attach_path}",
            ]
        )

    # The 9p share is mandatory for disk flows (they read scripts from
    # ./share/tmp). Ramdisk tasks can opt out via ``enable_9p_share=False``.
    share_enabled = enable_9p_share or not ramdisk_task
    if share_enabled:
        cmd.extend(
            [
                "-fsdev",
                f"local,id=share,path={share_dir.absolute()},security_model=mapped-xattr",
                "-device",
                "virtio-9p-pci,fsdev=share,mount_tag=share",
            ]
        )

    if channel_files:
        cmd.extend(["-device", "virtio-serial-pci,id=vser0"])
        for nr, name in enumerate(TASK_CHANNELS, start=1):
            path = channel_files.get(name)
            if path is None:
                continue
            cmd.extend(
                [
                    "-chardev",
                    f"file,id=ch_{name},path={path}",
                    "-device",
                    f"virtserialport,bus=vser0.0,nr={nr},chardev=ch_{name},"
                    f"name={TASK_CHANNEL_PREFIX}.{name}",
                ]
            )

    # No network
    cmd.extend(["-nic", "none"])
    if qmp_socket_path is not None:
        cmd.extend(["-qmp", f"unix:{qmp_socket_path},server=on,wait=off"])
    cmd.extend(["-no-reboot", "-kernel", str(files["kernel"])])

    if console_log_path is not None:
        cmd.extend(
            [
                "-serial",
                f"file:{console_log_path}",
                "-monitor",
                "none",
                "-display",
                "none",
            ]
        )
    elif nographic:
        cmd.append("-nographic")
    else:
        if serial_socket_path is None:
            raise ValueError(
                "serial_socket_path is required when nographic is disabled"
            )
        cmd.extend(
            [
                "-chardev",
                f"socket,id=console0,path={serial_socket_path},server=on,wait=off",
                "-serial",
                "chardev:console0",
                "-monitor",
                "none",
                "-display",
                "none",
            ]
        )

    if initrd_path:
        cmd.extend(["-initrd", str(initrd_path)])

    # Build kernel command line
    if ramdisk_task:
        # Initramfs is the only rootfs: no root=, rdinit is the /init shim.
        # panic=1 + -no-reboot turns a kernel panic (or /init dying) into a
        # prompt QEMU exit instead of a hang until the harness timeout.
        kernel_args = "HOST=aarch64 console=ttyAMA0 rdinit=/init panic=1"
    elif root_mount:
        kernel_args = "HOST=aarch64 console=ttyAMA0 rdinit=/init"
        if onerun_debug:
            kernel_args += " ONERUN_DEBUG=1"
    else:
        kernel_args = f"root={root_device} HOST=aarch64 console=ttyAMA0"
        if rdinit_path:
            kernel_args += f" rdinit={rdinit_path}"
        if init_path:
            kernel_args += f" init={init_path}"
        if onerun_debug:
            # Consumed by the in-guest init/runner to drop into an
            # interactive /bin/sh on the console instead of running a script.
            kernel_args += " ONERUN_DEBUG=1"

    cmd.extend(["-append", kernel_args])

    return cmd


# ---------------------------------------------------------------------------
# Host-side download helpers: the guest has no network, so the host fetches
# into ./share and the guest consumes offline (fetch -> run -> fetch -> run).
# ---------------------------------------------------------------------------

SHARE_DL_DIR = Path("./share/dl")
SHARE_APK_DIR = Path("./share/apk")
SHARE_MODULES_DIR = Path("./share/modules")
APK_REPOS = ("main", "community")
APK_ARCH = "aarch64"
APK_INDEX_MAX_AGE = 24 * 3600


def _alpine_repo_url(repo):
    return f"https://dl-cdn.alpinelinux.org/alpine/latest-stable/{repo}/{APK_ARCH}/"


def _quiet_download(url, dest):
    """Download to ``dest`` atomically (progress goes to stderr, not stdout)."""
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    partial = dest.with_name(dest.name + ".partial")
    request = urllib.request.Request(
        url, headers={"User-Agent": "qemu-vm-skill/1.0"}
    )
    try:
        with urllib.request.urlopen(request, timeout=60) as response, open(
            partial, "wb"
        ) as out:
            shutil.copyfileobj(response, out, 256 * 1024)
        os.replace(partial, dest)
    except Exception:
        if partial.exists():
            partial.unlink()
        raise
    return dest


def fetch_urls(urls, dest_dir=SHARE_DL_DIR):
    """--fetch: download each URL into ./share/dl/<basename>, skip existing.

    Returns a list of result dicts: {"url", "path", "bytes", "status"} where
    status is "downloaded", "cached", or "error: ...".
    """
    dest_dir = Path(dest_dir)
    results = []
    for url in urls:
        name = Path(urllib.parse.urlparse(url).path).name or "download"
        dest = dest_dir / name
        entry = {"url": url, "path": str(dest.resolve()), "bytes": 0, "status": ""}
        if dest.exists():
            entry["status"] = "cached"
        else:
            try:
                _quiet_download(url, dest)
                entry["status"] = "downloaded"
            except Exception as exc:
                entry["status"] = f"error: {exc}"
        if dest.exists():
            entry["bytes"] = dest.stat().st_size
        results.append(entry)
    return results


def _parse_apkindex(text):
    """APKINDEX text -> list of record dicts (single-letter keys)."""
    records = []
    for block in text.split("\n\n"):
        record = {}
        for line in block.splitlines():
            if len(line) > 2 and line[1] == ":":
                record[line[0]] = line[2:]
        if "P" in record:
            records.append(record)
    return records


def _dep_name(dep):
    """'so:libc.musl-aarch64.so.1' / 'python3>=3.12' / 'cmd:sh' -> bare name."""
    return re.split(r"[<>=~]", dep, maxsplit=1)[0]


def load_apk_indexes(refresh=False):
    """Ensure ./share/apk/<repo>/aarch64/APKINDEX.tar.gz exists and parse it.

    Returns (packages, providers):
        packages:  name -> (repo, record)
        providers: provided name -> [(repo, record), ...]
    """
    packages = {}
    providers = {}
    for repo in APK_REPOS:
        repo_dir = SHARE_APK_DIR / repo / APK_ARCH
        index_path = repo_dir / "APKINDEX.tar.gz"
        stale = (
            refresh
            or not index_path.exists()
            or time.time() - index_path.stat().st_mtime > APK_INDEX_MAX_AGE
        )
        if stale:
            _quiet_download(_alpine_repo_url(repo) + "APKINDEX.tar.gz", index_path)
        with tarfile.open(index_path, "r:gz") as tar:
            member = tar.extractfile("APKINDEX")
            text = member.read().decode("utf-8", "replace") if member else ""
        for record in _parse_apkindex(text):
            name = record["P"]
            packages.setdefault(name, (repo, record))
            providers.setdefault(name, []).append((repo, record))
            for prov in record.get("p", "").split():
                providers.setdefault(_dep_name(prov), []).append((repo, record))
    return packages, providers


def resolve_apk_closure(names, packages, providers, already=()):
    """Dependency closure of ``names`` the way apk would pick it (roughly).

    Follows ``D:`` entries, resolving so:/cmd:/pc: and virtual names via
    ``p:`` provides (all candidate providers are fetched when there are
    several). ``!conflict`` entries are ignored. Then
    ``i:`` install_if packages whose conditions are all met get pulled in
    too (apk does this implicitly, e.g. ssl_client, python3-pyc), until
    nothing new appears. ``already`` names packages fetched by earlier runs,
    which count towards install_if conditions like apk's installed world.
    Returns (ordered list of (repo, record), missing names).
    """
    chosen = {}
    missing = []
    already = set(already)
    install_if = [
        (repo, rec) for repo, rec in packages.values() if rec.get("i")
    ]

    def add(queue):
        while queue:
            dep = queue.pop(0)
            if dep.startswith("!"):
                continue
            name = _dep_name(dep)
            if name in chosen:
                continue
            if name in packages:
                hits = [packages[name]]
            else:
                candidates = providers.get(name, [])
                if not candidates:
                    missing.append(dep)
                    continue
                # Several packages may provide the same so:/cmd: name (e.g.
                # isl25 and isl26). apk's tiebreak is not worth replicating:
                # fetch them all, apk installs whichever it prefers.
                hits = candidates
            for hit in hits:
                if hit[1]["P"] in chosen:
                    continue
                chosen[hit[1]["P"]] = hit
                queue.extend(hit[1].get("D", "").split())

    add(list(names))
    while True:
        triggered = [
            rec["P"]
            for _, rec in install_if
            if rec["P"] not in chosen
            and all(
                _dep_name(c) in chosen or _dep_name(c) in already
                for c in rec["i"].split()
            )
        ]
        if not triggered:
            break
        add(triggered)
    return list(chosen.values()), missing


def ensure_apk_static(packages):
    """Extract sbin/apk.static from apk-tools-static into ./share/apk."""
    dest = SHARE_APK_DIR / "apk.static"
    if dest.exists():
        return dest, "cached"
    repo, record = packages["apk-tools-static"]
    filename = f"{record['P']}-{record['V']}.apk"
    apk_path = SHARE_APK_DIR / repo / APK_ARCH / filename
    if not apk_path.exists():
        _quiet_download(_alpine_repo_url(repo) + filename, apk_path)
    with tarfile.open(apk_path, "r:*") as tar:
        member = tar.extractfile("sbin/apk.static")
        if member is None:
            raise RuntimeError("apk-tools-static apk has no sbin/apk.static")
        dest.write_bytes(member.read())
    dest.chmod(0o755)
    return dest, "extracted"


def fetch_apks(names, refresh=False):
    """--fetch-apk: fill the offline repo under ./share/apk for ``names``.

    Downloads the APKINDEX for main+community, the dependency closure of
    ``names``, and apk.static. Returns a summary dict.
    """
    packages, providers = load_apk_indexes(refresh=refresh)
    already = set()
    for repo in APK_REPOS:
        for apk in (SHARE_APK_DIR / repo / APK_ARCH).glob("*.apk"):
            already.add(re.sub(r"-[0-9][^-]*-r[0-9]+\.apk$", "", apk.name))
    wanted = list(names)
    if "busybox" not in wanted:
        wanted.append("busybox")  # sbx-apk seeds it into every fresh rootfs
    closure, missing = resolve_apk_closure(wanted, packages, providers, already)
    apk_static, apk_status = ensure_apk_static(packages)

    downloaded, cached, errors = [], [], []
    total_bytes = 0
    for repo, record in closure:
        filename = f"{record['P']}-{record['V']}.apk"
        dest = SHARE_APK_DIR / repo / APK_ARCH / filename
        total_bytes += int(record.get("S", "0") or 0)
        if dest.exists():
            cached.append(filename)
            continue
        try:
            _quiet_download(_alpine_repo_url(repo) + filename, dest)
            downloaded.append(filename)
        except Exception as exc:
            errors.append(f"{filename}: {exc}")

    return {
        "ok": not missing and not errors,
        "requested": list(names),
        "packages": [f"{r['P']}-{r['V']}" for _, r in closure],
        "downloaded": downloaded,
        "cached": cached,
        "missing": missing,
        "errors": errors,
        "download_bytes": total_bytes,
        "apk_static": f"{apk_static.resolve()} ({apk_status})",
        "repo_dir": str(SHARE_APK_DIR.resolve()),
        "guest_usage": "sbx-apk add " + " ".join(names),
    }


def fetch_pypi(names, dest_dir=Path("./share/wheels"), python_tag="cp314"):
    """--fetch-pypi: download wheels from PyPI into ./share/wheels.

    Picks, per package, a pure-Python wheel (py3-none-any) or a musllinux
    aarch64 wheel for ``python_tag`` (Alpine's python3). Dependencies are not
    resolved; ``requires`` lists them so the caller can fetch them too and
    then `uv pip install --offline --no-index --find-links /mnt/share/wheels`.
    """
    dest_dir = Path(dest_dir)
    results = []
    for spec in names:
        name, _, version = spec.partition("==")
        api = f"https://pypi.org/pypi/{name}/" + (f"{version}/json" if version else "json")
        entry = {"package": spec, "status": "", "path": None, "requires": []}
        try:
            request = urllib.request.Request(
                api, headers={"User-Agent": "qemu-vm-skill/1.0"}
            )
            with urllib.request.urlopen(request, timeout=60) as response:
                info = json.load(response)
            entry["version"] = info["info"]["version"]
            entry["requires"] = [
                r for r in (info["info"].get("requires_dist") or []) if ";" not in r
            ]
            wheels = [u for u in info["urls"] if u["filename"].endswith(".whl")]
            pick = None
            for u in wheels:
                if "py3-none-any" in u["filename"] or "py2.py3-none-any" in u["filename"]:
                    pick = u
                    break
            if pick is None:
                for u in wheels:
                    f = u["filename"]
                    if python_tag in f and "musllinux" in f and "aarch64" in f:
                        pick = u
                        break
            if pick is None:
                entry["status"] = "error: no py3-none-any or musllinux aarch64 wheel"
                entry["available"] = [u["filename"] for u in wheels][:10]
            else:
                dest = dest_dir / pick["filename"]
                entry["path"] = str(dest.resolve())
                if dest.exists():
                    entry["status"] = "cached"
                else:
                    _quiet_download(pick["url"], dest)
                    entry["status"] = "downloaded"
        except Exception as exc:
            entry["status"] = f"error: {exc}"
        results.append(entry)
    return {
        "ok": all(not r["status"].startswith("error") for r in results),
        "wheels": results,
        "dir": str(dest_dir.resolve()),
        "guest_usage": "uv pip install --offline --no-index --find-links /mnt/share/wheels "
        + " ".join(n.partition("==")[0] for n in names),
    }


def fetch_modules(names):
    """--fetch-modules: copy extra kernel modules (e.g. loop overlay squashfs)
    from the cached kernel apk into ./share/modules/<name>.ko.

    Dependencies are NOT resolved; the guest insmods them in the order
    given (modinfo-style deps like 'loop' have none; 'overlay' none).
    """
    apk_candidates = sorted(Path("./tmp").glob("linux-virt-*.apk"))
    if not apk_candidates:
        return {"ok": False, "error": "kernel apk not cached (run --download-kernel)"}
    apk_path = apk_candidates[-1]
    wanted = set(names)
    found = {}
    with tarfile.open(apk_path, "r:*") as tar:
        for entry in tar.getmembers():
            if not entry.isfile() or not entry.name.endswith(".ko.gz"):
                continue
            module = Path(entry.name).name[: -len(".ko.gz")]
            if module in wanted:
                data = tar.extractfile(entry)
                if data is not None:
                    found[module] = gzip.decompress(data.read())
    SHARE_MODULES_DIR.mkdir(parents=True, exist_ok=True)
    for module, data in found.items():
        (SHARE_MODULES_DIR / f"{module}.ko").write_bytes(data)
    missing = sorted(wanted - set(found))
    return {
        "ok": not missing,
        "modules": sorted(found),
        "missing": missing,
        "dir": str(SHARE_MODULES_DIR.resolve()),
        "guest_usage": " && ".join(f"insmod /mnt/share/modules/{m}.ko" for m in names if m in found),
    }


# ---------------------------------------------------------------------------
# Programmatic entry points used by the qemu-vm skill.
# ---------------------------------------------------------------------------


def check_sandbox_preflight(
    disk_path=DEFAULT_DISK_PATH,
    qemu_binary=SANDBOX_QEMU_BINARY,
    version_timeout=5.0,
):
    """Verify the environment has what the QEMU sandbox needs.

    Returns a dict:
        {
            "ok": bool,
            "errors": [str, ...],
            "qemu_path": str or None,
            "qemu_version": str or None,
            "kernel": "Image" | "Image.gz" | None,
            "disk": str or None,
            "disk_metadata": object or None,
            "toybox": str or None,
            "modules": [str, ...],
            "accel": "hvf" | "kvm" | "tcg",
            "accel_args": [str, ...],
        }

    Missing kernel/toybox are not fatal when the auto-downloads can fetch
    them; missing QEMU and (for disk runs) a missing disk are.
    """
    errors = []

    qemu_path = shutil.which(qemu_binary)
    qemu_version = None
    if qemu_path is None:
        errors.append(f"{qemu_binary} not found on PATH (install QEMU or add it to PATH)")
    else:
        try:
            proc = subprocess.run(
                [qemu_path, "--version"],
                capture_output=True,
                text=True,
                timeout=version_timeout,
            )
            if proc.returncode != 0:
                errors.append(
                    f"{qemu_binary} --version exited with {proc.returncode}: "
                    f"{(proc.stderr or proc.stdout).strip() or 'no output'}"
                )
            else:
                qemu_version = (proc.stdout or proc.stderr).splitlines()[0].strip()
        except subprocess.TimeoutExpired:
            errors.append(f"{qemu_binary} --version timed out after {version_timeout}s")
        except OSError as exc:
            errors.append(f"could not execute {qemu_path}: {exc}")

    kernel = find_kernel_image()
    toybox = find_toybox_binary()
    disk = Path(disk_path) if Path(disk_path).is_file() else None
    metadata = load_disk_metadata(disk_path) if disk else None
    accel_args = detect_accel()

    return {
        "ok": not errors,
        "errors": errors,
        "qemu_path": qemu_path,
        "qemu_version": qemu_version,
        "kernel": kernel.name if kernel else None,
        "disk": disk.name if disk else None,
        "disk_metadata": metadata,
        "toybox": toybox.name if toybox else None,
        "modules": sorted(
            p.name for p in MODULE_CACHE_DIR.glob("*.ko")
        )
        if MODULE_CACHE_DIR.is_dir()
        else [],
        "accel": accel_name(accel_args),
        "accel_args": accel_args,
    }


# ---------------------------------------------------------------------------
# Ramdisk task runs (-c / --run-script): the engine behind the skill.
# ---------------------------------------------------------------------------


def _task_failure(message):
    return {"stdout": "", "stderr": message, "exit_code": -1}


def _read_text(path):
    try:
        return Path(path).read_text(errors="replace")
    except OSError:
        return ""


def new_run_dir():
    """Create ./tmp/runs/<stamp>-<pid>, repoint ./tmp/runs/last, prune old."""
    RUNS_DIR.mkdir(parents=True, exist_ok=True)
    run_dir = RUNS_DIR / f"{time.strftime('%Y%m%d-%H%M%S')}-{os.getpid()}"
    run_dir.mkdir()

    last = RUNS_DIR / "last"
    try:
        if last.is_symlink() or last.exists():
            last.unlink()
        last.symlink_to(run_dir.name)
    except OSError:
        pass

    old_runs = sorted(
        p for p in RUNS_DIR.iterdir() if p.is_dir() and not p.is_symlink()
    )
    for old in old_runs[:-RUNS_KEEP]:
        shutil.rmtree(old, ignore_errors=True)

    return run_dir


def normalize_task_script(task_script):
    """Ensure the task is bytes with a shebang and a trailing newline."""
    if isinstance(task_script, str):
        task_script = task_script.encode("utf-8")
    if not task_script.startswith(b"#!"):
        task_script = b"#!/bin/sh\n" + task_script
    if not task_script.endswith(b"\n"):
        task_script += b"\n"
    return task_script


def prepare_task_run(
    task_script, with_9p=True, memory="256", toybox=None, attach=None
):
    """Stage one ramdisk task run without booting.

    Returns ``(cmd, run_dir)`` or ``(None, error_message)``. Never downloads
    anything: missing kernel/toybox/modules are reported so the caller can
    run the explicit --download-* steps.
    """
    kernel = find_kernel_image()
    if kernel is None:
        return None, "sandbox: kernel not found (run --download-kernel)"

    if toybox is not None:
        toybox_path = Path(toybox)
        if not toybox_path.is_file():
            return None, f"sandbox: toybox binary not found: {toybox}"
    else:
        toybox_path = find_toybox_binary()
        if toybox_path is None:
            return None, "sandbox: toybox not found (run --download-toybox)"

    if attach is not None and not Path(attach).is_file():
        return None, f"sandbox: --attach disk not found: {attach}"

    # virtio_blk/ext4/9p are modules; needed for the share and for --attach.
    modules = {}
    if with_9p or attach is not None:
        if MODULE_CACHE_DIR.is_dir():
            for name in GUEST_MODULE_NAMES:
                candidate = MODULE_CACHE_DIR / f"{name}.ko"
                if candidate.is_file():
                    modules[name] = candidate.read_bytes()
        if set(modules) != set(GUEST_MODULE_NAMES):
            return None, "sandbox: guest modules unavailable (run --download-kernel)"

    share_dir, _ = check_directories()
    task_script = normalize_task_script(task_script)

    run_dir = new_run_dir()
    (run_dir / "task.sh").write_bytes(task_script)
    initrd_path = create_oneshot_initramfs(
        toybox_path=toybox_path,
        output_path=run_dir / "initramfs.cpio.gz",
        task_script=task_script,
        with_9p=with_9p,
        modules=modules,
    )

    cmd = build_qemu_command(
        files={"kernel": kernel.absolute()},
        share_dir=share_dir,
        memory=str(memory),
        initrd_path=initrd_path,
        ramdisk_task=True,
        enable_9p_share=with_9p,
        console_log_path=run_dir / "console.log",
        channel_files={name: run_dir / name for name in TASK_CHANNELS},
        attach_disk=attach,
    )
    return cmd, run_dir


def run_task_in_ramdisk(
    task_script, with_9p=True, memory="256", timeout=300, toybox=None, attach=None
):
    """Boot the task ramdisk, run ``task_script``, return a result dict:

        {"stdout": str, "stderr": str, "exit_code": int, "console_log": str}

    ``exit_code`` is the task's exit status; -1 means the harness failed
    (timeout, guest never reported an exit, staging error) and ``stderr``
    ends with a "sandbox: ..." line saying why. The kernel console is never
    part of stdout/stderr -- read ``console_log`` for it.
    """
    cmd, staged = prepare_task_run(
        task_script, with_9p=with_9p, memory=memory, toybox=toybox, attach=attach
    )
    if cmd is None:
        return _task_failure(staged)
    run_dir = staged
    console_log = Path(os.path.abspath(run_dir / "console.log"))

    timed_out = False
    try:
        with open(run_dir / "qemu.log", "wb") as qemu_log:
            qemu_proc = subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=qemu_log,
                stderr=subprocess.STDOUT,
            )
            try:
                qemu_proc.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                timed_out = True
                qemu_proc.terminate()
                try:
                    qemu_proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    qemu_proc.kill()
                    qemu_proc.wait()
    except OSError as exc:
        return {
            "stdout": "",
            "stderr": f"sandbox: could not start QEMU: {exc}",
            "exit_code": -1,
            "console_log": str(console_log),
        }

    stdout = _read_text(run_dir / "stdout")
    stderr = _read_text(run_dir / "stderr")
    exits = re.findall(r"^exit=(\d+)$", _read_text(run_dir / "control"), re.M)

    if timed_out:
        exit_code = -1
        reason = f"sandbox: guest timed out after {timeout}s"
    elif exits:
        exit_code = int(exits[-1])
        reason = None
    else:
        exit_code = -1
        reason = (
            "sandbox: guest did not report an exit code "
            f"(QEMU exited {qemu_proc.returncode})"
        )

    if reason is not None:
        if stderr and not stderr.endswith("\n"):
            stderr += "\n"
        stderr += f"{reason}; see {console_log}\n"

    return {
        "stdout": stdout,
        "stderr": stderr,
        "exit_code": exit_code,
        "console_log": str(console_log),
    }


def run_script_in_sandbox(
    script_abs_path, with_9p=True, memory="256", timeout=300, toybox=None, attach=None
):
    """Run the script file at ``script_abs_path`` in the task ramdisk.

    Same result dict as ``run_task_in_ramdisk``. The file is baked into the
    initramfs, so it does not need to live under ./share.
    """
    script_path = Path(script_abs_path)
    try:
        task_script = script_path.read_bytes()
    except OSError as exc:
        return _task_failure(f"sandbox: cannot read script {script_abs_path}: {exc}")
    return run_task_in_ramdisk(
        task_script,
        with_9p=with_9p,
        memory=memory,
        timeout=timeout,
        toybox=toybox,
        attach=attach,
    )


def _dump_run_logs(run_dir, tail=None):
    """Print console.log (and qemu.log) to stderr, optionally only the tail."""
    for name in ("qemu.log", "console.log"):
        text = _read_text(Path(run_dir) / name)
        if not text.strip():
            continue
        lines = text.splitlines()
        shown = lines[-tail:] if tail is not None and len(lines) > tail else lines
        header = f"--- {run_dir}/{name}"
        if len(shown) < len(lines):
            header += f" (last {len(shown)} of {len(lines)} lines)"
        print(header + " ---", file=sys.stderr)
        print("\n".join(shown), file=sys.stderr)


def run_preflight_cli(disk_path):
    result = check_sandbox_preflight(disk_path=disk_path)
    print(json.dumps(result, indent=2))
    return 0 if result["ok"] else 1


def run_task_cli(
    task_script,
    with_9p=True,
    memory="256",
    timeout=300,
    toybox=None,
    as_json=False,
    verbose=False,
    dry_run=False,
    attach=None,
):
    """CLI front-end for -c / --run-script.

    Default: task stdout -> our stdout, task stderr -> our stderr, exit code
    mirrored. ``as_json`` prints the result dict as one JSON object instead.
    The kernel console is only shown (on stderr) with ``verbose`` or when
    the harness itself failed.
    """
    if dry_run:
        cmd, staged = prepare_task_run(
            task_script, with_9p=with_9p, memory=memory, toybox=toybox, attach=attach
        )
        if cmd is None:
            print(staged, file=sys.stderr)
            return 1
        print(" ".join(str(c) for c in cmd))
        print(
            f"Dry run - not executing. Run dir: {Path(os.path.abspath(staged))}",
            file=sys.stderr,
        )
        return 0

    result = run_task_in_ramdisk(
        task_script,
        with_9p=with_9p,
        memory=memory,
        timeout=timeout,
        toybox=toybox,
        attach=attach,
    )
    harness_failed = result["exit_code"] == -1
    console_log = result.get("console_log")

    if console_log and (verbose or harness_failed):
        _dump_run_logs(Path(console_log).parent, tail=None if verbose else 40)

    if as_json:
        print(json.dumps(result))
    else:
        sys.stdout.write(result["stdout"])
        sys.stdout.flush()
        sys.stderr.write(result["stderr"])
        sys.stderr.flush()

    if harness_failed:
        return 1
    return max(0, min(255, result["exit_code"]))


def bootstrap_disk(disk_path, memory, timeout, output_dir=Path("./tmp")):
    """Create a bootstrapped toybox one-run disk image from scratch.

    Refuses to overwrite an existing disk. Requires (or fetches) the kernel,
    toybox, the 9p modules, and the e2fsprogs apk payload; then formats the
    disk inside a headless QEMU boot.
    """
    disk_file = Path(disk_path)
    if disk_file.exists():
        print(f"Error: refusing to overwrite existing disk: {disk_file}", file=sys.stderr)
        sys.exit(1)

    kernel = find_kernel_image()
    if kernel is None:
        print("Kernel image missing; fetching the Alpine linux-virt apk...")
        download_kernel_from_apk()
        kernel = find_kernel_image()
        if kernel is None:
            print("Error: kernel still missing after download", file=sys.stderr)
            sys.exit(1)

    toybox_path = resolve_toybox_binary_path()
    modules = load_cached_9p_modules()
    if not modules:
        print("Error: 9p modules unavailable; bootstrap aborted", file=sys.stderr)
        sys.exit(1)

    e2fs_payload = fetch_e2fsprogs_payload()
    initrd_path = create_toybox_initramfs(
        toybox_path=toybox_path,
        output_dir=output_dir,
        modules=modules,
        e2fs_payload=e2fs_payload,
        bootstrap=True,
        install=True,
    )
    print(f"Prepared bootstrap initramfs: {initrd_path}")

    share_dir, tmp_dir = check_directories()
    marker = tmp_dir / ".bootstrap-ok"
    if marker.exists():
        try:
            marker.unlink()
        except OSError:
            pass
    qmp_socket = build_default_qmp_socket_path()
    if qmp_socket.exists():
        try:
            qmp_socket.unlink()
        except OSError:
            pass

    print(f"Creating empty disk: {disk_file} ({DEFAULT_DISK_SIZE})")
    subprocess.run(
        ["qemu-img", "create", "-f", "qcow2", str(disk_file), DEFAULT_DISK_SIZE],
        check=True,
        capture_output=True,
    )

    cmd = build_qemu_command(
        files={"kernel": kernel.absolute(), "disk": disk_file.absolute()},
        share_dir=share_dir,
        qmp_socket_path=qmp_socket,
        serial_socket_path=None,
        nographic=True,
        memory=memory,
        initrd_path=initrd_path,
        root_device="/dev/vda",
        rdinit_path="/install-mount",
    )

    print("\nQEMU command:")
    print(" ".join(str(c) for c in cmd))
    print()

    print("Starting QEMU for disk bootstrap...")
    exit_code = run_qemu_with_qmp(
        cmd,
        qmp_socket,
        None,
        timeout=timeout,
        quiet=True,
    )
    cleanup_socket_file(qmp_socket)

    if exit_code != 0:
        print(
            f"Error: bootstrap QEMU exited with {exit_code}; removing partial disk",
            file=sys.stderr,
        )
        try:
            disk_file.unlink()
        except OSError:
            pass
        sys.exit(1)

    # Pedantic verification: (1) read the first 4KiB through qemu-img and
    # check the ext4 superblock magic (0xEF53 at offset 0x438); (2) the
    # installer reports success via a marker file on the 9p share.
    superblock_probe = output_dir / "bootstrap-superblock.raw"
    marker = share_dir / "tmp" / ".bootstrap-ok"
    try:
        subprocess.run(
            [
                "qemu-img", "dd",
                "-f", "qcow2", "-O", "raw",
                f"if={disk_file}",
                f"of={superblock_probe}",
                "bs=4096", "count=1",
            ],
            check=True,
            capture_output=True,
        )
        block = superblock_probe.read_bytes()
        if len(block) < 0x43A or block[0x438:0x43A] != b"\x53\xEF":
            raise RuntimeError("ext4 superblock magic not found after bootstrap")
        print("Verified ext4 superblock on the bootstrapped disk.")
        if not marker.is_file():
            raise RuntimeError(
                "bootstrap marker missing on the 9p share "
                "(installer did not complete)"
            )
        print("Verified installer success marker on the share.")
        marker.unlink()
    except (subprocess.CalledProcessError, RuntimeError, OSError) as exc:
        print(f"Error: bootstrap verification failed: {exc}", file=sys.stderr)
        try:
            disk_file.unlink()
        except OSError:
            pass
        try:
            superblock_probe.unlink()
        except OSError:
            pass
        sys.exit(1)
    finally:
        if superblock_probe.exists():
            try:
                superblock_probe.unlink()
            except OSError:
                pass

    metadata = write_disk_metadata(
        disk_file, kind="toybox-onerun", root_device="/dev/vda", init_path="/sbin/init"
    )
    print(f"Bootstrap complete: {disk_file}")
    print(json.dumps(metadata, indent=2))
    return 0


# ---------------------------------------------------------------------------
# Guided steps (--guide). Documentation as a tool call for small models:
# each step is a goal, one concrete RUN command (absolute paths, nothing to
# substitute), what to EXPECT, failure branches, and the NEXT call. Printing
# a step boots nothing; it is pure text.
# ---------------------------------------------------------------------------


def guide_steps(home, script, examples_dir):
    """The --guide step texts, keyed by step id."""
    H = home
    S = script
    E = examples_dir
    D = H / "share" / "dl" / "bootcamp.qcow2"
    T = H / "share" / "tmp"
    DL = H / "share" / "dl"
    # Every printed sandbox.py command carries --home so the next process
    # uses the same VM home even when QEMU_VM_HOME is unset.
    PY = (
        f"python3 {shlex.quote(str(S))} --home {shlex.quote(str(H))}"
    )
    Qs = shlex.quote
    return {
        "index": f"""qemu-vm guide -- step-by-step workflows for small models.

Ask for one step at a time:
    {PY} --guide <step-id>

Steps:
  start        choose the path: quick C compile, or full bootable disk
  preflight    check the host environment (once per machine)
  fetch        host downloads the Alpine packages the guest installs offline
  gcc-quick    compile and run the C factorial example in the sandbox (no disk)
  disk-create  create the empty bootable disk image
  disk-build   put the shell, the base layout and an init on the disk
  disk-verify  boot the disk once; verify that / and /tmp are on it
  disk-gcc     install the C compiler into the disk
  disk-hello   boot the disk and compile hello world with its own gcc
  done         what you have now and how to reuse it
  troubleshoot triage a failed run

Rules that apply to every step:
  1. Run exactly the RUN command shown. Do not edit, shorten or improvise it.
  2. Check EXPECT before moving on. Never report output you did not see.
  3. On any failure, call --guide troubleshoot before retrying.
""",
        "start": f"""GOAL: pick the workflow.

CHOICE A -- the user only wants to compile and run C in the sandbox.
  No disk involved. Path: preflight -> fetch -> gcc-quick
  (example 13: 20! factorial).

CHOICE B -- the user wants a bootable qemu disk that contains the shell,
  the C compiler, and / and /tmp, with a hello world compiled while booted
  from that disk. Path: preflight -> fetch -> disk-create -> disk-build ->
  disk-verify -> disk-gcc -> disk-hello.

Doing A first as a sanity check is allowed and cheap (~1 boot + one fetch).
Do not run B's steps before preflight and fetch have succeeded.

NEXT: {PY} --guide preflight
""",
        "preflight": f"""GOAL: confirm QEMU, kernel and toybox are ready on this host. Once per machine.

RUN:
    {PY} --preflight

EXPECT: a JSON report whose "kernel" and "toybox" fields are filenames
(typically "Image" and "toybox-aarch64") or null when missing, plus
"qemu_path" / "qemu_version" for QEMU and "accel" (`hvf`, `kvm`, or
`tcg`). "ok": false only when QEMU itself is missing.

IF QEMU is missing or "ok": false ->
    install qemu with aarch64 support (macOS: brew install qemu;
    Debian/Ubuntu: apt install qemu-system-arm), then rerun this step.
IF "kernel" or "toybox" is null ->
    {PY} --download-kernel
    {PY} --download-toybox
    then rerun this step.

NEXT: {PY} --guide fetch
""",
        "fetch": f"""GOAL: the host downloads the Alpine packages the guest installs offline.
Cached: reruns are cheap. Total ~70 MB, first time only.

RUN:
    {PY} --fetch-apk e2fsprogs alpine-baselayout busybox gcc musl-dev

EXPECT: one JSON object where "fetch_apk" has "ok": true and "missing": [].

IF "ok": false or "errors" is non-empty ->
    read the errors. If it looks like a stale index, retry once with
    --refresh-index added to the same command. Do not retry more than once.

CHOICE A next: {PY} --guide gcc-quick
CHOICE B next: {PY} --guide disk-create
""",
        "gcc-quick": f"""GOAL: compile and run the C factorial example (20!) in the task ramdisk (no disk).

RUN:
    {PY} --run-script {Qs(str(E / "13-compile-c.sh"))} --timeout 300 --memory 512

EXPECT: exit_code 0 and stdout containing "20! = 2432902008176640000".

DONE with choice A.
IF exit_code is -1, or anything else goes wrong ->
    {PY} --guide troubleshoot
For choice B ->
    {PY} --guide disk-create
""",
        "disk-create": f"""GOAL: an empty 512 MB qcow2 image at {D}.

RUN:
    mkdir -p {Qs(str(DL))}
    qemu-img create -f qcow2 {Qs(str(D))} 512M

EXPECT: "Formatting '<path>', fmt=qcow2 size=536870912".

IF the file already exists ->
    reuse it only when a previous disk-build succeeded. Otherwise delete
    it first (rm the .qcow2 and its .json sidecar) and run this step again.

NEXT: {PY} --guide disk-build
""",
        "disk-build": f"""GOAL: a whole-disk ext4 filesystem with a busybox shell, the Alpine base
layout, /tmp as a real directory on the disk (both / and /tmp live in the
image), and a /sbin/init that can run one script per boot.

RUN:
    {PY} --run-script {Qs(str(E / "15-bootcamp-disk.sh"))} --attach {Qs(str(D))} --timeout 300

EXPECT: exit_code 0 and stdout ending with "bootcamp disk ready"; the
sidecar {D}.json now exists on the host.

IF exit_code 2 and "no /dev/vda" -> the --attach path was wrong; rerun with
    the path shown above, exactly as printed.
IF exit_code 1 with apk errors -> the fetch step did not complete; go back
    to --guide fetch, then rerun this step.

NEXT: {PY} --guide disk-verify
""",
        "disk-verify": f"""GOAL: first boot from the disk. Proves the shell works and that / and /tmp
live on the qemu disk (ext4 on /dev/vda), not in a ramdisk.

RULE: the disk boots the ONE .sh in {T}. Clean out old scripts first.

RUN:
    rm -f {Qs(str(T))}/*.sh
    cp {Qs(str(E / "16-bootcamp-verify.sh"))} {Qs(str(T))}/
    {PY} --disk {Qs(str(D))}

EXPECT: the terminal console ends with "BOOTCAMP VERIFY OK", and the host
file {T}/bootcamp-result.txt contains "root:" and "ext4" on the same line,
plus "tmp:" showing /tmp on the same filesystem as /.

IF the host prints "Error: Expected exactly one *.sh in ./share/tmp for one-run boot" ->
    list {T}; remove extra .sh files so exactly one remains; rerun.
IF a kernel panic, "root-mount:" error, or no output at all ->
    check that {D}.json exists and contains "root": "/dev/vda";
    if it is missing or wrong, redo --guide disk-build.

NEXT: {PY} --guide disk-gcc
""",
        "disk-gcc": f"""GOAL: install gcc and musl-dev INTO the disk, so the disk has its own
C compiler. This unpacks ~70 MB of packages into the image; it can take a
minute.

RUN:
    {PY} --run-script {Qs(str(E / "17-bootcamp-gcc.sh"))} --attach {Qs(str(D))} --timeout 600

EXPECT: exit_code 0 and stdout "gcc installed in the bootcamp disk".

IF exit_code 1 and the apk log mentions missing package files -> rerun
    --guide fetch, then this step.
IF exit_code 2 "no /dev/vda" -> the --attach path was wrong; see disk-build.

NEXT: {PY} --guide disk-hello
""",
        "disk-hello": f"""GOAL: boot the disk and compile hello world with the compiler that lives
on the disk. /tmp/hello and /tmp/hello.c end up on the disk itself.

RUN:
    rm -f {Qs(str(T))}/*.sh
    cp {Qs(str(E / "18-bootcamp-hello.sh"))} {Qs(str(T))}/
    {PY} --disk {Qs(str(D))} --memory 512

EXPECT: the terminal console ends with "BOOTCAMP HELLO OK", and
{T}/bootcamp-result.txt contains "hello from the bootcamp disk" plus the
/tmp/hello binary listing.

DONE with choice B.
IF the host prints "Error: Expected exactly one *.sh in ./share/tmp for one-run boot" ->
    list {T}; remove extra .sh files so exactly one remains; rerun.
IF stdout or the result file says "BUILD FAILED" -> disk-gcc did not
    complete; redo --guide disk-gcc, then this step.
IF anything else -> --guide troubleshoot.

NEXT: {PY} --guide done
""",
        "done": f"""WHAT YOU HAVE: {D} -- a bootable qemu disk: ext4 root with a busybox
shell, gcc and musl-dev installed, and / and /tmp living on the disk.

Reuse it:
  - run one script on it:
        rm -f {Qs(str(T))}/*.sh
        cp YOUR-SCRIPT.sh {Qs(str(T))}/
        {PY} --disk {Qs(str(D))}
  - interactive shell on the serial console (Ctrl-] powers off):
        {PY} --disk {Qs(str(D))} --shell
  - snapshot before risky work:
        {PY} --disk {Qs(str(D))} --snapshot NAME
  - more packages into the disk: copy the pattern of
    {E}/17-bootcamp-gcc.sh (a --attach run, then
    SBX_ROOT=/mnt/disk sbx-apk add PKG...), or rerun --guide disk-gcc
    with more packages.
""",
        "troubleshoot": f"""Read this once, then fix and rerun ONLY the failed step.

1. exit_code == -1 -> the harness failed, not the task. stderr ends with
   "sandbox: <reason>; see <path>/console.log". Read that console.log (its
   last 40 lines are printed to stderr as well). Common causes: --timeout
   too small (raise it once, do not loop); kernel or toybox missing (run
   --download-kernel / --download-toybox on the host).
2. exit_code 127, "not found" in the guest -> a package was never fetched.
   Rerun --guide fetch.
3. Host error "Error: Expected exactly one *.sh in ./share/tmp for one-run boot"
   -> the disk boots the single .sh in {T}. Keep exactly one there.
4. Disk boot panics at switch_root or "bad init" -> the sidecar {D}.json
   is missing or wrong; redo --guide disk-build.
5. Console output looks garbled or truncated -> the console is the guest's
   serial line; steps 16 and 18 also copy their results to
   {T}/bootcamp-result.txt -- read that file on the host instead.
6. "no /dev/vda" in a --run-script run -> you forgot --attach, or the image
   path does not exist. The image is never created for you: use
   --guide disk-create.
""",
    }


def run_guide(topic, home):
    """Print one --guide step (or the list). Returns a process exit code."""
    script = Path(__file__).resolve()
    examples_dir = script.parent.parent / "examples"
    steps = guide_steps(home, script, examples_dir)
    if topic not in steps:
        print(f"unknown guide step: {topic}\n")
        print(steps["index"])
        return 2
    print(steps[topic])
    return 0


# ---------------------------------------------------------------------------
# CLI.
# ---------------------------------------------------------------------------


def main():
    parser = argparse.ArgumentParser(
        description="Run a script in QEMU with isolated environment.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  # Environment check (JSON)
  %(prog)s --preflight

  # Fetch Alpine kernel + 9p modules (one apk, ~41MB)
  %(prog)s --download-kernel

  # Fetch the static aarch64 toybox
  %(prog)s --download-toybox

  # Create sandbox.qcow2 from scratch (toybox one-run rootfs)
  %(prog)s --bootstrap-disk

  # Ad-hoc command in the task ramdisk: raw stdout/stderr, exit code mirrored
  %(prog)s -c "uname -a && echo done"

  # Headless: run one script file and print JSON results
  %(prog)s --run-script ./share/tmp/demo.sh

  # Debug: show the guest console log too (always saved in tmp/runs/last/)
  %(prog)s -c "..." -v

  # Interactive shell on the serial console (Ctrl-] detaches / powers off)
  %(prog)s --shell

  # Patch a user-provided systemd rootfs image with the one-run service
  %(prog)s --install

Note: exactly one *.sh script in ./share/tmp for disk one-run boots.
Kernel ./Image (or ./Image.gz) must be in the VM home directory
(--home, default ~/.qemu-vm). Input file arguments are resolved against
the current directory. No external dependencies required.
        """,
    )

    parser.add_argument(
        "--disk",
        default="sandbox.qcow2",
        metavar="FILE",
        help="Path to QEMU disk image (default: sandbox.qcow2)",
    )

    parser.add_argument(
        "--memory",
        default="256",
        metavar="MB",
        help="Memory allocation in MB (default: 256)",
    )

    parser.add_argument(
        "--run-script",
        metavar="FILE",
        help="Headless: run one script in the task ramdisk and print JSON results",
    )

    parser.add_argument(
        "--timeout",
        type=int,
        default=300,
        metavar="SEC",
        help="Timeout in seconds for -c, --run-script and --bootstrap-disk (default: 300)",
    )

    parser.add_argument(
        "--json",
        action="store_true",
        help="With -c: print {stdout, stderr, exit_code, console_log} JSON instead of raw output",
    )

    parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="With -c/--run-script: also dump the guest console log to stderr",
    )

    parser.add_argument(
        "--attach",
        metavar="IMAGE",
        help=(
            "With -c/--run-script: attach a raw/qcow2 disk image as /dev/vda "
            "in the guest (create one with: qemu-img create -f qcow2 FILE 1G)"
        ),
    )

    parser.add_argument(
        "--fetch",
        nargs="+",
        metavar="URL",
        help="Host-side: download URLs into ./share/dl/ for the (offline) guest; prints JSON",
    )

    parser.add_argument(
        "--fetch-apk",
        nargs="+",
        metavar="PKG",
        help=(
            "Host-side: download Alpine packages (+ dependency closure) and "
            "apk.static into ./share/apk/ so the guest can `sbx-apk add PKG`; prints JSON"
        ),
    )

    parser.add_argument(
        "--fetch-pypi",
        nargs="+",
        metavar="PKG[==VER]",
        help=(
            "Host-side: download pure-Python / musllinux-aarch64 wheels from PyPI "
            "into ./share/wheels/ for offline `uv pip install`; prints JSON"
        ),
    )

    parser.add_argument(
        "--refresh-index",
        action="store_true",
        help="With --fetch-apk: re-download the APKINDEX even if it is fresh",
    )

    parser.add_argument(
        "--fetch-modules",
        nargs="+",
        metavar="MOD",
        help=(
            "Host-side: copy extra kernel modules (e.g. loop overlay squashfs) "
            "from the cached kernel apk into ./share/modules/; prints JSON"
        ),
    )

    parser.add_argument(
        "--preflight",
        action="store_true",
        help="Check the environment and print a JSON report",
    )

    parser.add_argument(
        "--install",
        action="store_true",
        help="Create a preinstall snapshot, then patch a systemd rootfs image with one-run files.",
    )

    parser.add_argument(
        "--bootstrap-disk",
        action="store_true",
        help="Create sandbox.qcow2 from scratch with a toybox one-run rootfs.",
    )

    parser.add_argument(
        "--ramdisk-shell",
        action="store_true",
        help="Boot a toybox initramfs shell on the serial console (no rootfs, no services).",
    )

    parser.add_argument(
        "--snapshot",
        metavar="NAME",
        help="Create a QEMU disk snapshot with given name before running",
    )

    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print the QEMU command without executing it",
    )

    parser.add_argument(
        "--qmp-socket",
        metavar="PATH",
        help="QMP UNIX socket path (default: ./tmp/qmp-<pid>-<time>.sock)",
    )

    parser.add_argument(
        "--serial-socket",
        metavar="PATH",
        help="Serial UNIX socket path used for ttyAMA0 console (default: ./tmp/serial-<pid>-<time>.sock)",
    )

    parser.add_argument(
        "--nographic",
        action="store_true",
        help="Use QEMU -nographic mode instead of serial UNIX socket relay",
    )

    parser.add_argument(
        "--shell",
        action="store_true",
        help="Boot into an interactive /bin/sh on the serial console (ONERUN_DEBUG=1).",
    )

    parser.add_argument(
        "--download-kernel",
        action="store_true",
        help="Download the Alpine linux-virt apk (kernel + 9p modules) if not already present.",
    )

    parser.add_argument(
        "--kernel-apk",
        metavar="URL",
        help="URL of a linux-virt apk to use instead of the resolved default.",
    )

    parser.add_argument(
        "-c",
        "--oneshot",
        metavar="CMD",
        help="Run CMD as a shell script in the task ramdisk (no disk image required).",
    )

    parser.add_argument(
        "--toybox",
        metavar="FILE",
        help="Path to the aarch64 toybox binary used by ramdisk modes.",
    )

    parser.add_argument(
        "--download-toybox",
        action="store_true",
        help="Download a prebuilt aarch64 toybox to ./toybox-aarch64 if not already present.",
    )

    parser.add_argument(
        "--guide",
        nargs="?",
        const="index",
        metavar="STEP",
        help=(
            "Print one step of the guided workflow for small models "
            "(start, preflight, fetch, gcc-quick, disk-create, disk-build, "
            "disk-verify, disk-gcc, disk-hello, done, troubleshoot). "
            "Without STEP: print the step list. Boots nothing."
        ),
    )

    parser.add_argument(
        "--no-9p",
        dest="no_9p",
        action="store_true",
        help=(
            "Skip exposing ./share to the guest via 9p. Only valid with "
            "-c/--run-script; trims the QEMU 9p device and the in-guest mount "
            "for a faster boot when the task does not need /mnt/share."
        ),
    )

    parser.add_argument(
        "--home",
        metavar="DIR",
        default=None,
        help=(
            "Working directory for ./share, ./tmp, ./Image and disks "
            "(default: $QEMU_VM_HOME or ~/.qemu-vm). The script can live "
            "anywhere; all state lives here."
        ),
    )

    args = parser.parse_args()

    # All state (share, tmp, Image, disks) lives under --home; input file
    # paths are resolved against the invocation directory first so they
    # keep working no matter where the script is called from.
    home = Path(
        args.home or os.environ.get("QEMU_VM_HOME") or "~/.qemu-vm"
    ).expanduser()
    home.mkdir(parents=True, exist_ok=True)
    for attr in ("run_script", "attach", "toybox", "disk"):
        value = getattr(args, attr, None)
        if value and not os.path.isabs(value):
            setattr(args, attr, str(Path.cwd() / value))
    os.chdir(home)

    task_mode = args.oneshot is not None or args.run_script is not None

    modes = [
        args.run_script is not None,
        args.preflight,
        args.install,
        args.bootstrap_disk,
        args.ramdisk_shell,
        args.oneshot is not None,
        args.shell,
        args.guide is not None,
    ]
    if sum(bool(m) for m in modes) > 1:
        parser.error(
            "--run-script, --preflight, --install, --bootstrap-disk, "
            "--ramdisk-shell, --oneshot, --shell, and --guide are mutually exclusive"
        )

    if args.guide is not None:
        guide_conflicts = []
        if args.fetch:
            guide_conflicts.append("--fetch")
        if args.fetch_apk:
            guide_conflicts.append("--fetch-apk")
        if args.fetch_pypi:
            guide_conflicts.append("--fetch-pypi")
        if args.fetch_modules:
            guide_conflicts.append("--fetch-modules")
        if args.refresh_index:
            guide_conflicts.append("--refresh-index")
        if args.download_kernel:
            guide_conflicts.append("--download-kernel")
        if args.download_toybox:
            guide_conflicts.append("--download-toybox")
        if args.json:
            guide_conflicts.append("--json")
        if args.verbose:
            guide_conflicts.append("--verbose")
        if args.attach:
            guide_conflicts.append("--attach")
        if args.no_9p:
            guide_conflicts.append("--no-9p")
        if args.dry_run:
            guide_conflicts.append("--dry-run")
        if args.snapshot:
            guide_conflicts.append("--snapshot")
        if guide_conflicts:
            parser.error(
                "--guide cannot be combined with " + ", ".join(guide_conflicts)
            )
        return run_guide(args.guide, home)

    if args.download_kernel and (
        args.install or args.bootstrap_disk or args.shell or args.ramdisk_shell
    ):
        parser.error(
            "--download-kernel cannot be combined with --install, "
            "--bootstrap-disk, --ramdisk-shell, or --shell"
        )

    if (task_mode or args.ramdisk_shell) and args.snapshot:
        parser.error("-c/--run-script/--ramdisk-shell do not use the disk image, so --snapshot is meaningless")

    if args.no_9p and not task_mode:
        parser.error(
            "--no-9p is only valid with -c/--run-script; other modes need the 9p share"
        )

    if (args.json or args.verbose or args.attach) and not task_mode:
        parser.error("--json, --verbose and --attach only apply to -c/--run-script")

    if args.preflight:
        return run_preflight_cli(args.disk)

    if args.fetch or args.fetch_apk or args.fetch_pypi or args.fetch_modules:
        results = {}
        try:
            if args.fetch:
                results["fetch"] = fetch_urls(args.fetch)
            if args.fetch_apk:
                results["fetch_apk"] = fetch_apks(args.fetch_apk, refresh=args.refresh_index)
            if args.fetch_pypi:
                results["fetch_pypi"] = fetch_pypi(args.fetch_pypi)
            if args.fetch_modules:
                results["fetch_modules"] = fetch_modules(args.fetch_modules)
        except Exception as exc:
            results["error"] = f"{type(exc).__name__}: {exc}"
        print(json.dumps(results, indent=2))
        ok = "error" not in results and all(
            r.get("ok", True) if isinstance(r, dict) else all(
                e["status"] != "error" and not e["status"].startswith("error") for e in r
            )
            for r in results.values()
        )
        return 0 if ok else 1

    if args.download_kernel:
        download_kernel_from_apk(args.kernel_apk)
        print()
        return 0

    if args.download_toybox:
        download_toybox()
        print()
        return 0

    if task_mode:
        if args.run_script is not None:
            try:
                task_script = Path(args.run_script).read_bytes()
            except OSError as exc:
                print(
                    json.dumps(
                        _task_failure(
                            f"sandbox: cannot read script {args.run_script}: {exc}"
                        )
                    )
                )
                return 1
            as_json = True
        else:
            task_script = args.oneshot
            as_json = args.json
        return run_task_cli(
            task_script,
            with_9p=not args.no_9p,
            memory=args.memory,
            timeout=args.timeout,
            toybox=args.toybox,
            as_json=as_json,
            verbose=args.verbose,
            dry_run=args.dry_run,
            attach=args.attach,
        )

    if args.bootstrap_disk:
        return bootstrap_disk(args.disk, args.memory, args.timeout)

    # Everything below needs the share dir.
    share_dir, tmp_dir = check_directories()
    print(f"Share directory: {share_dir.absolute()}")
    print(f"Scratch directory: {tmp_dir.absolute()}")

    onerun_debug = args.shell or os.environ.get("ONERUN_DEBUG") == "1"
    if onerun_debug:
        print("ONERUN_DEBUG=1: guest will drop to /bin/sh on serial console.")

    # Normal one-run mode requires exactly one shell script in ./share/tmp.
    if not args.install and not args.ramdisk_shell and not onerun_debug:
        script_path = check_onerun_script(tmp_dir)
        print(f"One-run script: {script_path.absolute()}")

    print("Checking for required files...")
    kernel = find_kernel_image()
    if kernel is None:
        print(
            "Error: Missing required file: Image (or Image.gz). "
            "Run --download-kernel first.",
            file=sys.stderr,
        )
        sys.exit(1)
    files = {"kernel": kernel.absolute()}
    print(f"Kernel: {files['kernel']}")

    if args.ramdisk_shell:
        print("Disk: (none - boots from initramfs)")
    else:
        disk_file = Path(args.disk)
        if not disk_file.is_file():
            print(f"Error: Missing required file: {args.disk}", file=sys.stderr)
            sys.exit(1)
        files["disk"] = disk_file.absolute()
        print(f"Disk: {files['disk']}")

    metadata = load_disk_metadata(args.disk) if "disk" in files else None
    root_device = metadata.get("root", "/dev/vda2") if metadata else "/dev/vda2"
    init_path = metadata.get("init", "/sbin/init") if metadata else None

    initrd_path = None
    rdinit_path = None
    root_mount = False

    # Disk boots go through the root-mount initramfs (the Alpine virt kernel
    # ships ext4 as a module, so the kernel cannot mount the rootfs alone).
    if "disk" in files and not args.install:
        toybox_path = resolve_toybox_binary_path(args.toybox)
        modules = load_cached_9p_modules()
        initrd_path = create_toybox_initramfs(
            toybox_path=toybox_path,
            output_dir=Path("./tmp"),
            modules=modules,
            root_mount=True,
            root_device=root_device,
            init_path=init_path or "/sbin/init",
        )
        root_mount = True
        print(f"Prepared root-mount initramfs: {initrd_path}")

    # For install mode, create a rollback snapshot first
    if args.install:
        install_snapshot_name = f"preinstall-{int(time.time())}-{os.getpid()}"
        create_snapshot(files["disk"], install_snapshot_name)
        print(f"Automatic install snapshot: {install_snapshot_name}")
        print()

    # --install and --ramdisk-shell: toybox initramfs payloads.
    if args.install:
        toybox_path = resolve_toybox_binary_path(args.toybox)
        modules = load_cached_9p_modules()
        initrd_path = create_toybox_initramfs(
            toybox_path=toybox_path,
            output_dir=Path("./tmp"),
            modules=modules,
            install=True,
        )
        rdinit_path = "/install-mount"
        print(f"Using toybox binary: {toybox_path.absolute()}")
        print(f"Prepared install initramfs: {initrd_path}")
        print()
    elif args.ramdisk_shell:
        toybox_path = resolve_toybox_binary_path(args.toybox)
        initrd_path = create_toybox_initramfs(
            toybox_path=toybox_path,
            output_dir=Path("./tmp"),
        )
        rdinit_path = "/bin/sh"
        print(f"Using toybox binary: {toybox_path.absolute()}")
        print(f"Prepared ramdisk initramfs: {initrd_path}")
        print()

    # Create additional snapshot if requested
    if args.snapshot:
        create_snapshot(files["disk"], args.snapshot)
        print()

    # Build QEMU command
    qmp_socket_path = (
        Path(args.qmp_socket) if args.qmp_socket else build_default_qmp_socket_path()
    )
    serial_socket_path = None
    if not args.nographic:
        serial_socket_path = (
            Path(args.serial_socket)
            if args.serial_socket
            else build_default_serial_socket_path()
        )

    qmp_socket_path.parent.mkdir(parents=True, exist_ok=True)
    if serial_socket_path is not None:
        serial_socket_path.parent.mkdir(parents=True, exist_ok=True)

    if qmp_socket_path.exists():
        qmp_socket_path.unlink()
    if serial_socket_path is not None and serial_socket_path.exists():
        serial_socket_path.unlink()

    print(f"QMP socket: {qmp_socket_path.absolute()}")
    if serial_socket_path is not None:
        print(f"Serial socket: {serial_socket_path.absolute()}")
    else:
        print("Console mode: -nographic")

    cmd = build_qemu_command(
        files=files,
        share_dir=share_dir,
        qmp_socket_path=qmp_socket_path,
        serial_socket_path=serial_socket_path,
        nographic=args.nographic,
        memory=args.memory,
        initrd_path=initrd_path,
        onerun_debug=onerun_debug,
        root_device=root_device,
        init_path=init_path,
        rdinit_path=rdinit_path,
        root_mount=root_mount,
    )

    print("\nQEMU command:")
    print(" ".join(str(c) for c in cmd))
    print()

    if args.dry_run:
        print("Dry run - not executing.")
        return 0

    # Run QEMU
    print("Starting QEMU...")
    print("=" * 60)
    try:
        return run_qemu_with_qmp(cmd, qmp_socket_path, serial_socket_path)
    except Exception as e:
        print(f"\nError running QEMU: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())

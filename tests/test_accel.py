#!/usr/bin/env python3
"""Platform cases for sandbox.py accelerator selection.

These tests mock host OS, CPU architecture, and /dev/kvm access so they
run on any machine. They do not boot a guest.
"""

import importlib.util
import unittest
from pathlib import Path
from unittest.mock import patch

SANDBOX_PATH = Path(__file__).resolve().parents[1] / "scripts" / "sandbox.py"
SPEC = importlib.util.spec_from_file_location("sandbox", SANDBOX_PATH)
sandbox = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(sandbox)

HVF_ARGS = ["-accel", "hvf", "-cpu", "host"]
KVM_ARGS = ["-accel", "kvm", "-cpu", "host"]
TCG_ARGS = ["-cpu", "cortex-a57"]


def _accel(system, machine, kvm_readable=False, kvm_writable=False):
    def fake_access(path, mode):
        if path != sandbox.KVM_DEVICE:
            return False
        if mode == sandbox.os.R_OK:
            return kvm_readable
        if mode == sandbox.os.W_OK:
            return kvm_writable
        return False

    with (
        patch.object(sandbox.platform, "system", return_value=system),
        patch.object(sandbox.platform, "machine", return_value=machine),
        patch.object(sandbox.os, "access", side_effect=fake_access),
    ):
        args = sandbox.detect_accel()
        return {
            "args": args,
            "name": sandbox.accel_name(args),
            "machine": sandbox.qemu_machine_type(args),
        }


class DetectAccelTests(unittest.TestCase):
    def test_apple_silicon_uses_hvf(self):
        for machine in ("arm64", "aarch64", "ARM64"):
            with self.subTest(machine=machine):
                result = _accel("Darwin", machine, kvm_readable=True, kvm_writable=True)
                self.assertEqual(result["args"], HVF_ARGS)
                self.assertEqual(result["name"], "hvf")
                self.assertEqual(result["machine"], "virt")

    def test_apple_silicon_keeps_hvf_even_if_kvm_looks_usable(self):
        result = _accel("Darwin", "arm64", kvm_readable=True, kvm_writable=True)
        self.assertEqual(result["args"], HVF_ARGS)

    def test_arm64_linux_uses_kvm_when_dev_kvm_is_readable_and_writable(self):
        for machine in ("aarch64", "arm64"):
            with self.subTest(machine=machine):
                result = _accel("Linux", machine, kvm_readable=True, kvm_writable=True)
                self.assertEqual(result["args"], KVM_ARGS)
                self.assertEqual(result["name"], "kvm")
                self.assertEqual(result["machine"], "virt,gic-version=host")

    def test_arm64_linux_falls_back_to_tcg_when_kvm_is_missing(self):
        result = _accel("Linux", "aarch64", kvm_readable=False, kvm_writable=False)
        self.assertEqual(result["args"], TCG_ARGS)
        self.assertEqual(result["name"], "tcg")
        self.assertEqual(result["machine"], "virt")

    def test_arm64_linux_falls_back_to_tcg_when_kvm_is_not_writable(self):
        result = _accel("Linux", "aarch64", kvm_readable=True, kvm_writable=False)
        self.assertEqual(result["args"], TCG_ARGS)
        self.assertEqual(result["name"], "tcg")

    def test_arm64_linux_falls_back_to_tcg_when_kvm_is_not_readable(self):
        result = _accel("Linux", "aarch64", kvm_readable=False, kvm_writable=True)
        self.assertEqual(result["args"], TCG_ARGS)
        self.assertEqual(result["name"], "tcg")

    def test_x86_64_linux_stays_on_tcg_even_if_kvm_is_usable(self):
        result = _accel("Linux", "x86_64", kvm_readable=True, kvm_writable=True)
        self.assertEqual(result["args"], TCG_ARGS)
        self.assertEqual(result["name"], "tcg")
        self.assertEqual(result["machine"], "virt")

    def test_intel_mac_stays_on_tcg(self):
        result = _accel("Darwin", "x86_64")
        self.assertEqual(result["args"], TCG_ARGS)
        self.assertEqual(result["name"], "tcg")
        self.assertEqual(result["machine"], "virt")

    def test_build_qemu_command_includes_selected_accel(self):
        files = {"kernel": "/tmp/Image"}
        share = Path("/tmp/share")

        with (
            patch.object(sandbox.platform, "system", return_value="Linux"),
            patch.object(sandbox.platform, "machine", return_value="aarch64"),
            patch.object(sandbox.os, "access", return_value=True),
        ):
            cmd = sandbox.build_qemu_command(
                files,
                share,
                ramdisk_task=True,
                enable_9p_share=False,
                console_log_path="/tmp/console.log",
            )
        self.assertEqual(cmd[1:3], ["-M", "virt,gic-version=host"])
        self.assertIn("-accel", cmd)
        self.assertEqual(cmd[cmd.index("-accel") + 1], "kvm")
        self.assertEqual(cmd[cmd.index("-cpu") + 1], "host")

        with (
            patch.object(sandbox.platform, "system", return_value="Darwin"),
            patch.object(sandbox.platform, "machine", return_value="arm64"),
        ):
            cmd = sandbox.build_qemu_command(
                files,
                share,
                ramdisk_task=True,
                enable_9p_share=False,
                console_log_path="/tmp/console.log",
            )
        self.assertEqual(cmd[1:3], ["-M", "virt"])
        self.assertEqual(cmd[cmd.index("-accel") + 1], "hvf")
        self.assertEqual(cmd[cmd.index("-cpu") + 1], "host")

        with (
            patch.object(sandbox.platform, "system", return_value="Linux"),
            patch.object(sandbox.platform, "machine", return_value="aarch64"),
            patch.object(sandbox.os, "access", return_value=False),
        ):
            cmd = sandbox.build_qemu_command(
                files,
                share,
                ramdisk_task=True,
                enable_9p_share=False,
                console_log_path="/tmp/console.log",
            )
        self.assertEqual(cmd[1:3], ["-M", "virt"])
        self.assertNotIn("-accel", cmd)
        self.assertEqual(cmd[cmd.index("-cpu") + 1], "cortex-a57")


class KvmDeviceUsableTests(unittest.TestCase):
    def test_requires_both_read_and_write(self):
        with patch.object(sandbox.os, "access", side_effect=lambda path, mode: mode == sandbox.os.R_OK):
            self.assertFalse(sandbox.kvm_device_usable())
        with patch.object(sandbox.os, "access", side_effect=lambda path, mode: mode == sandbox.os.W_OK):
            self.assertFalse(sandbox.kvm_device_usable())
        with patch.object(sandbox.os, "access", return_value=True):
            self.assertTrue(sandbox.kvm_device_usable())
        with patch.object(sandbox.os, "access", return_value=False):
            self.assertFalse(sandbox.kvm_device_usable())


if __name__ == "__main__":
    unittest.main()

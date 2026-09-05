#!/bin/sh
# 01 Inspect the guest: kernel, CPU, memory, mounts. No host prep needed.
# run:    python3 scripts/sandbox.py --run-script examples/01-hello-system.sh --no-9p
# expect: exit_code 0; aarch64, 1 CPU, ~220 MB, rootfs is a ramdisk.
# note:   toybox has no awk/tr/expr -- use sed, cut, sort, grep, wc, $(( )).
echo "kernel:  $(uname -sr)"
echo "arch:    $(uname -m)"
echo "cpus:    $(grep -c ^processor /proc/cpuinfo)"
echo "memory:  $(free -m | sed -n 2p | sed 's/  */ /g' | cut -d' ' -f2) MB total"
echo "cmdline: $(cat /proc/cmdline)"
echo "mounts:"; grep -v -e cgroup -e devpts /proc/mounts | cut -d' ' -f1-3 | sed 's/^/  /'
echo "applets: $(ls /bin | wc -l) toybox tools in PATH"

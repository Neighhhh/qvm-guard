#!/usr/bin/env sh
# Check whether this Linux host can boot a QNX Hypervisor host under QEMU/KVM.
set -eu

fail=0

if grep -m1 -qwE 'vmx|svm' /proc/cpuinfo >/dev/null 2>&1; then
    echo "CPU virtualization flag: $(grep -m1 -owE 'vmx|svm' /proc/cpuinfo)"
else
    echo "FAIL: no vmx/svm flag in /proc/cpuinfo" >&2
    fail=1
fi

if [ -e /dev/kvm ]; then
    ls -l /dev/kvm
    if [ -r /dev/kvm ] && [ -w /dev/kvm ]; then
        echo "KVM device: readable and writable"
    else
        echo "FAIL: /dev/kvm is not readable/writable by this user" >&2
        fail=1
    fi
else
    echo "FAIL: /dev/kvm is missing" >&2
    fail=1
fi

if command -v qemu-system-x86_64 >/dev/null 2>&1; then
    if qemu-system-x86_64 -accel help 2>/dev/null | grep -qw kvm; then
        echo "QEMU KVM accelerator: available"
    else
        echo "FAIL: QEMU does not list the KVM accelerator" >&2
        fail=1
    fi
else
    echo "FAIL: qemu-system-x86_64 is not installed" >&2
    fail=1
fi

if [ "$fail" -ne 0 ]; then
    echo
    echo "This host cannot run qvm-check/qvm dryrun. Delete the instance." >&2
    exit 1
fi

echo
echo "PASS: nested KVM is available"

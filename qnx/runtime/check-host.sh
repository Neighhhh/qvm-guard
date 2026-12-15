#!/usr/bin/env sh
# Check whether this host can run a QNX Hypervisor guest under QEMU with KVM.
set -u

status=0

echo "== OS"
if [ -f /etc/os-release ]; then
    . /etc/os-release
    echo "${PRETTY_NAME:-unknown}"
else
    uname -a
fi

echo
echo "== CPU virtualization"
if grep -m1 -qwE 'vmx|svm' /proc/cpuinfo; then
    grep -m1 -owE 'vmx|svm' /proc/cpuinfo | sed 's/^/flag: /'
else
    echo "no vmx/svm flag: hardware virtualization is not exposed"
    status=1
fi

echo
echo "== KVM device"
if [ -e /dev/kvm ]; then
    ls -l /dev/kvm
    if [ -r /dev/kvm ] && [ -w /dev/kvm ]; then
        echo "KVM device is accessible"
    else
        echo "KVM device exists but is not readable/writable by this user"
        status=1
    fi
else
    echo "/dev/kvm is missing: QEMU would fall back to TCG"
    status=1
fi

echo
echo "== Nested virtualization (if the module is loaded)"
if [ -r /sys/module/kvm_intel/parameters/nested ]; then
    echo "kvm_intel nested=$(cat /sys/module/kvm_intel/parameters/nested)"
elif [ -r /sys/module/kvm_amd/parameters/nested ]; then
    echo "kvm_amd nested=$(cat /sys/module/kvm_amd/parameters/nested)"
else
    echo "no kvm_intel/kvm_amd nested parameter found"
fi

echo
if [ "$status" -eq 0 ]; then
    echo "Result: this host looks capable of KVM; still verify nested VMX/SVM support."
else
    echo "Result: QNX can boot under TCG, but qvm needs hardware virtualization."
fi

exit "$status"

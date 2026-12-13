#!/usr/bin/env sh
# Capture QNX Hypervisor runtime evidence for QVM Guard.
# Run this on the QNX Hypervisor host, not on Linux.
set -u

SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
HELPER="$SCRIPT_DIR/../validate-with-qvm.sh"

if [ "$#" -eq 0 ]; then
    echo "usage: $0 <config.qvmconf> [...]" >&2
    exit 2
fi

status=0

echo "== QVM Guard runtime evidence"
date 2>/dev/null || true
uname -a 2>/dev/null || true
echo

if command -v qvm-check >/dev/null 2>&1; then
    echo "== qvm-check"
    qvm-check
    check_status=$?
    echo "qvm-check exit: $check_status"
    if [ "$check_status" -ne 0 ]; then
        status=$check_status
    fi
else
    echo "qvm-check not found" >&2
    status=2
fi
echo

if [ -r /proc/config ]; then
    echo "== /proc/config virtualization"
    grep virtualization /proc/config || true
    echo
fi

if [ ! -x "$HELPER" ]; then
    echo "helper not found or not executable: $HELPER" >&2
    exit 2
fi

QVM_GUARD_SKIP_CHECK=1 "$HELPER" "$@"
helper_status=$?
if [ "$helper_status" -ne 0 ]; then
    status=$helper_status
fi

echo "== qvm dryrun summary"
if [ "$status" -eq 0 ]; then
    echo "PASS: every config initialized and exited before launching its guest"
else
    echo "FAIL: at least one step returned a non-zero status"
fi

exit "$status"

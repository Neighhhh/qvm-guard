#!/usr/bin/env sh
# Validate QNX Hypervisor configs with the real qvm process using dryrun.
# Run this on a QNX Hypervisor 8.0 target/host, not on the Linux host.
set -eu

if ! command -v qvm >/dev/null 2>&1; then
    echo "qvm not found; run this on a QNX Hypervisor host" >&2
    exit 1
fi

if [ "${QVM_GUARD_SKIP_CHECK:-0}" != "1" ] && command -v qvm-check >/dev/null 2>&1; then
    echo "== qvm-check"
    qvm-check || true
    echo
fi

if [ "$#" -eq 0 ]; then
    echo "usage: $0 <config.qvmconf> [...]" >&2
    exit 2
fi

status=0
for config in "$@"; do
    if [ ! -f "$config" ]; then
        echo "missing config: $config" >&2
        status=2
        continue
    fi

    echo "== qvm dryrun: $config"
    tmp="${TMPDIR:-/tmp}/qvm-guard-$(basename "$config").$$"
    cp "$config" "$tmp"
    printf '\ndryrun\n' >> "$tmp"

    if qvm @ "$tmp"; then
        echo "PASS: $config initialized and exited before launching the guest"
    else
        code=$?
        echo "FAIL: qvm exited $code for $config" >&2
        status=$code
    fi

    rm -f "$tmp"
    echo
done

exit "$status"

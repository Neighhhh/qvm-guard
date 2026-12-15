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

tmp=""
cleanup() {
    if [ -n "$tmp" ]; then
        rm -f "$tmp"
    fi
}
trap cleanup EXIT
trap 'exit 1' HUP INT TERM

status=0
for config in "$@"; do
    if [ ! -f "$config" ]; then
        echo "missing config: $config" >&2
        status=2
        continue
    fi

    echo "== qvm dryrun: $config"
    # Prefer a staged copy next to the source config so relative @include
    # directives resolve the same way; fall back to TMPDIR when the source
    # directory is read-only (for example /proc/boot on QNX).
    config_dir=$(dirname "$config")
    tmp=$(mktemp "$config_dir/.qvm-guard.XXXXXX" 2>/dev/null || true)
    if [ -z "$tmp" ]; then
        tmp=$(mktemp "${TMPDIR:-/tmp}/qvm-guard.XXXXXX") || {
            echo "FAIL: could not create a temporary file for $config" >&2
            status=2
            echo
            continue
        }
    fi

    # Write through a fresh mktemp file (mode 0600) so read-only source
    # permissions such as 0444 cannot break appending `dryrun`.
    if ! { cat "$config"; printf '\ndryrun\n'; } > "$tmp"; then
        echo "FAIL: could not stage $config for dryrun" >&2
        rm -f "$tmp"
        tmp=""
        status=2
        echo
        continue
    fi

    if qvm @ "$tmp"; then
        echo "PASS: $config initialized and exited before launching the guest"
    else
        code=$?
        echo "FAIL: qvm exited $code for $config" >&2
        status=$code
    fi

    rm -f "$tmp"
    tmp=""
    echo
done

exit "$status"

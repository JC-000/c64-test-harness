#!/usr/bin/env bash
# Bridge networking teardown (macOS) — reverses setup-bridge-feth-macos.sh.
#
# Symmetric with setup: touches only bridge10, feth0, feth1. Idempotent.
# Does NOT kill VICE processes — happy-path VICE lifecycle is owned by the
# Python harness (ViceProcess context manager).
#
# Usage:
#   sudo ./scripts/teardown-bridge-feth-macos.sh

set -euo pipefail

BRIDGE="bridge10"  # see setup-bridge-feth-macos.sh — avoids system bridge0
FETH0="feth0"
FETH1="feth1"

if [[ "$(uname)" != "Darwin" ]]; then
    echo "[fail] this script is macOS-only (uname: $(uname))"
    exit 2
fi

iface_exists() {
    ifconfig "$1" >/dev/null 2>&1
}

# --- bridge -----------------------------------------------------------------

if iface_exists "$BRIDGE"; then
    # Remove feth members first so destroy has no attached refs. BSD "deletem"
    # silently no-ops if the member isn't attached.
    BRIDGE_INFO="$(ifconfig "$BRIDGE" 2>/dev/null || true)"
    for FETH in "$FETH0" "$FETH1"; do
        if echo "$BRIDGE_INFO" | grep -q "member: $FETH"; then
            ifconfig "$BRIDGE" deletem "$FETH" 2>/dev/null || true
            echo "[unbridged] $FETH"
        fi
    done
    ifconfig "$BRIDGE" down 2>/dev/null || true
    ifconfig "$BRIDGE" destroy
    echo "[removed] $BRIDGE"
else
    echo "[ok] $BRIDGE already absent"
fi

# --- feth pair --------------------------------------------------------------

for FETH in "$FETH0" "$FETH1"; do
    if iface_exists "$FETH"; then
        ifconfig "$FETH" down 2>/dev/null || true
        ifconfig "$FETH" destroy
        echo "[removed] $FETH"
    else
        echo "[ok] $FETH already absent"
    fi
done

# --- Stale vicerc temp files ------------------------------------------------
# BEGIN vice-rc-sweep
# ViceProcess writes its ethernet rc file with tempfile.mkstemp(), i.e. under
# the invoking user's $TMPDIR (on macOS a per-user /var/folders/.../T/), not
# under /tmp.  sudo resets the environment, so $TMPDIR in a root script is
# not that directory: ask for the invoking user's own.  Scripts are copied
# and digest-pinned in sudoers, so this block is inlined, not sourced.
vice_rc_dirs() {
    echo /tmp
    if [[ -n "${TMPDIR:-}" ]]; then
        echo "${TMPDIR%/}"
    fi
    if [[ "$(uname -s)" == "Darwin" ]]; then
        if [[ "$(id -u)" == "0" && -n "${SUDO_USER:-}" && "${SUDO_USER}" != "root" ]]; then
            sudo -n -u "$SUDO_USER" getconf DARWIN_USER_TEMP_DIR 2>/dev/null || true
        else
            getconf DARWIN_USER_TEMP_DIR 2>/dev/null || true
        fi
    fi
}

# sweep_vice_rc DIR...: remove regular files DIR/vice_eth_*.rc.  Symlinks and
# directories with that name are left alone, and so is a file named on the
# command line of a running process (a live x64sc was started with
# -addconfig <that file>; other projects run x64sc on this machine).
sweep_vice_rc() {
    local d f running found=0
    running="$(ps -axww -o args= 2>/dev/null || true)"
    for d in "$@"; do
        d="${d%/}"
        [[ -n "$d" && -d "$d" ]] || continue
        for f in "$d"/vice_eth_*.rc; do
            [[ -f "$f" && ! -L "$f" ]] || continue
            if grep -qF -- "$f" <<<"$running"; then
                echo "  [in use, kept] $f"
                continue
            fi
            if rm -f -- "$f"; then
                echo "  [removed] $f"
                found=1
            fi
        done
    done
    if [[ "$found" -eq 0 ]]; then
        echo "  no stale vicerc files"
    fi
    return 0
}
# END vice-rc-sweep

rc_dirs=()
while IFS= read -r d; do rc_dirs+=("$d"); done < <(vice_rc_dirs | sort -u)
sweep_vice_rc "${rc_dirs[@]}"

echo
echo "Done. Bridge and feth interfaces torn down."

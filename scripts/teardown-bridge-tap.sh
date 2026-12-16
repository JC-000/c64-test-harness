#!/usr/bin/env bash
# Bridge networking teardown — reverses setup-bridge-tap.sh.
#
# Symmetric with setup: touches only br-c64, tap-c64-{0,1}, the six
# FORWARD iptables rules, and stale vice_eth_*.rc temp files (/tmp and the user temp dir).
# NEVER uses pkill by name; the happy-path VICE lifecycle is owned by
# the Python harness (ViceProcess context manager).
#
# See docs/bridge_networking.md "Reference pattern for VICE agents" for
# the canonical lifecycle and feedback_no_pkill.md for rationale.
#
# teardown-bridge-tap.sh — Remove bridge and TAP interfaces for inter-VICE
# ethernet testing.  Idempotent — safe to run if already torn down.
#
# Usage:
#   sudo ./scripts/teardown-bridge-tap.sh

set -euo pipefail

BRIDGE="br-c64"
TAP0="tap-c64-0"
TAP1="tap-c64-1"

# --- iptables FORWARD rules --------------------------------------------------

for DEV in "$BRIDGE" "$TAP0" "$TAP1"; do
    iptables -D FORWARD -i "$DEV" -j ACCEPT 2>/dev/null && \
        echo "[removed] FORWARD rule ($DEV inbound)" || echo "[ok] FORWARD rule ($DEV inbound) already absent"
    iptables -D FORWARD -o "$DEV" -j ACCEPT 2>/dev/null && \
        echo "[removed] FORWARD rule ($DEV outbound)" || echo "[ok] FORWARD rule ($DEV outbound) already absent"
done

# --- TAP interfaces ----------------------------------------------------------

for TAP_DEV in "$TAP0" "$TAP1"; do
    if ip link show "$TAP_DEV" &>/dev/null; then
        ip link set "$TAP_DEV" down 2>/dev/null || true
        ip tuntap del dev "$TAP_DEV" mode tap
        echo "[removed] $TAP_DEV"
    else
        echo "[ok] $TAP_DEV already absent"
    fi
done

# --- Bridge ------------------------------------------------------------------

if ip link show "$BRIDGE" &>/dev/null; then
    ip link set "$BRIDGE" down 2>/dev/null || true
    ip link del "$BRIDGE" type bridge
    echo "[removed] $BRIDGE"
else
    echo "[ok] $BRIDGE already absent"
fi

# --- Stale vicerc temp files -------------------------------------------------
# Remove stale VICE ethernet vicerc temp files. These are created by
# ViceProcess when ethernet is enabled; a clean harness exit removes
# them already, but teardown should be defensive.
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
echo "Done. Bridge and TAP interfaces torn down."

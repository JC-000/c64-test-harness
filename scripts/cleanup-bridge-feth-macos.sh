#!/usr/bin/env bash
# Bridge networking emergency cleanup (macOS) — scoped to the harness
# port ranges. Uses scripts/cleanup_vice_ports.py (cross-platform, macOS
# path uses lsof + ps) to target only VICE processes bound to known
# test-harness ports. NEVER uses pkill by name.
#
# macOS counterpart to scripts/cleanup-bridge-networking.sh (Linux).
# Unlike setup/teardown (happy-path, owned by the harness), this is a
# last-resort cleanup for when a test has crashed mid-run and left
# VICE / feth / bridge10 state behind. Safe to run at any time.
#
# What this does NOT do:
#   - No pf rules to remove (macOS setup does not touch pf).
#   - No dnsmasq to kill (macOS setup does not spawn it).
#   - Does not touch bridge0 (the system bridge). Our bridge is bridge10.
#
# See docs/bridge_networking.md "Reference pattern for VICE agents" for
# the canonical lifecycle and feedback_no_pkill.md for rationale.
#
# Usage:
#   sudo ./scripts/cleanup-bridge-feth-macos.sh

set -u  # don't set -e: we want to keep going through all cleanup steps

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

BRIDGE="bridge10"
FETH0="feth0"
FETH1="feth1"
HARNESS_PORT_RANGES="6511:6531,6560:6580"

if [[ "$(uname)" != "Darwin" ]]; then
    echo "[fail] this script is macOS-only (uname: $(uname))"
    echo "       for Linux use scripts/cleanup-bridge-networking.sh"
    exit 2
fi

echo "=== c64-test-harness bridge networking cleanup (macOS) ==="
echo

# --- 1. Kill harness-bound x64sc processes (scoped) ----------------------
echo "[1/3] killing any lingering harness-bound x64sc processes (scoped)..."
if command -v python3 >/dev/null 2>&1 && [ -f "$SCRIPT_DIR/cleanup_vice_ports.py" ]; then
    python3 "$SCRIPT_DIR/cleanup_vice_ports.py" --range "$HARNESS_PORT_RANGES" || true
else
    # Bash fallback for macOS: resolve listener PIDs with lsof, verify
    # ucomm with ps, then SIGTERM -> SIGKILL after 2s grace. Same scoped
    # semantics as the Python helper.
    echo "  (python3 / helper unavailable, using bash fallback)"
    scope_ports() {
        for p in $(seq 6511 6531) $(seq 6560 6580); do
            echo "$p"
        done
    }
    resolve_pid() {
        local port="$1"
        lsof -nP -iTCP:"$port" -sTCP:LISTEN -t 2>/dev/null | head -n1
    }
    ucomm_of() {
        local pid="$1"
        ps -p "$pid" -o ucomm= 2>/dev/null | tr -d '[:space:]'
    }
    pids_to_kill=()
    for port in $(scope_ports); do
        pid="$(resolve_pid "$port" || true)"
        if [ -n "${pid:-}" ]; then
            comm="$(ucomm_of "$pid")"
            if [ "$comm" = "x64sc" ]; then
                echo "[cleanup] port $port pid $pid ($comm) -> SIGTERM"
                kill -TERM "$pid" 2>/dev/null || true
                pids_to_kill+=("$pid")
            fi
        fi
    done
    if [ ${#pids_to_kill[@]} -gt 0 ]; then
        sleep 2
        for pid in "${pids_to_kill[@]}"; do
            if kill -0 "$pid" 2>/dev/null; then
                echo "[cleanup] pid $pid -> SIGKILL (still alive)"
                kill -KILL "$pid" 2>/dev/null || true
            fi
        done
    fi
fi
echo

# --- 2. Tear down bridge + feth pair ---------------------------------------
# Order matters: detach members before destroying the bridge so destroy
# has no dangling refs. "deletem" is silent if the member is already
# detached, but "destroy" on a bridge with members can warn.
echo "[2/3] Tearing down $BRIDGE and feth interfaces..."

iface_exists() {
    ifconfig "$1" >/dev/null 2>&1
}

if iface_exists "$BRIDGE"; then
    BRIDGE_INFO="$(ifconfig "$BRIDGE" 2>/dev/null || true)"
    for FETH in "$FETH0" "$FETH1"; do
        if echo "$BRIDGE_INFO" | grep -q "member: $FETH"; then
            ifconfig "$BRIDGE" deletem "$FETH" 2>/dev/null || true
            echo "  [unbridged] $FETH"
        fi
    done
    ifconfig "$BRIDGE" down 2>/dev/null || true
    if ifconfig "$BRIDGE" destroy 2>/dev/null; then
        echo "  [removed] $BRIDGE"
    else
        echo "  WARNING: $BRIDGE destroy failed (still exists?)"
    fi
else
    echo "  [ok] $BRIDGE already absent"
fi

for FETH in "$FETH0" "$FETH1"; do
    if iface_exists "$FETH"; then
        ifconfig "$FETH" down 2>/dev/null || true
        if ifconfig "$FETH" destroy 2>/dev/null; then
            echo "  [removed] $FETH"
        else
            echo "  WARNING: $FETH destroy failed (still exists?)"
        fi
    else
        echo "  [ok] $FETH already absent"
    fi
done
echo

# --- 3. Remove stale temp vicerc files ------------------------------------
echo "[3/3] Removing stale vice_eth_*.rc files (/tmp and the invoking user's temp dir)..."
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

echo "=== Cleanup complete ==="

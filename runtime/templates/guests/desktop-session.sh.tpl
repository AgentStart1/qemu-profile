#!/bin/bash
set -euo pipefail
umask 077
root=/opt/qemu-guests
session_dir=$(mktemp -d /tmp/guest-desktop.XXXXXXXX)
export XDG_RUNTIME_DIR="$session_dir/runtime" XDG_DATA_HOME="$session_dir/data"
export GNOME_KEYRING_CONTROL="$session_dir/keyring"
mkdir -p "$XDG_RUNTIME_DIR" "$XDG_DATA_HOME" "$GNOME_KEYRING_CONTROL"
owned_pids=()
cleanup() {
    python3 "$root/desktop_session.py" clear "$$" || true
    for pid in "${owned_pids[@]}"; do kill "$pid" 2>/dev/null || true; done
    for pid in "${owned_pids[@]}"; do wait "$pid" 2>/dev/null || true; done
    rm -rf -- "$session_dir"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
{{DISPLAY_SETUP}}
python3 -c 'import pyatspi; pyatspi.Registry.getDesktop(0)'
cat /proc/sys/kernel/random/uuid | gnome-keyring-daemon --unlock --foreground --components=secrets --control-directory="$GNOME_KEYRING_CONTROL" >"$session_dir/keyring.log" 2>&1 &
owned_pids+=("$!")
python3 "$root/desktop_session.py" publish "$$" "$!"
if [ "{{APPIUM}}" = 1 ]; then
    "$root/appium/node" "$root/appium-run.cjs" &
    owned_pids+=("$!")
fi
# The desktop lives as long as its session services, including without an Appium child.
wait -n
exit 1

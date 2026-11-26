#!/bin/sh
# Installs (or removes) the BTT TFT <-> Klipper bridge as a systemd service.
#
#   sh install.sh               install / update
#   sh install.sh --uninstall   remove the service
#
# Run it on the Klipper host as the user that runs Klipper (NOT as root);
# sudo is used where needed. Settings live in tft_bridge.conf next to this script;
# on the first install it is created from tft_bridge.conf.example, and TFT_DEVICE /
# TFT_BAUD, if given, are written into it:
#
#   TFT_DEVICE=/dev/ttyAMA0 TFT_BAUD=115200 KLIPPER_SERVICE=klipper sh install.sh
set -eu

HERE="$(cd "$(dirname "$0")" && pwd)"
CONF="$HERE/tft_bridge.conf"
KLIPPER_SERVICE="${KLIPPER_SERVICE:-klipper}"
KLIPPY_PYTHON="${KLIPPY_PYTHON:-$HOME/klippy-env/bin/python}"
SERVICE=tft-bridge
UNIT="/etc/systemd/system/$SERVICE.service"
OLD_EXTRA="$HOME/klipper/klippy/extras/tftbridge.py"

if [ "$(id -u)" = 0 ]; then
    echo "Run this as the Klipper user, not as root." >&2
    exit 1
fi

if [ "${1:-}" = "--uninstall" ]; then
    sudo systemctl disable --now "$SERVICE.service" 2>/dev/null || true
    sudo rm -f "$UNIT"
    sudo systemctl daemon-reload
    echo "Removed $SERVICE.service"
    exit 0
fi

# 1. Config file
if [ ! -e "$CONF" ]; then
    echo "Creating $CONF"
    cp "$HERE/tft_bridge.conf.example" "$CONF"
    [ -n "${TFT_DEVICE:-}" ] && sed -i "s|^tft_device:.*|tft_device: $TFT_DEVICE|" "$CONF"
    [ -n "${TFT_BAUD:-}" ] && sed -i "s|^tft_baud:.*|tft_baud: $TFT_BAUD|" "$CONF"
elif [ -n "${TFT_DEVICE:-}${TFT_BAUD:-}" ]; then
    echo "NOTE: $CONF exists, TFT_DEVICE/TFT_BAUD ignored - edit the file instead." >&2
fi
conf_value() {
    sed -n "s/^$1[[:space:]]*[:=][[:space:]]*\([^#;]*\).*/\1/p" "$CONF" | sed 's/[[:space:]]*$//' | tail -n 1
}
TFT_DEVICE="$(conf_value tft_device)"; TFT_DEVICE="${TFT_DEVICE:-/dev/ttyS1}"
KLIPPER_PTY="$(conf_value klipper_device)"; KLIPPER_PTY="${KLIPPER_PTY:-~/printer_data/comms/klippy.serial}"
KLIPPER_SOCK="$(conf_value klipper_socket)"; KLIPPER_SOCK="${KLIPPER_SOCK:-~/printer_data/comms/klippy.sock}"
case "$KLIPPER_PTY" in "~/"*) KLIPPER_PTY="$HOME/${KLIPPER_PTY#\~/}" ;; esac
case "$KLIPPER_SOCK" in "~/"*) KLIPPER_SOCK="$HOME/${KLIPPER_SOCK#\~/}" ;; esac

# 2. Checks
[ -x "$KLIPPY_PYTHON" ] || { echo "Klipper python not found: $KLIPPY_PYTHON (set KLIPPY_PYTHON)" >&2; exit 1; }
[ -e "$TFT_DEVICE" ] || { echo "TFT serial device not found: $TFT_DEVICE (enable the UART / fix tft_device in $CONF)" >&2; exit 1; }
systemctl cat "$KLIPPER_SERVICE.service" >/dev/null 2>&1 || { echo "Service $KLIPPER_SERVICE.service not found (set KLIPPER_SERVICE)" >&2; exit 1; }
if [ ! -e "$KLIPPER_PTY" ]; then
    echo "WARNING: $KLIPPER_PTY does not exist right now. Klipper must be started with" >&2
    echo "         '-I $KLIPPER_PTY' (KIAUH does this by default in printer_data/systemd/klipper.env)." >&2
fi
if [ ! -S "$KLIPPER_SOCK" ]; then
    echo "WARNING: $KLIPPER_SOCK does not exist right now. Without Klipper's API socket" >&2
    echo "         ('-a $KLIPPER_SOCK', needed by Moonraker too) the TFT can't read speed/flow." >&2
fi
if ! id -nG | tr ' ' '\n' | grep -qx dialout; then
    echo "NOTE: $(id -un) is not in the 'dialout' group; the service adds it for itself." >&2
fi
"$KLIPPY_PYTHON" "$HERE/tft_bridge.py" --config "$CONF" --check >/dev/null

# 3. pyserial in Klipper's virtualenv (normally already installed)
if ! "$KLIPPY_PYTHON" -c "import serial" 2>/dev/null; then
    "$(dirname "$KLIPPY_PYTHON")/pip" install pyserial
fi

# 4. The TFT UART must not be used by a login console
TTY_NAME="$(basename "$TFT_DEVICE")"
if systemctl is-enabled "serial-getty@$TTY_NAME.service" >/dev/null 2>&1; then
    echo "Disabling login console on $TFT_DEVICE"
    sudo systemctl disable --now "serial-getty@$TTY_NAME.service"
fi

# 5. Retire the old in-process Klipper extra (tftbridge.py v1), if present
if [ -e "$OLD_EXTRA" ] || [ -L "$OLD_EXTRA" ]; then
    echo "Moving old $OLD_EXTRA to $HOME/tftbridge.py.bak"
    echo "  -> also remove the [tftbridge] section from your Klipper config!"
    mv "$OLD_EXTRA" "$HOME/tftbridge.py.bak"
    rm -f "$HOME/klipper/klippy/extras/__pycache__/tftbridge."*.pyc 2>/dev/null || true
fi

# 6. systemd unit
TMP_UNIT="$(mktemp)"
cat > "$TMP_UNIT" <<EOF
[Unit]
Description=BTT TFT <-> Klipper serial bridge
Documentation=file://$HERE/README.md
# Klipper creates a new pty on every service start, so the bridge follows Klipper's lifecycle.
After=$KLIPPER_SERVICE.service
BindsTo=$KLIPPER_SERVICE.service
PartOf=$KLIPPER_SERVICE.service

[Service]
Type=simple
User=$(id -un)
SupplementaryGroups=dialout
ExecStart=$KLIPPY_PYTHON $HERE/tft_bridge.py --config $CONF
Restart=always
RestartSec=3

[Install]
WantedBy=$KLIPPER_SERVICE.service
EOF
sudo install -m 644 "$TMP_UNIT" "$UNIT"
rm -f "$TMP_UNIT"
sudo systemctl daemon-reload
sudo systemctl enable "$SERVICE.service"
sudo systemctl restart "$SERVICE.service"

sleep 3
systemctl --no-pager status "$SERVICE.service" | head -12 || true
echo
echo "Logs: journalctl -u $SERVICE -f"

#!/bin/bash
# Set up the 3.5" 480x320 GPIO touchscreen ("3.5inch RPi Display" / Waveshare
# "3.5inch RPi LCD (A)" type: ILI9486 + XPT2046) for Audio Capture Box.
#
#   ./install-lcd35.sh            turn the 3.5" screen on
#   ./install-lcd35.sh --flip     same, picture turned upside down (if it shows upside down)
#   ./install-lcd35.sh --remove   turn it off again
#
# The 4.3" DSI screen keeps working: the recorder uses whichever screen is plugged in.
# Only config.txt changes (a backup is kept), and only between the marker lines below.
# Nothing touches cmdline.txt or the initramfs, so this can't stop the Pi from booting.
set -e

cd "$(dirname "$0")"
BOOT=${ACB_BOOT:-/boot/firmware}
[ -d "$BOOT/overlays" ] || BOOT=/boot
CONFIG="$BOOT/config.txt"
BEGIN="# --- Audio Capture Box: 3.5in screen ---"
END="# --- end 3.5in screen ---"

remove_block() {
    sudo sed -i "/^$BEGIN\$/,/^$END\$/d" "$CONFIG"
}

if [ "$1" = "--remove" ]; then
    remove_block
    sudo rm -f "$BOOT/overlays/acb-lcd35.dtbo"
    echo "3.5\" screen turned off. Reboot to finish:  sudo reboot"
    exit 0
fi

ROTATION=0
[ "$1" = "--flip" ] && ROTATION=180

echo "== Installing the device-tree compiler"
sudo apt-get install -y device-tree-compiler

echo "== Building the screen overlay"
dtc -@ -q -I dts -O dtb -o /tmp/acb-lcd35.dtbo extras/lcd35/acb-lcd35.dts
sudo cp /tmp/acb-lcd35.dtbo "$BOOT/overlays/acb-lcd35.dtbo"

echo "== Updating $CONFIG"
[ -f "$CONFIG.before-lcd35" ] || sudo cp "$CONFIG" "$CONFIG.before-lcd35"
remove_block
OPTS=""
[ "$ROTATION" != "0" ] && OPTS=",rotation=$ROTATION"
sudo tee -a "$CONFIG" >/dev/null <<EOF
$BEGIN
[all]
dtparam=spi=on
dtoverlay=acb-lcd35$OPTS
$END
EOF

# Other setups for these screens conflict with this one.
if grep -qE "^[[:space:]]*dtoverlay=(waveshare35|piscreen|tft35|mhs35|ads7846|lcd35-touchfix)" "$CONFIG"; then
    echo
    echo "WARNING: config.txt also loads another 3.5\" screen driver:"
    grep -nE "^[[:space:]]*dtoverlay=(waveshare35|piscreen|tft35|mhs35|ads7846|lcd35-touchfix)" "$CONFIG"
    echo "Put a # in front of those lines (sudo nano $CONFIG) before rebooting."
fi

echo
echo "Done. Reboot to start the screen:  sudo reboot"
echo "After the reboot the recorder asks you to touch 5 targets to line up the touchscreen."
echo "If the picture is upside down, run:  ./install-lcd35.sh --flip  and reboot."
echo "To undo:  ./install-lcd35.sh --remove  (backup of the original: $CONFIG.before-lcd35)"

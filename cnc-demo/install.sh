#!/bin/bash
# Run on the Pi, from this folder: installs the Bluetooth service and a desktop icon.
set -e
cd "$(dirname "$0")"
python3 -c "import qrcode" 2>/dev/null || sudo apt-get install -y --no-install-recommends python3-qrcode
# Let a phone that forgot this box pair again. "confirm" asks our agent, which only accepts the demo adapter.
if ! grep -q "^JustWorksRepairing = confirm" /etc/bluetooth/main.conf; then
    sudo cp -n /etc/bluetooth/main.conf /etc/bluetooth/main.conf.before-cnc-demo
    sudo sed -i "s/^#\?JustWorksRepairing *=.*/JustWorksRepairing = confirm/" /etc/bluetooth/main.conf
    sudo systemctl restart bluetooth
fi
sudo install -m 755 le_only.py /usr/local/sbin/cnc-demo-le-only
sudo install -m 644 cnc-demo.service /etc/systemd/system/cnc-demo.service
sudo systemctl daemon-reload
sudo systemctl enable cnc-demo.service
sudo systemctl restart cnc-demo.service
install -m 755 cnc-demo.desktop "$HOME/Desktop/cnc-demo.desktop"
echo "Installed. Logs: journalctl -u cnc-demo -f"

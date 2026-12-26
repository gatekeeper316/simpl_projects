#!/bin/bash
# Run on the box as the user the service should run as. Installs the service for this folder,
# wherever it is. Set adapter_address (and inputs/outputs) in config.json first.
set -e
cd "$(dirname "$0")"
fill() { sed "s#__DIR__#$PWD#g; s#__USER__#$(id -un)#g" "$1"; }
python3 -c "import qrcode" 2>/dev/null || sudo apt-get install -y --no-install-recommends python3-qrcode
python3 -c "import gpiozero" 2>/dev/null || sudo apt-get install -y --no-install-recommends python3-gpiozero python3-lgpio
# Let a phone that forgot this box pair again. "confirm" asks our agent, which only accepts the demo adapter.
if ! grep -q "^JustWorksRepairing = confirm" /etc/bluetooth/main.conf; then
    sudo cp -n /etc/bluetooth/main.conf /etc/bluetooth/main.conf.before-cnc-demo
    sudo sed -i "s/^#\?JustWorksRepairing *=.*/JustWorksRepairing = confirm/" /etc/bluetooth/main.conf
    sudo systemctl restart bluetooth
fi
# Hardware watchdog: if the whole system hangs for 14 s, the board resets itself.
if [ ! -f /etc/systemd/system.conf.d/cnc-demo-watchdog.conf ]; then
    sudo mkdir -p /etc/systemd/system.conf.d
    printf '[Manager]\nRuntimeWatchdogSec=14\n' | sudo tee /etc/systemd/system.conf.d/cnc-demo-watchdog.conf > /dev/null
    sudo systemctl daemon-reexec
fi
# Shift ends and records need the right time.
[ "$(timedatectl show -p NTP --value)" = yes ] || sudo timedatectl set-ntp true || echo "Warning: could not turn on NTP time sync"
sudo install -m 755 le_only.py /usr/local/sbin/cnc-demo-le-only
# The service may change the box's Wi-Fi (set from the app): NetworkManager asks polkit.
fill cnc-demo-wifi.rules | sudo tee /etc/polkit-1/rules.d/49-cnc-demo-wifi.rules > /dev/null
fill cnc-demo.service | sudo tee /etc/systemd/system/cnc-demo.service > /dev/null
fill cnc-relay-panel.service | sudo tee /etc/systemd/system/cnc-relay-panel.service > /dev/null
sudo systemctl daemon-reload
sudo systemctl enable cnc-demo.service cnc-relay-panel.service
sudo systemctl restart cnc-demo.service cnc-relay-panel.service
echo "Installed. Logs: journalctl -u cnc-demo -f    Data: /var/lib/cnc-demo/cnc.db"
echo "Relay panel: http://$(hostname -I | cut -d' ' -f1):8080 (login as in config.json)"

#!/bin/bash
# Uruchom na serwerze (Ubuntu, Oracle Cloud Always Free) w folderze z botem:  bash setup_vps.sh
set -e
sudo apt-get update -y && sudo apt-get install -y python3 python3-venv
python3 -m venv venv
./venv/bin/pip install -r requirements.txt
sudo tee /etc/systemd/system/iphonebot.service >/dev/null <<EOF
[Unit]
Description=iPhone flip bot
After=network-online.target

[Service]
WorkingDirectory=$(pwd)
ExecStart=$(pwd)/venv/bin/python -u bot.py
Restart=always
RestartSec=30
User=$(whoami)

[Install]
WantedBy=multi-user.target
EOF
sudo systemctl daemon-reload
sudo systemctl enable --now iphonebot
echo "Gotowe. Logi: sudo journalctl -u iphonebot -f"

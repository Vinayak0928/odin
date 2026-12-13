#!/bin/bash
set -e

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SERVICE_FILE="$SCRIPT_DIR/odin-ui.service"

if [ ! -f "$SERVICE_FILE" ]; then
  echo "Error: odin-ui.service not found in $SCRIPT_DIR"
  exit 1
fi

echo "Installing Sovereign AI Workbench UI service..."
echo "Make sure you've edited odin-ui.service with your username and paths first!"
echo ""

sudo cp "$SERVICE_FILE" /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable odin-ui
sudo systemctl start odin-ui
sudo systemctl status odin-ui

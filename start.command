#!/bin/bash
# SampleScope (macOS) - start the screen bridge + audio and open the page. Double-click it in Finder.
# Change MPC_IP below if your MPC Sample is not at the USB-network default address.
cd "$(dirname "$0")" || exit 1
MPC_IP="${MPC_IP:-192.168.155.1}"
PY=".venv/bin/python"
[ -x "$PY" ] || PY="python3"
if [ -z "$MPC_RSCR_PASSWORD" ]; then
  read -r -p "Remote Screen password (shown on the MPC under MIDI Config > Dev Enhancements): " MPC_RSCR_PASSWORD
  export MPC_RSCR_PASSWORD
fi
"$PY" screen_bridge.py "$MPC_IP" "$@"
read -r -p "Press Enter to close." _ || true

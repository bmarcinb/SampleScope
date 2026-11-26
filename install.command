#!/bin/bash
# SampleScope (macOS) - one-time install. Double-click it in Finder.
# Makes a private Python environment in this folder (.venv), so it works with python.org and
# Homebrew Python alike and never touches your system Python.
cd "$(dirname "$0")" || exit 1
if ! command -v python3 >/dev/null 2>&1; then
  echo "Python 3 is not installed. Get it from https://www.python.org/downloads/ (or: brew install python), then run this again."
  read -r -p "Press Enter to close." _; exit 1
fi
python3 -m venv .venv || { echo "Could not create .venv"; read -r -p "Press Enter to close." _; exit 1; }
.venv/bin/python -m pip install --upgrade pip >/dev/null
.venv/bin/python -m pip install -r requirements.txt || { echo "Install failed (see above)."; read -r -p "Press Enter to close." _; exit 1; }
echo
echo "Done. Now double-click start.command"
read -r -p "Press Enter to close." _ || true

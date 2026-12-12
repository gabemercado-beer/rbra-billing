#!/bin/bash
# RBRA Billing launcher for macOS. Double-click in Finder to start.
cd "$(dirname "$0")"
if ! command -v python3 >/dev/null 2>&1; then
  echo "Python 3 was not found."
  echo "Install it from https://www.python.org/downloads/ (macOS installer), then double-click this file again."
  read -n 1 -s -r -p "Press any key to close."
  exit 1
fi
if [ ! -x .venv/bin/python ]; then
  echo "First run: setting up, this takes a minute..."
  python3 -m venv .venv && .venv/bin/python -m pip install -r requirements.txt || {
    echo "Setup failed. Check the internet connection and try again."
    rm -rf .venv
    read -n 1 -s -r -p "Press any key to close."
    exit 1
  }
fi
( sleep 2; open "http://localhost:5000" ) &
exec .venv/bin/python app.py

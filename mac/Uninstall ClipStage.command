#!/bin/bash
cd "$(dirname "$0")/.."
python3 tools/uninstall.py
read -p "Press Enter to close"

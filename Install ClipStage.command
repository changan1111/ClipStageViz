#!/bin/bash
cd "$(dirname "$0")"
command -v brew >/dev/null || eval "$(/opt/homebrew/bin/brew shellenv 2>/dev/null || /usr/local/bin/brew shellenv)"
command -v ffmpeg >/dev/null || brew install ffmpeg
python3 -c 'import sys; sys.exit(sys.version_info < (3,9))' 2>/dev/null || brew install python
python3 tools/setup_clipstage.py
read -p "Press Enter to close"

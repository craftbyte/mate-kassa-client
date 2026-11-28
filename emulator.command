#!/bin/sh
# Double-click in Finder to start the emulator.
cd "$(dirname "$0")" && exec python3 emulator.py "$@"

#!/usr/bin/env bash
# Run from source (needs Python 3.10+). Most people should use the ready-made app from Releases instead.
set -e
cd "$(dirname "$0")"
[ -d .venv ] || python3 -m venv .venv
.venv/bin/pip install -q -r requirements.txt
exec .venv/bin/python app.py

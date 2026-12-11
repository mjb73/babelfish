#!/usr/bin/env bash
# Start Babelfish; prints the port it chose. Ctrl-C to stop.
set -euo pipefail
cd "$(dirname "$0")"
# Hermes exports PYTHONPATH/LD_LIBRARY_PATH that would shadow the app venv and CUDA libs.
unset PYTHONPATH LD_LIBRARY_PATH
exec ./venv/bin/python server.py "$@"

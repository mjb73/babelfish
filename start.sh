#!/usr/bin/env bash
# Start Babelfish; prints the port it chose. Ctrl-C to stop.
set -euo pipefail
cd "$(dirname "$0")"
# Hermes exports PYTHONPATH/LD_LIBRARY_PATH that would shadow the app venv and CUDA libs.
unset PYTHONPATH LD_LIBRARY_PATH
# Fall back to the bundled applib only when the interpreter has none of its own, so a
# development install of app-lib stays authoritative on the machine it is built on.
if ! ./venv/bin/python -c 'import applib' >/dev/null 2>&1; then
  export PYTHONPATH="$PWD/vendor${PYTHONPATH:+:$PYTHONPATH}"
fi
exec ./venv/bin/python server.py "$@"

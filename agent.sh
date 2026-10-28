#!/usr/bin/env bash
# One command for everything. Usage: ./agent.sh | ./agent.sh bg | stop | restart | status
cd "$(dirname "$0")"
if [ -x .venv/bin/python ]; then
  exec .venv/bin/python agent.py "$@"
fi
echo 'No .venv found. First run:  python3 -m venv .venv && .venv/bin/python -m pip install -e ".[dev]"'
exit 1

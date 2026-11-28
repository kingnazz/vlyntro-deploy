#!/usr/bin/env bash
set -euo pipefail
cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.."
python3 -m compileall -q -- *.py ops/*.py
python3 -W error::ResourceWarning -m unittest discover -v
bash -n audit-host.sh ops/*.sh

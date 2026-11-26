#!/usr/bin/env bash
set -euo pipefail
python3 -m compileall -q app.py inventory.py dashboard.py collect_host.py
python3 -W error::ResourceWarning -m unittest discover -v
bash -n audit-host.sh ops/verify.sh ops/verify-preview.sh ops/run-collector.sh

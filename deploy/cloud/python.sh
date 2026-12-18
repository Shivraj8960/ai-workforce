#!/bin/bash
set -euo pipefail
umask 022
[[ $EUID == 0 && -d /opt/nex-ai && ! -e /opt/nex-ai/tools && ! -e /opt/nex-ai/python ]]
python3 -m venv /opt/nex-ai/tools
/opt/nex-ai/tools/bin/python -I -m pip install --only-binary=:all: --require-hashes -r /dev/stdin <<'EOF'
uv==0.13.17 --hash=sha256:e7e1c02b0855c86a7c13c35eaf41392b81d94de407e325d34a3e1ab733edfc32
EOF
/opt/nex-ai/tools/bin/uv --no-config python install --no-bin --install-dir /opt/nex-ai/python 3.13.18
ln -s /opt/nex-ai/python/cpython-3.13.18-linux-x86_64-gnu/bin/python3.13 /opt/nex-ai/python3
/opt/nex-ai/python3 -I -B - <<'PY'
import sqlite3
print("Python SQLite", sqlite3.sqlite_version)
if sqlite3.sqlite_version_info < (3, 38):
    raise SystemExit("SQLite 3.38+ required")
sqlite3.connect(":memory:").execute("SELECT unixepoch(), json_valid('{}')")
PY

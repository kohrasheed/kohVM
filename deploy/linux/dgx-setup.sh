#!/usr/bin/env bash
# vmtool on the DGX (Linux), drafts-only.
#
# Runs the pipeline and the web UI locally. No Outlook, nothing is sent: you upload the
# master sheet on the web page and download per-group draft e-mails. The sheet never
# leaves the DGX. No root needed.
#
# Run it from inside the vmtool repo on the DGX:
#     bash deploy/linux/dgx-setup.sh
#
# Offline DGX: put a Linux wheel bundle in ./wheels first (see README), and this uses it.
set -euo pipefail
cd "$(dirname "$0")/../.."          # repo root
ROOT="$(pwd)"

PY="${PYTHON:-python3}"
if ! "$PY" -c 'import sys; raise SystemExit(0 if sys.version_info[:2] >= (3, 11) else 1)' 2>/dev/null; then
  echo "Need Python 3.11 or newer. Install it, or set PYTHON=/path/to/python3 and re-run." >&2
  exit 1
fi

echo "1/4  Creating the virtual environment (.venv) ..."
"$PY" -m venv .venv
# shellcheck disable=SC1091
. .venv/bin/activate
python -m pip install -q --upgrade pip 2>/dev/null || true

echo "2/4  Installing vmtool ..."
if [ -d wheels ]; then
  echo "     offline: installing from ./wheels"
  pip install -q --no-index --find-links wheels -r requirements.txt
  pip install -q --no-index --find-links wheels --no-build-isolation --no-deps -e .
else
  echo "     online: installing from PyPI"
  pip install -q -r requirements.txt
  pip install -q -e .
fi

echo "3/4  Writing config.yaml (drafts-only; nothing is sent) ..."
if [ ! -f config.yaml ]; then
  cp config.example.yaml config.yaml
  python - <<'PYEOF'
import pathlib
import re
p = pathlib.Path("config.yaml")
t = p.read_text(encoding="utf-8")
t = re.sub(r"(?m)^(\s*provider:).*", r"\1 fake", t, count=1)   # local .eml drafts, no Outlook, no network
t = re.sub(r"(?m)^(\s*dry_run:).*", r"\1 true", t, count=1)
p.write_text(t, encoding="utf-8")
PYEOF
  echo "     wrote $ROOT/config.yaml"
else
  echo "     config.yaml already exists - left unchanged"
fi

echo "4/4  Checking the install ..."
.venv/bin/vmtool version

cat <<EOF

Done. Next, on the DGX:

  1. Create a dashboard login (you choose the password, min 10 chars):
       .venv/bin/vmtool user add admin

  2. Start the web UI (it binds to localhost only):
       .venv/bin/vmtool web
     To keep it running after you log out, use tmux, or:
       nohup .venv/bin/vmtool web >> "$ROOT/data/web.log" 2>&1 &

From your own machine, tunnel in and open it in your browser:
       ssh -L 8080:localhost:8080 <you>@<dgx-host>
  then visit  http://127.0.0.1:8080

On the "Run now" page, upload the master sheet. Nothing is sent: you get one
draft e-mail per group. Download them all with the ".zip" button on the run's
page. The sheet and the drafts stay on the DGX.
EOF

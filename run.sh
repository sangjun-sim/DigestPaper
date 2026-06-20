#!/usr/bin/env bash
# cron / launchd / Task Scheduler에서 호출하는 실행 래퍼.
set -euo pipefail
cd "$(dirname "$0")"
if [ -f .env ]; then set -a; source .env; set +a; fi
if [ -x ".venv/bin/python" ]; then PY=".venv/bin/python"; else PY="python3"; fi
exec "$PY" arxiv_digest.py

#!/usr/bin/env bash
set -euo pipefail
cd "/mnt/c/Users/Admin/Downloads/VGG OS"
export VGGOS_SECRETS_FILE="/mnt/c/Users/Admin/AppData/Local/vggos/secrets.env"
export PYTHONPATH="."
echo "probing companies..."
python3 - <<'PY'
from app.settings import load_settings
from app.bc_client import BcClient

settings = load_settings()
client = BcClient(
    settings.bc_base_url,
    settings.bc_username,
    settings.bc_access_key,
    api_route=settings.bc_api_route,
    allow_private_http=settings.bc_allow_private_http,
)
data = client.get_json(f"{client.api_root}/companies")
rows = data.get("value") or []
print("company_count", len(rows))
for row in rows:
    print(" ", row.get("displayName") or row.get("name") or "?", row.get("id"))
PY
echo "starting full pull..."
python3 scripts/pull_books.py --scope all --from 2023-12-01 --to 2026-09-30 --check-month 2025-01

#!/usr/bin/env bash
# Pull only companies that still have no G/L accounts loaded.
set -euo pipefail
cd "/mnt/c/Users/Admin/Downloads/VGG OS"
export VGGOS_SECRETS_FILE="/mnt/c/Users/Admin/AppData/Local/vggos/secrets.env"
export PYTHONPATH="."
python3 - <<'PY'
from datetime import date
from app.db import app_connection
from app.settings import load_settings
from app.sync_service import SyncService, fail_interrupted_runs

settings = load_settings()
fail_interrupted_runs(settings.database_url)

with app_connection() as conn:
    rows = conn.execute(
        """
        SELECT c.external_company_key, e.name
        FROM source.company c
        JOIN core.entity e ON e.id = c.entity_id
        WHERE NOT EXISTS (
          SELECT 1 FROM finance.account a WHERE a.entity_id = e.id
        )
        ORDER BY e.name
        """
    ).fetchall()

if not rows:
    print("nothing remaining — every bound company already has accounts")
    raise SystemExit(0)

keys = [row["external_company_key"] for row in rows]
print("remaining_companies", len(keys))
for row in rows:
    print(" ", row["name"], row["external_company_key"])

service = SyncService(settings)
outcome = service._run_sync(
    date(2023, 12, 1),
    date(2026, 9, 30),
    2025,
    1,
    actor_id=None,
    company_keys=keys,
    label="remaining",
)
print("status", outcome.status)
print("message", outcome.message)
raise SystemExit(0 if outcome.status in {"finished", "already_running"} else 1)
PY

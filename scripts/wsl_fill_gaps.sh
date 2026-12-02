#!/usr/bin/env bash
# Fill empty companies + backfill bank ledger for companies that already have GL.
set -euo pipefail
cd "/mnt/c/Users/Admin/Downloads/VGG OS"
export VGGOS_SECRETS_FILE="/mnt/c/Users/Admin/AppData/Local/vggos/secrets.env"
export PYTHONPATH="."
python3 - <<'PY'
from datetime import date

from app.db import app_connection, connect
from app.settings import load_settings
from app.sync_service import SyncService, fail_interrupted_runs, LOCK_KEY
from app.bc_client import BcClient
from app.redact import redact

settings = load_settings()
fail_interrupted_runs(settings.database_url)

DATE_FROM = date(2023, 12, 1)
DATE_TO = date(2026, 9, 30)
YEAR, MONTH = 2025, 1

with app_connection() as conn:
    # Full sync: no chart of accounts yet, or glEntries never succeeded.
    needs_full = conn.execute(
        """
        SELECT c.external_company_key, e.name
        FROM source.company c
        JOIN core.entity e ON e.id = c.entity_id
        WHERE NOT EXISTS (
          SELECT 1 FROM finance.account a WHERE a.entity_id = e.id
        )
        OR NOT EXISTS (
          SELECT 1
          FROM source.sync_stream s
          JOIN source.ingestion_run r ON r.stream_id = s.id
          WHERE s.company_id = c.id
            AND s.endpoint_code = 'glEntries'
            AND r.status = 'SUCCEEDED'
        )
        ORDER BY e.name
        """
    ).fetchall()
    ledger_gap = conn.execute(
        """
        SELECT c.external_company_key, e.name, c.id AS company_id, c.entity_id
        FROM source.company c
        JOIN core.entity e ON e.id = c.entity_id
        WHERE EXISTS (
          SELECT 1 FROM finance.bank_account b WHERE b.entity_id = e.id
        )
        AND NOT EXISTS (
          SELECT 1
          FROM source.sync_stream s
          JOIN source.ingestion_run r ON r.stream_id = s.id
          WHERE s.company_id = c.id
            AND s.endpoint_code = 'bankAccountLedgerEntries'
            AND r.status = 'SUCCEEDED'
        )
        ORDER BY e.name
        """
    ).fetchall()

full_keys = [row["external_company_key"] for row in needs_full]
print("needs_full_companies", len(full_keys))
for row in needs_full:
    print(" ", row["name"], row["external_company_key"])
print("ledger_gap_companies", len(ledger_gap))
for row in ledger_gap:
    print(" ", row["name"], row["external_company_key"])

service = SyncService(settings)

if full_keys:
    print("=== full pull for incomplete companies ===", flush=True)
    outcome = service._run_sync(
        DATE_FROM, DATE_TO, YEAR, MONTH,
        actor_id=None,
        company_keys=full_keys,
        label="remaining-full",
    )
    print("full_status", outcome.status, flush=True)
    print("full_message", outcome.message, flush=True)
else:
    print("no full-sync companies", flush=True)

# Re-read ledger gaps after full sync (some may already be filled).
with app_connection() as conn:
    ledger_gap = conn.execute(
        """
        SELECT c.external_company_key, e.name
        FROM source.company c
        JOIN core.entity e ON e.id = c.entity_id
        WHERE EXISTS (
          SELECT 1 FROM finance.bank_account b WHERE b.entity_id = e.id
        )
        AND NOT EXISTS (
          SELECT 1
          FROM source.sync_stream s
          JOIN source.ingestion_run r ON r.stream_id = s.id
          WHERE s.company_id = c.id
            AND s.endpoint_code = 'bankAccountLedgerEntries'
            AND r.status = 'SUCCEEDED'
        )
        ORDER BY e.name
        """
    ).fetchall()

if ledger_gap:
    print("=== bank ledger backfill ===", flush=True)
    for row in ledger_gap:
        print(" ", row["name"], row["external_company_key"], flush=True)
    client = BcClient(
        settings.bc_base_url,
        settings.bc_username,
        settings.bc_access_key,
        api_route=settings.bc_api_route,
        allow_private_http=settings.bc_allow_private_http,
    )
    conn = connect(settings.database_url)
    conn.autocommit = True
    conn.execute("SET statement_timeout = '120min'")
    locked = False
    try:
        locked_row = conn.execute("SELECT pg_try_advisory_lock(%s) AS locked", (LOCK_KEY,)).fetchone()
        if not locked_row["locked"]:
            raise SystemExit("A books sync is already running.")
        locked = True
        actor = service._actor(conn)
        service._require_metadata(conn, client)
        for row in ledger_gap:
            company = conn.execute(
                """
                SELECT c.id, c.external_company_key, c.entity_id, e.name,
                       i.code AS instance_code
                FROM source.company c
                JOIN core.entity e ON e.id = c.entity_id
                JOIN source.instance i ON i.id = c.instance_id
                WHERE c.external_company_key = %s
                """,
                (row["external_company_key"],),
            ).fetchone()
            print(f"ledger backfill {company['name']} {company['external_company_key']}", flush=True)
            try:
                if "bankAccountLedgerEntries" not in service._remote:
                    print("  skipped — endpoint not published", flush=True)
                    continue
                service._sync_ledger(
                    conn, client, company, actor,
                    "bankAccountLedgerEntries", None, DATE_FROM, DATE_TO,
                )
                with conn.transaction():
                    service.refresh_tasks(conn, company["entity_id"])
                print(f"  ledger ok {company['name']}", flush=True)
            except Exception as exc:
                detail = redact(str(exc), settings.secret_values())
                print(f"  ledger failed {company['name']}: {detail}", flush=True)
                service._notice(conn, "ERROR", f"{company['name']} bank ledger backfill failed. {detail}")
    finally:
        if locked:
            try:
                conn.execute("SELECT pg_advisory_unlock(%s)", (LOCK_KEY,))
            except Exception:
                pass
        conn.close()
        client.close()
else:
    print("no ledger gaps", flush=True)

print("=== final coverage ===", flush=True)
with app_connection() as conn:
    for row in conn.execute(
        """
        SELECT e.name,
               (SELECT COUNT(*) FROM finance.account a WHERE a.entity_id = e.id) AS accounts,
               (SELECT COUNT(*) FROM finance.gl_entry g WHERE g.entity_id = e.id AND NOT g.source_deleted) AS gl,
               (SELECT COUNT(*) FROM finance.bank_account b WHERE b.entity_id = e.id) AS banks,
               (SELECT COUNT(*) FROM finance.bank_ledger_entry l WHERE l.entity_id = e.id AND NOT l.source_deleted) AS bank_ledger
        FROM core.entity e
        JOIN source.company c ON c.entity_id = e.id
        ORDER BY e.name
        """
    ):
        print(dict(row), flush=True)
PY

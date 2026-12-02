"""One-shot: fill finance.bank_account.bank_institution from BC account names."""

from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.db import app_connection
from app.queries import infer_bank_institution
from app.settings import load_settings


def main() -> int:
    load_settings()
    updated = 0
    with app_connection() as conn:
        has_col = conn.execute(
            """
            SELECT EXISTS (
              SELECT 1 FROM information_schema.columns
              WHERE table_schema = 'finance' AND table_name = 'bank_account'
                AND column_name = 'bank_institution'
            ) AS ok
            """
        ).fetchone()["ok"]
        if not has_col:
            print("bank_institution column missing — apply migration 009 first")
            return 1
        rows = conn.execute(
            """
            SELECT id, bank_name, bank_institution, currency_code
            FROM finance.bank_account
            ORDER BY id
            """
        ).fetchall()
        for row in rows:
            inferred = infer_bank_institution(row["bank_name"])
            if not inferred:
                continue
            current = (row["bank_institution"] or "").strip()
            if current:
                continue
            conn.execute(
                "UPDATE finance.bank_account SET bank_institution = %s WHERE id = %s",
                (inferred, row["id"]),
            )
            updated += 1
        conn.commit()
    print(f"updated {updated} bank_institution values")
    return 0


if __name__ == "__main__":
    if not os.environ.get("VGGOS_SECRETS_FILE"):
        wsl_secrets = Path("/mnt/c/Users/Admin/AppData/Local/vggos/secrets.env")
        if wsl_secrets.is_file():
            os.environ["VGGOS_SECRETS_FILE"] = str(wsl_secrets)
    raise SystemExit(main())

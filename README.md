# VGG OS

Group books and a view-only bank-account register. Advancly Technologies NIG Ltd. is the first Business Central company to load. SQL pack v0.3 is the database baseline. This service is separate from the appraisal app.

## Run

PostgreSQL 16 listens on `127.0.0.1:54329`. The application listens on `127.0.0.1:8096`.

```text
python scripts/bootstrap.py
python -m uvicorn app.web:app --host 127.0.0.1 --port 8096
```

The database password and the token encryption key are written to `%LOCALAPPDATA%\vggos\secrets.env`. That file is outside this folder. Business Central fields in it start blank. Put the appraisal publishable key there as `VGG_AUTH_ANON_KEY`. The process refuses to start if that key's role is `service_role`.

Sign in at `http://127.0.0.1:8096` with the appraisal email and password. `POST /api/session` is the only login. The browser cookie is an OS session id: `HttpOnly` and `SameSite=Lax`. On HTTPS it is also `Secure`. Password reset stays on the appraisal site. Browser origins for this service are `http://127.0.0.1:8096`, `http://localhost:8096`, `https://vggos.vgg.tools`, and `https://vgg-os.onrender.com`. They are not appraisal redirect URLs. The public name `vggos.vgg.tools` is DNS only.

Sign-in is limited to permitted accounts in `iam.temp_credential`. `python scripts/seed_temp_logins.py` keeps `admin@vggos.local` and creates the production operator `ops@vggos.vgg.tools`. Passwords stay in the secrets file (`VGGOS_TEMP_ADMIN_PASSWORD`, `VGGOS_OPERATOR_PASSWORD`). These sessions do not call the appraisal project. Appraisal password login stays off until you set `VGGOS_APPRAISAL_LOGIN=1` and load a finance allowlist. Set `VGGOS_TEMP_DB_LOGIN=0` only when appraisal login is ready to replace these accounts.

## Business Central

Do not put the access key in this folder or in the browser. When Elijah provides the live HTTPS base URL, the auth method, the user name, and the access key, put them in the secrets file:

```text
VGGOS_BC_BASE_URL=https://host:port/BC230
VGGOS_BC_API_ROUTE=
VGGOS_BC_AUTH_METHOD=basic
VGGOS_BC_USERNAME=
VGGOS_BC_ACCESS_KEY=
```

The base URL must be HTTPS and must not be an `/ODataV4/` address. Leave `VGGOS_BC_API_ROUTE` blank to use `/api/vgg/finance/v1.0`. Set it to `/api/vgg/integration/v1.0` only if Elijah confirms that is the published route. The service reads companies and continues only if Advancly id `74c0cf04-6359-ef11-a85a-7c1e52340759` is in the list. The posting-date range and the reconciliation month are entered on the Books screen. They are not guessed.

`/health` reports whether the database is up and whether Business Central is configured. It does not return the secret.

## Database

`vendor/VGG_OS_SQL_Pack_v0_3.zip` is the preserved installer. `scripts/bootstrap.py` installs it into an empty database, runs the pack's two test scripts, then applies `db/migrations`. Do not run `install.sql` again after `core.schema_version` contains `0.3.0`.

Bank Account Governance follows the PRD + prototype in `docs/` (v0.3, 17/11/2026). **Live now:** group summary, accounts register, bank relationships (+ detail), governance coverage, reconciliation / statements / tasks / dormancy-rules shells, REG-03 fields, filters, SEC-03 masking with timed reveal, exception tiles, and audit of views/reveals/exports. Screens that need Mono, statements, or bank-provided dormancy show the full UI with **0 / Not available** until those feeds are switched on. Mono is not called. Statement files are not read. Dormancy is stored as a disabled rule with empty thresholds, and no account is flagged.

"""VGG OS web process. The browser does not receive Business Central credentials or appraisal tokens."""

from __future__ import annotations

import csv
import io
import logging
import threading
from datetime import date
from pathlib import Path

from fastapi import FastAPI, File, Form, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from psycopg.types.json import Json

from app.appraisal import default_client
from app.constants import ADVANCLY_DIMENSION_CODES, ADVANCLY_ENTITY_CODE, GROUP_ENTITY_CODE, SQL_PACK_VERSION
from app.db import app_connection
from app.entity_scope import ENTITY_COOKIE, resolve_entity, set_entity_cookie
from app.period_scope import AS_OF_CHOICES, read_as_of
from app.feeds import FeedClosed, MonoClient, StatementFileDrop
from app.iam_config import CSRF_COOKIE, SESSION_COOKIE, AuthKeyRefused, require_anon_key
from app.jwks import JwksCache
from app.login_flow import cookie_is_secure, establish_session, issue_form_csrf, read_sign_in, same
from app.queries import (
    bank_movements,
    bank_name_from_slug,
    bank_relationship_detail,
    bank_relationships,
    dormancy_rule,
    exception_counts,
    filter_register_rows,
    loaded_months,
    movement_accounts,
    movement_months,
    open_tasks,
    overview_board,
    register_coverage,
    register_overview,
    register_row,
    register_rows,
    report_catalogue,
    books_inventory,
    shell_entities,
    shell_period,
    sync_runs,
    trial_balance,
)
from app.rate_limit import RateLimiter
from app.repository import (
    MAX_BYTES,
    add_file,
    add_folder,
    breadcrumbs,
    children,
    clean_name,
    content_disposition,
    delete_node,
    extension_mime,
    file_payload,
    folder_node,
    message_for,
    parse_node_id,
    size_label,
)
from app.redact import ScrubFilter
from app.session_request import end_session, resolve_session
from app.session_store import SessionView
from app.settings import Settings, load_settings
from app.sync_service import SyncService, fail_interrupted_runs

log = logging.getLogger("vggos")
BASE = __import__("pathlib").Path(__file__).resolve().parent
TEMPLATES = Jinja2Templates(directory=str(BASE / "templates"))
_SYNC = {"running": False}
_SYNC_LOCK = threading.Lock()


def install_scrub() -> None:
    for name in ("", "vggos", "httpx", "httpcore", "uvicorn", "uvicorn.access", "uvicorn.error"):
        logger = logging.getLogger(name)
        if not any(isinstance(item, ScrubFilter) for item in logger.filters):
            logger.addFilter(ScrubFilter())
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)


def health_body(database: str, business_central: str) -> dict:
    return {
        "service": "vgg-os",
        "database": database,
        "business_central": business_central,
        "sql_pack": SQL_PACK_VERSION,
    }


def set_session_cookie(response, session_id: str, *, secure: bool) -> None:
    response.set_cookie(
        SESSION_COOKIE,
        session_id,
        max_age=60 * 60 * 12,
        httponly=True,
        secure=secure,
        samesite="lax",
        path="/",
    )


def clear_session_cookie(response, *, secure: bool) -> None:
    response.delete_cookie(SESSION_COOKIE, path="/", secure=secure, httponly=True, samesite="lax")


def clear_stale_csrf_cookie(response) -> None:
    """Drop the old double-submit cookie, including one stored with Secure."""
    for secure in (False, True):
        response.delete_cookie(CSRF_COOKIE, path="/", secure=secure, httponly=True, samesite="lax")


def wants_json(request: Request) -> bool:
    content_type = request.headers.get("content-type", "")
    accept = request.headers.get("accept", "")
    return "application/json" in content_type or "application/json" in accept


def optional_int(value: str | int | None) -> int | None:
    """HTML forms send empty strings for blank fields; treat those as missing."""
    if value is None or value == "":
        return None
    if isinstance(value, int):
        return value
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


def create_app(settings: Settings | None = None, appraisal=None, jwks=None, limiter=None) -> FastAPI:
    current = settings or load_settings()
    require_anon_key(current.auth_anon_key)
    install_scrub()
    app = FastAPI(title="VGG OS", docs_url=None, redoc_url=None)
    app.mount("/static", StaticFiles(directory=str(BASE / "static")), name="static")

    @app.middleware("http")
    async def cache_static(request: Request, call_next):
        response = await call_next(request)
        if request.url.path.startswith("/static/"):
            response.headers["Cache-Control"] = "public, max-age=86400"
        return response
    app.state.settings = current
    app.state.appraisal = appraisal or default_client(current.auth_url, current.auth_anon_key)
    app.state.jwks = jwks or JwksCache()
    app.state.limiter = limiter or RateLimiter()
    if current.database_url:
        try:
            fail_interrupted_runs(current.database_url)
        except Exception:
            log.warning("Could not check for an interrupted sync.")

    def db():
        return app_connection(current)

    def resolved(request: Request):
        return resolve_session(
            request.cookies.get(SESSION_COOKIE, ""),
            current,
            app.state.appraisal,
            app.state.jwks,
            db,
        )

    def login_page(request: Request, error: str | None, status_code: int = 200):
        token = issue_form_csrf(current.session_secret)
        response = TEMPLATES.TemplateResponse(
            request,
            "login.html",
            {"request": request, "csrf": token, "error": error},
            status_code=status_code,
        )
        clear_stale_csrf_cookie(response)
        response.headers["Cache-Control"] = "no-store"
        # Chrome sends Origin: null on a form post when this is no-referrer,
        # and sign-in rejects that before it reads the password.
        response.headers["Referrer-Policy"] = "same-origin"
        return response

    def page(request: Request, session: SessionView, name: str, **context):
        scopes = session.scopes
        entities = context.get("shell_entities")
        active = context.get("active_entity")
        entity_code = context.get("entity_code")
        if entities is None or active is None or entity_code is None or "shell_period" not in context:
            with db() as conn:
                if entities is None:
                    entities = shell_entities(conn)
                if active is None:
                    active = resolve_entity(request, entities)
                if entity_code is None:
                    entity_code = active["code"] if active else ADVANCLY_ENTITY_CODE
                context.setdefault("shell_period", shell_period(conn, entity_code))
        context.update(
            {
                "request": request,
                "csrf": session.csrf,
                "scopes": sorted(scopes),
                "can_export": "export" in scopes,
                "can_sync": "books:sync" in scopes,
                "can_write": "files:write" in scopes,
                "unmasked": "bank:unmask" in scopes,
                "principal_name": session.display_name,
                "sql_pack": SQL_PACK_VERSION,
                "bc_state": current.bc_state(),
                "shell_entities": entities or [],
                "active_entity": active,
                "entity_code": entity_code,
                "as_of_choices": AS_OF_CHOICES,
            }
        )
        context.setdefault("period_view", read_as_of(request))
        response = TEMPLATES.TemplateResponse(request, name, context)
        response.headers["Cache-Control"] = "no-store"
        if entity_code:
            set_entity_cookie(response, entity_code, secure=cookie_is_secure(request))
        return response

    def hinted_entity(request: Request) -> str:
        query = (request.query_params.get("entity") or "").strip()
        cookie = (request.cookies.get(ENTITY_COOKIE) or "").strip()
        return query or cookie or ADVANCLY_ENTITY_CODE

    def active_scope(request: Request, conn) -> tuple[list[dict], dict | None, str]:
        entities = shell_entities(conn)
        active = resolve_entity(request, entities)
        code = active["code"] if active else ADVANCLY_ENTITY_CODE
        return entities, active, code

    def signed_in(request: Request):
        found = resolved(request)
        if found.session is None:
            response = RedirectResponse("/login", status_code=303)
            if found.clear_cookie:
                clear_session_cookie(response, secure=cookie_is_secure(request))
            response.headers["Cache-Control"] = "no-store"
            return response
        return found.session

    def guard(request: Request, scope: str):
        session = signed_in(request)
        if not isinstance(session, SessionView):
            return session
        if scope not in session.scopes:
            response = page(request, session, "forbidden.html")
            response.status_code = 403
            return response
        return session

    def guard_api(request: Request, scope: str):
        found = resolved(request)
        if found.session is None:
            response = JSONResponse({"status": "sign-in required"}, status_code=401)
            if found.clear_cookie:
                clear_session_cookie(response, secure=cookie_is_secure(request))
            return response
        if scope not in found.session.scopes:
            return JSONResponse({"status": "not permitted"}, status_code=403)
        return found.session

    @app.get("/health")
    def health():
        database = "down"
        try:
            with db() as conn:
                conn.execute("SELECT 1")
            database = "up"
        except Exception:
            database = "down"
        body = health_body(database, current.bc_state())
        return JSONResponse(body, status_code=200 if database == "up" else 503)

    @app.get("/login", response_class=HTMLResponse)
    def login_form(request: Request):
        found = resolved(request)
        if found.session is not None:
            return RedirectResponse("/", status_code=303)
        response = login_page(request, None)
        if found.clear_cookie:
            clear_session_cookie(response, secure=cookie_is_secure(request))
        return response

    @app.post("/api/session")
    async def open_session(request: Request):
        email, password, csrf_token = await read_sign_in(request)
        try:
            result = establish_session(
                request,
                email,
                password,
                csrf_token,
                current,
                app.state.appraisal,
                app.state.jwks,
                app.state.limiter,
                db,
            )
        finally:
            password = ""
            email = ""
        if result.status == 200 and result.session_id:
            if wants_json(request):
                response = JSONResponse({"ok": True})
            else:
                response = RedirectResponse("/", status_code=303)
            set_session_cookie(response, result.session_id, secure=cookie_is_secure(request))
            response.headers["Cache-Control"] = "no-store"
            response.headers["Referrer-Policy"] = "no-referrer"
            return response
        if wants_json(request):
            response = JSONResponse({"ok": False, "message": result.message}, status_code=result.status)
            response.headers["Cache-Control"] = "no-store"
            response.headers["Referrer-Policy"] = "no-referrer"
            return response
        return login_page(request, result.message, result.status)

    @app.post("/logout")
    def logout(request: Request, csrf_token: str = Form("")):
        found = resolved(request)
        if found.session is not None and not same(csrf_token, found.session.csrf):
            return RedirectResponse("/", status_code=303)
        end_session(request.cookies.get(SESSION_COOKIE, ""), current, app.state.appraisal, db)
        response = RedirectResponse("/login", status_code=303)
        clear_session_cookie(response, secure=cookie_is_secure(request))
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.get("/", response_class=HTMLResponse)
    def home(request: Request):
        session = guard(request, "books:read")
        if not isinstance(session, SessionView):
            return session
        with db() as conn:
            hinted = hinted_entity(request)
            board = overview_board(conn, hinted)
            entities = board.get("shell_entities") or []
            active = resolve_entity(request, entities)
            entity_code = active["code"] if active else hinted
            if active and entity_code != hinted:
                board = overview_board(conn, entity_code, entities=entities)
            totals = board.get("totals") or {}
            payload = {
                "company_count": totals.get("companies", 0),
                "account_count": board.get("account_count", 0),
                "gl_count": board.get("gl_count", 0),
                "bank_count": board.get("bank_count", 0),
                "task_count": board.get("task_count", 0),
                "file_count": board.get("file_count", 0),
                "movement_count": board.get("movement_count", 0),
                "report_count": board.get("report_count", 0),
                "published_report_count": board.get("published_report_count", 0),
                "pending_report_count": board.get("pending_report_count", 0),
                "companies": board.get("companies") or [],
                "library": board.get("library") or [],
                "recent_gl": board.get("recent_gl") or [],
                "trial_months": board.get("trial_months") or [],
                "movement_months_list": board.get("movement_months") or [],
                "shell_entities": entities,
                "active_entity": active,
                "entity_code": entity_code,
                "shell_period": board.get("shell_period"),
            }
        return page(request, session, "overview.html", **payload)

    @app.get("/settings", response_class=HTMLResponse)
    def settings_page(request: Request):
        session = signed_in(request)
        if not isinstance(session, SessionView):
            return session
        return page(request, session, "settings.html")

    @app.get("/books", response_class=HTMLResponse)
    def books(request: Request):
        session = guard(request, "books:read")
        if not isinstance(session, SessionView):
            return session
        with db() as conn:
            inventory = books_inventory(conn)
            runs = sync_runs(conn)
            payload = {
                "dimensions": ADVANCLY_DIMENSION_CODES,
                "runs": runs,
                "sync_running": _SYNC["running"],
                "pull_unavailable": current.pull_unavailable_message(),
                **inventory,
            }
        return page(request, session, "books.html", **payload)

    @app.get("/reports", response_class=HTMLResponse)
    def reports(request: Request):
        session = guard(request, "books:read")
        if not isinstance(session, SessionView):
            return session
        with db() as conn:
            rows = report_catalogue(conn)
        return page(request, session, "reports.html", reports=rows)

    def repository_location(parent, error: str = "") -> str:
        base = "/repositories" if parent is None else f"/repositories/{parent}"
        if error:
            return f"{base}?error={error}"
        return base

    def repository_screen(request: Request, session: SessionView, node_id: str | None):
        with db() as conn:
            folder = None
            if node_id is not None:
                parsed = parse_node_id(node_id)
                folder = folder_node(conn, parsed) if parsed is not None else None
                if folder is None:
                    return RedirectResponse("/repositories", status_code=303)
            parent = None if folder is None else folder["id"]
            crumbs = [] if parent is None else breadcrumbs(conn, parent)
            nodes = [
                {**node, "size_label": size_label(node["size_bytes"])}
                for node in children(conn, parent)
            ]
        return page(
            request,
            session,
            "repositories.html",
            folder=folder,
            crumbs=crumbs,
            nodes=nodes,
            notice=message_for(request.query_params.get("error")),
        )

    @app.get("/repositories", response_class=HTMLResponse)
    def repositories(request: Request):
        session = guard(request, "books:read")
        if not isinstance(session, SessionView):
            return session
        return repository_screen(request, session, None)

    @app.get("/repositories/{node_id}", response_class=HTMLResponse)
    def repository_folder(request: Request, node_id: str):
        session = guard(request, "books:read")
        if not isinstance(session, SessionView):
            return session
        return repository_screen(request, session, node_id)

    @app.get("/repositories/{node_id}/file")
    def repository_file(request: Request, node_id: str):
        session = guard(request, "books:read")
        if not isinstance(session, SessionView):
            return session
        parsed = parse_node_id(node_id)
        if parsed is None:
            return Response("Not found", status_code=404)
        with db() as conn:
            payload = file_payload(conn, parsed)
        if payload is None:
            return Response("Not found", status_code=404)
        return Response(
            bytes(payload["content"]),
            media_type=payload["mime"] or "application/octet-stream",
            headers={
                "Content-Disposition": content_disposition(payload["name"]),
                "Cache-Control": "no-store",
                "X-Content-Type-Options": "nosniff",
            },
        )

    @app.post("/repositories/upload")
    async def repository_upload(
        request: Request,
        csrf_token: str = Form(""),
        parent_id: str = Form(""),
        upload: UploadFile | None = File(None),
    ):
        session = guard(request, "files:write")
        if not isinstance(session, SessionView):
            return session
        parent = None
        if parent_id.strip():
            parent = parse_node_id(parent_id)
            if parent is None:
                return RedirectResponse("/repositories?error=folder", status_code=303)
        if not same(csrf_token, session.csrf):
            return RedirectResponse(repository_location(parent), status_code=303)
        filename = upload.filename if upload is not None else ""
        name = clean_name(Path(filename or "").name)
        if name is None:
            return RedirectResponse(repository_location(parent, "name"), status_code=303)
        if extension_mime(name) is None:
            return RedirectResponse(repository_location(parent, "type"), status_code=303)
        content = b""
        total = 0
        too_large = False
        if upload is not None:
            while True:
                block = await upload.read(1024 * 1024)
                if not block:
                    break
                total += len(block)
                if total > MAX_BYTES:
                    too_large = True
                    break
                content += block
        if too_large:
            return RedirectResponse(repository_location(parent, "size"), status_code=303)
        if not content:
            return RedirectResponse(repository_location(parent, "empty"), status_code=303)
        with db() as conn:
            code = add_file(conn, parent, name, content, session.principal_id)
        return RedirectResponse(repository_location(parent, code), status_code=303)

    @app.post("/repositories/folder")
    def repository_new_folder(
        request: Request,
        csrf_token: str = Form(""),
        parent_id: str = Form(""),
        name: str = Form(""),
    ):
        session = guard(request, "files:write")
        if not isinstance(session, SessionView):
            return session
        parent = None
        if parent_id.strip():
            parent = parse_node_id(parent_id)
            if parent is None:
                return RedirectResponse("/repositories?error=folder", status_code=303)
        if not same(csrf_token, session.csrf):
            return RedirectResponse(repository_location(parent), status_code=303)
        with db() as conn:
            code = add_folder(conn, parent, name, session.principal_id)
        return RedirectResponse(repository_location(parent, code), status_code=303)

    @app.post("/repositories/{node_id}/delete")
    def repository_delete(request: Request, node_id: str, csrf_token: str = Form("")):
        session = guard(request, "files:write")
        if not isinstance(session, SessionView):
            return session
        parsed = parse_node_id(node_id)
        if parsed is None or not same(csrf_token, session.csrf):
            return RedirectResponse("/repositories", status_code=303)
        with db() as conn:
            code, parent = delete_node(conn, parsed, session.principal_id)
        if code:
            return RedirectResponse("/repositories?error=folder", status_code=303)
        return RedirectResponse(repository_location(parent), status_code=303)

    @app.post("/sync")
    def start_sync(
        request: Request,
        csrf_token: str = Form(""),
        date_from: str = Form(""),
        date_to: str = Form(""),
        year: str = Form(""),
        month: str = Form(""),
        scope: str = Form("all"),
    ):
        session = guard(request, "books:sync")
        if not isinstance(session, SessionView):
            return session
        if not same(csrf_token, session.csrf):
            return RedirectResponse("/books", status_code=303)
        if current.connection_blockers():
            return RedirectResponse("/books", status_code=303)
        try:
            parsed_from = date.fromisoformat(date_from)
            parsed_to = date.fromisoformat(date_to)
            parsed_year = int(year)
            parsed_month = int(month)
            if not 1 <= parsed_month <= 12:
                raise ValueError
        except ValueError:
            return RedirectResponse("/books", status_code=303)
        all_companies = scope.strip().lower() != "one"
        principal_id = session.principal_id
        with _SYNC_LOCK:
            if _SYNC["running"]:
                return RedirectResponse("/books", status_code=303)
            _SYNC["running"] = True

        def work():
            try:
                service = SyncService(current)
                if all_companies:
                    service.run_all_companies(
                        parsed_from, parsed_to, parsed_year, parsed_month, actor_id=principal_id
                    )
                else:
                    service.run_advancly(
                        parsed_from, parsed_to, parsed_year, parsed_month, actor_id=principal_id
                    )
            finally:
                with _SYNC_LOCK:
                    _SYNC["running"] = False

        threading.Thread(target=work, daemon=True).start()
        return RedirectResponse("/books", status_code=303)

    @app.post("/bank-accounts/check")
    def refresh_check(request: Request, csrf_token: str = Form("")):
        session = guard(request, "bank:read")
        if not isinstance(session, SessionView):
            return session
        if not same(csrf_token, session.csrf):
            return RedirectResponse("/bank-accounts/register", status_code=303)
        with db() as conn:
            _entities, _active, entity_code = active_scope(request, conn)
            row = conn.execute("SELECT id FROM core.entity WHERE code = %s", (entity_code,)).fetchone()
            if row:
                with conn.transaction():
                    SyncService(current).refresh_tasks(conn, row["id"])
            conn.commit()
        return RedirectResponse("/bank-accounts/register", status_code=303)

    @app.get("/trial-balance", response_class=HTMLResponse)
    def trial(request: Request, year: int | None = None, month: int | None = None):
        session = guard(request, "books:read")
        if not isinstance(session, SessionView):
            return session
        with db() as conn:
            entities, active, entity_code = active_scope(request, conn)
            months = loaded_months(conn, entity_code)
            if (year is None or month is None) and months:
                year, month = months[0]
            report = None
            if year and month and 1 <= month <= 12:
                report = trial_balance(conn, year, month, entity_code)
            period = (year, month) if year and month else (months[0] if months else None)
        return page(
            request,
            session,
            "trial_balance.html",
            months=months,
            report=report,
            year=year,
            month=month,
            shell_entities=entities,
            active_entity=active,
            entity_code=entity_code,
            shell_period=period,
        )

    @app.get("/trial-balance.csv")
    def trial_csv(request: Request, year: int, month: int):
        session = guard(request, "books:read")
        if not isinstance(session, SessionView):
            return session
        if "export" not in session.scopes:
            return JSONResponse({"status": "not permitted"}, status_code=403)
        with db() as conn:
            _entities, _active, entity_code = active_scope(request, conn)
            report = trial_balance(conn, year, month, entity_code)
            _export(
                conn,
                session.principal_id,
                "trial-balance",
                {"entity": entity_code, "year": year, "month": month},
                len(report["rows"]),
            )
            conn.commit()
        return Response(_trial_csv(report), media_type="text/csv", headers={"Cache-Control": "no-store"})

    @app.get("/bank-accounts", response_class=HTMLResponse)
    def bank_group_summary(request: Request):
        session = guard(request, "bank:read")
        if not isinstance(session, SessionView):
            return session
        period_view = read_as_of(request)
        with db() as conn:
            entities, active, entity_code = active_scope(request, conn)
            board = overview_board(conn, entity_code, entities=entities)
            totals = board.get("totals") or {}
            # Group summary is group-wide; company tabs still scope books/TB elsewhere.
            bank_report = bank_relationships(conn, GROUP_ENTITY_CODE, unmask=False)
            tasks = open_tasks(conn, GROUP_ENTITY_CODE)
            coverage = bank_report.get("coverage")
            exceptions = exception_counts(bank_report.get("rows") or [], tasks)
            bank_report["exceptions"] = exceptions
            holding_companies = [
                row for row in (board.get("companies") or []) if int(row.get("bank_accounts") or 0) > 0
            ]
            _audit(
                conn,
                session.principal_id,
                "BANK_GROUP_SUMMARY_VIEW",
                "bank_register",
                entity_code,
                {"accounts": bank_report.get("account_count"), "banks": bank_report.get("bank_count")},
            )
            conn.commit()
        return page(
            request,
            session,
            "bank_summary.html",
            period_view=period_view,
            company_count=len(holding_companies) or totals.get("companies", 0),
            bank_report=bank_report,
            coverage=coverage,
            exceptions=exceptions,
            companies=holding_companies or (board.get("companies") or []),
            shell_entities=[],
            active_entity=None,
            entity_code=GROUP_ENTITY_CODE,
            shell_period=None,
            last_daily_run=None,
            show_usd=False,
        )

    @app.get("/bank-accounts/register", response_class=HTMLResponse)
    def banks(request: Request):
        session = guard(request, "bank:read")
        if not isinstance(session, SessionView):
            return session
        # PRD SEC-03: numbers stay masked on the register; reveal is one-account timed (PRM-02).
        period_view = read_as_of(request, default="last_30")
        with db() as conn:
            active_scope(request, conn)
            # Accounts register is the group inventory; company filter narrows rows.
            all_rows = register_rows(conn, GROUP_ENTITY_CODE, unmask=False)
            filters = {
                "bank": (request.query_params.get("bank") or "").strip() or None,
                "account_type": (request.query_params.get("type") or "").strip() or None,
                "status": (request.query_params.get("status") or "").strip() or None,
                "owner": (request.query_params.get("owner") or "").strip() or None,
                "currency": (request.query_params.get("currency") or "").strip() or None,
                "route": (request.query_params.get("route") or "").strip() or None,
                "sync": (request.query_params.get("sync") or "").strip() or None,
                "q": (request.query_params.get("q") or "").strip() or None,
                "company": (request.query_params.get("company") or "").strip() or None,
            }
            rows = filter_register_rows(all_rows, **{k: v for k, v in filters.items() if k != "company"})
            if filters["company"]:
                key = filters["company"].lower()
                rows = [r for r in rows if (r.get("entity_name") or "").lower() == key]
            coverage = register_coverage(all_rows)
            overview = register_overview(all_rows)
            tasks = open_tasks(conn, GROUP_ENTITY_CODE)
            exceptions = exception_counts(all_rows, tasks)
            rule = dormancy_rule(conn)
            _audit(
                conn,
                session.principal_id,
                "BANK_REGISTER_VIEW",
                "bank_register",
                GROUP_ENTITY_CODE,
                {"filters": {k: v for k, v in filters.items() if v}, "rows": len(rows)},
            )
            conn.commit()
        sync_options = sorted({r["sync_status"] for r in all_rows if r.get("sync_status")})
        if any("awaiting" in (r.get("route_status") or "").lower() for r in all_rows):
            if "Awaiting data route" not in sync_options:
                sync_options.append("Awaiting data route")
        filter_options = {
            "companies": sorted({r["entity_name"] for r in all_rows if r.get("entity_name")}),
            "banks": sorted({r["bank_institution"] for r in all_rows}),
            "types": sorted({r["account_type"] for r in all_rows}),
            "statuses": ["Active", "Inactive", "Dormant", "Closed"],
            "currencies": sorted({r["currency_code"] for r in all_rows if r.get("currency_code")}),
            "syncs": sync_options,
        }
        return page(
            request,
            session,
            "bank_accounts.html",
            rows=rows,
            all_rows=all_rows,
            coverage=coverage,
            overview=overview,
            exceptions=exceptions,
            filters=filters,
            filter_options=filter_options,
            rule=rule,
            period_view=period_view,
            date_from=(request.query_params.get("from") or "").strip(),
            date_to=(request.query_params.get("to") or "").strip(),
            # Register is a group inventory with its own company filter; do not
            # surface the finance company/period strip on this screen.
            shell_entities=[],
            active_entity=None,
            entity_code=GROUP_ENTITY_CODE,
            shell_period=None,
            can_reveal="bank:unmask" in session.scopes,
        )

    @app.get("/bank-accounts/{account_id}", response_class=HTMLResponse)
    def bank_account_detail(request: Request, account_id: int):
        session = guard(request, "bank:read")
        if not isinstance(session, SessionView):
            return session
        period_view = read_as_of(request)
        with db() as conn:
            entities, active, entity_code = active_scope(request, conn)
            account = register_row(conn, account_id, GROUP_ENTITY_CODE, unmask=False)
            if account is not None:
                _audit(
                    conn,
                    session.principal_id,
                    "BANK_ACCOUNT_VIEW",
                    "bank_account",
                    str(account_id),
                    {"entity": entity_code, "bc_account_id": account.get("bc_account_id")},
                )
                conn.commit()
        if account is None:
            return RedirectResponse("/bank-accounts/register", status_code=303)
        return page(
            request,
            session,
            "bank_account_detail.html",
            account=account,
            period_view=period_view,
            shell_entities=entities,
            active_entity=active,
            entity_code=entity_code,
            can_reveal="bank:unmask" in session.scopes,
        )

    @app.post("/bank-accounts/{account_id}/reveal")
    def bank_account_reveal(request: Request, account_id: int):
        """PRM-02: reveal one account number at a time; client masks again after 30s."""
        session = guard_api(request, "bank:unmask")
        if not isinstance(session, SessionView):
            return session
        csrf = request.headers.get("x-csrf-token") or ""
        if not same(csrf, session.csrf):
            return JSONResponse({"status": "not permitted"}, status_code=403)
        with db() as conn:
            entities, active, entity_code = active_scope(request, conn)
            account = register_row(conn, account_id, entity_code, unmask=True)
            if account is None or not account.get("account_number_full"):
                _audit(
                    conn,
                    session.principal_id,
                    "BANK_NUMBER_REVEAL",
                    "bank_account",
                    str(account_id),
                    {"outcome": "missing"},
                )
                conn.commit()
                return JSONResponse({"status": "not found"}, status_code=404)
            _audit(
                conn,
                session.principal_id,
                "BANK_NUMBER_REVEAL",
                "bank_account",
                str(account_id),
                {"entity": entity_code, "bc_account_id": account.get("bc_account_id")},
            )
            conn.commit()
        return JSONResponse(
            {
                "status": "ok",
                "account_id": account_id,
                "account_number": account["account_number_full"],
                "expires_in_seconds": 30,
            }
        )

    @app.get("/bank-relationships", response_class=HTMLResponse)
    def banks_relationships(request: Request):
        session = guard(request, "bank:read")
        if not isinstance(session, SessionView):
            return session
        period_view = read_as_of(request, default="last_30")
        currency = (request.query_params.get("currency") or "").strip().upper() or None
        with db() as conn:
            entities, active, entity_code = active_scope(request, conn)
            # SEC-03: relationship tables stay masked. Group view spans all companies.
            report = bank_relationships(conn, GROUP_ENTITY_CODE, unmask=False)
        if currency and currency not in {"NGN EQUIVALENT", "ALL", "NGN_EQUIVALENT"}:
            filtered_rows = [r for r in report.get("rows") or [] if (r.get("currency_code") or "").upper() == currency]
            # Rebuild bank buckets for the filtered currency tunnel.
            from decimal import Decimal

            from app.money import money_text
            from app.queries import bank_slug

            by_bank: dict[str, dict] = {}
            total = Decimal("0")
            for row in filtered_rows:
                key = row["bank_institution"]
                bucket = by_bank.setdefault(
                    key,
                    {
                        "name": key,
                        "accounts": 0,
                        "active": 0,
                        "inactive": 0,
                        "closed": 0,
                        "dormant": 0,
                        "entities": set(),
                        "balance_lcy": Decimal("0"),
                        "entries": 0,
                    },
                )
                bucket["accounts"] += 1
                if row.get("lifecycle_status") == "Closed":
                    bucket["closed"] += 1
                    bucket["inactive"] += 1
                elif row.get("active"):
                    bucket["active"] += 1
                else:
                    bucket["inactive"] += 1
                bucket["entities"].add(row["entity_name"])
                bucket["entries"] += int(row.get("entries") or 0)
                lcy = row.get("book_balance_lcy")
                if lcy is None:
                    lcy = row.get("book_balance")
                if lcy is not None:
                    if not isinstance(lcy, Decimal):
                        lcy = Decimal(str(lcy))
                    bucket["balance_lcy"] += lcy
                    total += lcy
            banks = []
            for bucket in by_bank.values():
                share = (bucket["balance_lcy"] / total * Decimal("100")) if total else Decimal("0")
                banks.append(
                    {
                        "name": bucket["name"],
                        "slug": bank_slug(bucket["name"]),
                        "subsidiaries": len(bucket["entities"]),
                        "accounts": bucket["accounts"],
                        "active": bucket["active"],
                        "inactive": bucket["inactive"],
                        "dormant": 0,
                        "closed": bucket["closed"],
                        "balance_lcy": bucket["balance_lcy"],
                        "balance_text": money_text(bucket["balance_lcy"]),
                        "share": float(share),
                        "share_text": f"{share.quantize(Decimal('0.1'))}%",
                        "entries": bucket["entries"],
                    }
                )
            banks.sort(key=lambda item: (-item.get("balance_lcy", 0), -item["accounts"], item["name"].lower()))
            largest = banks[0] if banks else None
            report = {
                **report,
                "banks": banks,
                "account_count": len(filtered_rows),
                "bank_count": len(banks),
                "active_count": sum(1 for r in filtered_rows if r.get("active")),
                "inactive_count": sum(1 for r in filtered_rows if not r.get("active")),
                "closed_count": sum(int(b.get("closed") or 0) for b in banks),
                "subsidiary_count": len({r.get("entity_name") for r in filtered_rows if r.get("entity_name")}),
                "largest_bank_name": largest["name"] if largest else "—",
                "largest_bank_share_text": largest["share_text"] if largest else "—",
                "total_balance_text": money_text(total if total else None),
                "rows": filtered_rows,
            }
        return page(
            request,
            session,
            "bank_relationships.html",
            report=report,
            period_view=period_view,
            currency_filter=currency or "",
            shell_entities=entities,
            active_entity=active,
            entity_code=entity_code,
        )

    @app.get("/bank-coverage", response_class=HTMLResponse)
    def bank_coverage_page(request: Request):
        session = guard(request, "bank:read")
        if not isinstance(session, SessionView):
            return session
        period_view = read_as_of(request)
        with db() as conn:
            entities, active, entity_code = active_scope(request, conn)
            rows = register_rows(conn, GROUP_ENTITY_CODE, unmask=False)
            tasks = open_tasks(conn, GROUP_ENTITY_CODE)
            coverage = register_coverage(rows)
            exceptions = exception_counts(rows, tasks)
        return page(
            request,
            session,
            "bank_coverage.html",
            coverage=coverage,
            exceptions=exceptions,
            period_view=period_view,
            shell_entities=entities,
            active_entity=active,
            entity_code=entity_code,
        )

    @app.get("/bank-reconciliation", response_class=HTMLResponse)
    def bank_reconciliation_page(request: Request):
        session = guard(request, "bank:read")
        if not isinstance(session, SessionView):
            return session
        period_view = read_as_of(request)
        with db() as conn:
            entities, active, entity_code = active_scope(request, conn)
            rows = register_rows(conn, GROUP_ENTITY_CODE, unmask=False)
        # Bank-side feed not live: every account is "not yet fed" with BC book balance only.
        return page(
            request,
            session,
            "bank_reconciliation.html",
            rows=rows,
            account_count=len(rows),
            fed_count=0,
            matched_count=0,
            variance_count=0,
            period_view=period_view,
            shell_entities=entities,
            active_entity=active,
            entity_code=entity_code,
        )

    @app.get("/bank-statements", response_class=HTMLResponse)
    def bank_statements_page(request: Request):
        session = guard(request, "bank:read")
        if not isinstance(session, SessionView):
            return session
        period_view = read_as_of(request)
        with db() as conn:
            entities, active, entity_code = active_scope(request, conn)
            rows = register_rows(conn, GROUP_ENTITY_CODE, unmask=False)
        statement_accounts = [
            row
            for row in rows
            if (row.get("data_route") or "").upper() in {"STATEMENT_FILE", "SHAREPOINT", "STATEMENT"}
            or "statement" in (row.get("route_status") or "").lower()
        ]
        awaiting_route = sum(
            1 for row in rows if (row.get("route_status") or "") in ("Awaiting route", "Unlinked")
        )
        return page(
            request,
            session,
            "bank_statements.html",
            statement_accounts=statement_accounts,
            awaiting_route_count=awaiting_route,
            period_view=period_view,
            shell_entities=entities,
            active_entity=active,
            entity_code=entity_code,
        )

    @app.get("/bank-tasks", response_class=HTMLResponse)
    def bank_tasks_page(request: Request):
        session = guard(request, "bank:read")
        if not isinstance(session, SessionView):
            return session
        period_view = read_as_of(request)
        with db() as conn:
            entities, active, entity_code = active_scope(request, conn)
            tasks = open_tasks(conn, GROUP_ENTITY_CODE)
            rows = register_rows(conn, GROUP_ENTITY_CODE, unmask=False)
        grouped = {
            "IN_BC_NO_FEED": [task for task in tasks if task["mismatch_code"] == "IN_BC_NO_FEED"],
            "FEED_WITHOUT_BC": [task for task in tasks if task["mismatch_code"] == "FEED_WITHOUT_BC"],
            "LINKED_STALE": [task for task in tasks if task["mismatch_code"] == "LINKED_STALE"],
        }
        ungoverned_rows = [
            row for row in rows if (row.get("governance_status") or "") == "Ungoverned" or not row.get("accountable_owner")
        ]
        return page(
            request,
            session,
            "bank_tasks.html",
            grouped=grouped,
            ungoverned_rows=ungoverned_rows,
            period_view=period_view,
            shell_entities=entities,
            active_entity=active,
            entity_code=entity_code,
        )

    @app.get("/bank-dormancy-rules", response_class=HTMLResponse)
    def bank_dormancy_rules_page(request: Request):
        session = guard(request, "bank:read")
        if not isinstance(session, SessionView):
            return session
        period_view = read_as_of(request)
        with db() as conn:
            entities, active, entity_code = active_scope(request, conn)
            rule = dormancy_rule(conn)
            rows = register_rows(conn, GROUP_ENTITY_CODE, unmask=False)
        erp_open = sum(1 for row in rows if (row.get("lifecycle_status") or "") == "Open")
        erp_closed = sum(1 for row in rows if (row.get("lifecycle_status") or "") == "Closed")
        erp_inactive = sum(1 for row in rows if not row.get("active") and (row.get("lifecycle_status") or "") != "Closed")
        return page(
            request,
            session,
            "bank_dormancy_rules.html",
            rule=rule,
            account_count=len(rows),
            erp_open_count=erp_open,
            erp_closed_count=erp_closed,
            erp_inactive_count=erp_inactive,
            period_view=period_view,
            shell_entities=entities,
            active_entity=active,
            entity_code=entity_code,
        )

    @app.get("/bank-relationships/{bank_slug}", response_class=HTMLResponse)
    def banks_relationship_detail(request: Request, bank_slug: str):
        session = guard(request, "bank:read")
        if not isinstance(session, SessionView):
            return session
        bank_name = bank_name_from_slug(bank_slug)
        period_view = read_as_of(request, default="last_30")
        f_company = (request.query_params.get("company") or "").strip() or None
        f_currency = (request.query_params.get("currency") or "").strip() or None
        f_status = (request.query_params.get("status") or "").strip() or None
        f_sync = (request.query_params.get("sync") or "").strip() or None
        f_q = (request.query_params.get("q") or "").strip().lower() or None
        with db() as conn:
            entities, active, entity_code = active_scope(request, conn)
            detail = bank_relationship_detail(conn, bank_name, GROUP_ENTITY_CODE, unmask=False)
        if detail is None:
            return RedirectResponse("/bank-relationships", status_code=303)
        full_accounts = list(detail.get("accounts") or [])
        accounts = full_accounts
        if f_company:
            accounts = [r for r in accounts if (r.get("entity_name") or "") == f_company]
        if f_currency:
            accounts = [r for r in accounts if (r.get("currency_code") or "") == f_currency]
        if f_status:
            accounts = [r for r in accounts if (r.get("lifecycle_status") or "") == f_status]
        if f_sync:
            accounts = [r for r in accounts if (r.get("sync_status") or "") == f_sync]
        if f_q:
            accounts = [
                r
                for r in accounts
                if f_q
                in " ".join(
                    [
                        str(r.get("bank_name") or ""),
                        str(r.get("account_display") or ""),
                        str(r.get("entity_name") or ""),
                    ]
                ).lower()
            ]
        detail = {**detail, "accounts": accounts}
        filter_options = {
            "companies": sorted({r["entity_name"] for r in full_accounts if r.get("entity_name")}),
            "currencies": sorted({r["currency_code"] for r in full_accounts if r.get("currency_code")}),
            "statuses": sorted({r.get("lifecycle_status") for r in full_accounts if r.get("lifecycle_status")}),
            "syncs": sorted({r.get("sync_status") for r in full_accounts if r.get("sync_status")}),
        }
        return page(
            request,
            session,
            "bank_relationship_detail.html",
            detail=detail,
            period_view=period_view,
            filters={
                "company": f_company or "",
                "currency": f_currency or "",
                "status": f_status or "",
                "sync": f_sync or "",
                "q": f_q or "",
            },
            filter_options=filter_options,
            shell_entities=entities,
            active_entity=active,
            entity_code=entity_code,
        )

    @app.get("/bank-movements", response_class=HTMLResponse)
    def movements(
        request: Request,
        account_id: str | None = None,
        year: str | None = None,
        month: str | None = None,
    ):
        session = guard(request, "bank:read")
        if not isinstance(session, SessionView):
            return session
        parsed_account = optional_int(account_id)
        parsed_year = optional_int(year)
        parsed_month = optional_int(month)
        chosen_account = parsed_account if parsed_account and parsed_account > 0 else None
        chosen_year = parsed_year if parsed_year and parsed_year >= 2000 else None
        chosen_month = parsed_month if parsed_month and 1 <= parsed_month <= 12 else None
        if (chosen_year is None) != (chosen_month is None):
            chosen_year = None
            chosen_month = None
        with db() as conn:
            entities, active, entity_code = active_scope(request, conn)
            accounts = movement_accounts(conn, entity_code)
            months = movement_months(conn, entity_code)
            query = request.query_params
            if (
                chosen_year is None
                and chosen_month is None
                and months
                and "year" not in query
                and "month" not in query
            ):
                chosen_year, chosen_month = months[0]
            report = bank_movements(conn, entity_code, chosen_account, chosen_year, chosen_month)
            period = (chosen_year, chosen_month) if chosen_year and chosen_month else (months[0] if months else None)
        return page(
            request,
            session,
            "bank_movements.html",
            accounts=accounts,
            months=months,
            report=report,
            account_id=chosen_account,
            year=chosen_year,
            month=chosen_month,
            shell_entities=entities,
            active_entity=active,
            entity_code=entity_code,
            shell_period=period,
        )

    @app.get("/bank-movements.csv")
    def movements_csv(
        request: Request,
        account_id: str | None = None,
        year: str | None = None,
        month: str | None = None,
    ):
        session = guard(request, "bank:read")
        if not isinstance(session, SessionView):
            return session
        if "export" not in session.scopes:
            return JSONResponse({"status": "not permitted"}, status_code=403)
        parsed_account = optional_int(account_id)
        parsed_year = optional_int(year)
        parsed_month = optional_int(month)
        chosen_account = parsed_account if parsed_account and parsed_account > 0 else None
        chosen_year = parsed_year if parsed_year and parsed_year >= 2000 else None
        chosen_month = parsed_month if parsed_month and 1 <= parsed_month <= 12 else None
        if (chosen_year is None) != (chosen_month is None):
            chosen_year = None
            chosen_month = None
        with db() as conn:
            _entities, _active, entity_code = active_scope(request, conn)
            report = bank_movements(conn, entity_code, chosen_account, chosen_year, chosen_month, limit=None)
            _export(
                conn,
                session.principal_id,
                "bank-movements",
                {
                    "entity": entity_code,
                    "account_id": chosen_account,
                    "year": chosen_year,
                    "month": chosen_month,
                },
                report["total_rows"],
            )
            conn.commit()
        buffer = io.StringIO()
        writer = csv.writer(buffer)
        writer.writerow(
            [
                "posting_date",
                "bank_name",
                "account_display",
                "document_type",
                "document_number",
                "description",
                "currency",
                "amount",
                "amount_lcy",
                "open",
                "statement_status",
                "reversed",
            ]
        )
        for row in report["rows"]:
            writer.writerow(
                [
                    row["posting_date"],
                    row["bank_name"],
                    row["account_display"],
                    row["document_type"] or "",
                    row["document_number"] or "",
                    row["description"] or "",
                    row["currency_code"] or "",
                    "" if row["amount"] is None else format(row["amount"], "f"),
                    "" if row["amount_lcy"] is None else format(row["amount_lcy"], "f"),
                    "" if row["open"] is None else ("yes" if row["open"] else "no"),
                    row["statement_status"] or "",
                    "" if row["reversed"] is None else ("yes" if row["reversed"] else "no"),
                ]
            )
        return Response(buffer.getvalue(), media_type="text/csv", headers={"Cache-Control": "no-store"})

    @app.get("/bank-accounts.csv")
    def banks_csv(request: Request):
        session = guard(request, "bank:read")
        if not isinstance(session, SessionView):
            return session
        if "export" not in session.scopes:
            return JSONResponse({"status": "not permitted"}, status_code=403)
        # PRM-03: exports stay masked unless the role also holds bank:unmask.
        unmask = "bank:unmask" in session.scopes
        with db() as conn:
            _entities, _active, entity_code = active_scope(request, conn)
            rows = register_rows(conn, GROUP_ENTITY_CODE, unmask=unmask)
            _export(
                conn,
                session.principal_id,
                "bank-register",
                {"entity": GROUP_ENTITY_CODE, "unmasked": unmask},
                len(rows),
            )
            _audit(
                conn,
                session.principal_id,
                "BANK_REGISTER_EXPORT",
                "bank_register",
                entity_code,
                {"rows": len(rows), "unmasked": unmask},
            )
            conn.commit()
        buffer = io.StringIO()
        writer = csv.writer(buffer)
        number_column = "account_number" if unmask else "masked_account_number"
        writer.writerow(
            [
                "company",
                "bank",
                "account_name",
                number_column,
                "currency",
                "account_type",
                "purpose",
                "accountable_owner",
                "governance_status",
                "activity_status",
                "lifecycle_status",
                "data_route",
                "route_status",
                "sync_status",
                "bc_book_balance",
                "bc_book_balance_lcy",
                "business_central_account_id",
                "in_latest_business_central_list",
                "blocked",
            ]
        )
        for row in rows:
            writer.writerow([
                row["entity_name"],
                row["bank_institution"],
                row["bank_name"],
                row["account_display"],
                row["currency_code"],
                row.get("account_type") or "",
                row.get("purpose") or "",
                row["accountable_owner"] or "",
                row.get("governance_status") or "",
                row.get("activity_status") or "",
                row.get("lifecycle_status") or "",
                row["data_route"],
                row.get("route_status") or "",
                row.get("sync_status") or "",
                "" if row.get("book_balance") is None else format(row["book_balance"], "f"),
                "" if row.get("book_balance_lcy") is None else format(row["book_balance_lcy"], "f"),
                row["bc_account_id"],
                "yes" if row["in_latest_bc_list"] else "no",
                "yes" if not row["active"] else "no",
            ])
        return Response(buffer.getvalue(), media_type="text/csv", headers={"Cache-Control": "no-store"})

    @app.post("/bank-feeds/mono/pull")
    def mono_pull(request: Request):
        session = guard_api(request, "bank:read")
        if not isinstance(session, SessionView):
            return session
        try:
            MonoClient().pull_balances("not-used")
        except FeedClosed as exc:
            return JSONResponse({"status": "closed", "message": str(exc)}, status_code=423)
        return JSONResponse({"status": "closed"}, status_code=423)

    @app.post("/bank-feeds/statement-file")
    async def statement_drop(request: Request):
        session = guard_api(request, "bank:read")
        if not isinstance(session, SessionView):
            return session
        try:
            StatementFileDrop().accept("not-supplied", b"")
        except FeedClosed as exc:
            return JSONResponse({"status": "closed", "message": str(exc)}, status_code=423)
        return JSONResponse({"status": "closed"}, status_code=423)

    return app


def _export(conn, actor_id: int, kind: str, filters: dict, row_count: int) -> None:
    conn.execute(
        """
        INSERT INTO audit.export_event (actor_id, format, filters, row_count, outcome)
        VALUES (%s, 'CSV', %s, %s, 'SUCCESS')
        """,
        (actor_id, Json({"kind": kind, **filters}), row_count),
    )


def _audit(conn, actor_id: int, action: str, object_type: str, object_id: str, details: dict | None = None) -> None:
    """SEC-05 / PRM-*: log register views, reveals and exports."""
    conn.execute(
        """
        INSERT INTO audit.event (actor_id, action, object_type, object_id, outcome, details)
        VALUES (%s, %s, %s, %s, 'SUCCESS', %s)
        """,
        (actor_id, action, object_type, object_id, Json(details or {})),
    )


def _trial_csv(report: dict) -> str:
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(["account", "name", "local_net", "business_central_net", "difference"])
    for row in report["rows"]:
        writer.writerow([
            row["code"],
            row["name"] or "",
            "" if row["local_amount"] is None else format(row["local_amount"], "f"),
            "" if row["bc_amount"] is None else format(row["bc_amount"], "f"),
            "" if row["difference"] is None else format(row["difference"], "f"),
        ])
    return buffer.getvalue()


def _fallback() -> FastAPI:
    fallback = FastAPI(title="VGG OS", docs_url=None, redoc_url=None)

    @fallback.get("/health")
    def health():
        return JSONResponse(health_body("down", "not_configured"), status_code=503)

    return fallback


try:
    app = create_app()
except AuthKeyRefused:
    raise
except RuntimeError:
    app = _fallback()

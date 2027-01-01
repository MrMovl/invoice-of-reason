"""HTTP routes."""

from __future__ import annotations

import hashlib
import json
import re
import sys
from datetime import date, datetime, timedelta
from functools import lru_cache
from decimal import Decimal
from pathlib import Path
from urllib.parse import urlparse

from flask import (
    Blueprint,
    Response,
    abort,
    current_app,
    flash,
    g,
    redirect,
    render_template,
    request,
    send_file,
    session,
    url_for,
)
from markupsafe import Markup

from . import (archive, auditors, auth, backup, chain, db, einvoice, einvoice_out, euer, expenses, export, loginlog, quotes, system,
               turnover, yearlock)
from .config import ConfigError, load_sender
from .pdf import LayoutOverflowError, format_amount, format_date

bp = Blueprint("web", __name__)

STATUS_LABELS = {"open": "Offen", "paid": "Bezahlt", "cancelled": "Storniert"}
SUGGESTION_SOURCES = {
    "xml": "E-Rechnung (XML)",
    "zugferd": "ZUGFeRD/Factur-X (XML im PDF)",
    "text": "PDF-Text",
    "none": "–",
}
EXPENSE_STATUS_LABELS = {"paid": "Bezahlt", "open": "Offen", "void": "Verworfen"}
CONTROL_LABELS = {
    "verify": "Integritätsprüfung",
    "backup": "Backup",
    "restore_test": "Wiederherstellungstest",
    "export": "Datenexport",
}
EVENT_LABELS = {
    "created": "Erstellt",
    "uploaded": "Hochgeladen",
    "reviewed": "Geprüft",
    "updated": "Geändert",
    "imported": "Importiert",
    "notes": "Notiz geändert",
    "status:open": "Auf offen gesetzt",
    "status:paid": "Als bezahlt markiert",
    "status:cancelled": "Storniert",
    "sealed": "Versiegelt",
    "voided": "Verworfen",
    "unvoided": "Verwerfen aufgehoben",
    "status:accepted": "Angenommen",
    "status:rejected": "Abgelehnt",
    "status:expired": "Als abgelaufen markiert",
    "invoiced": "In Rechnung übernommen",
}


def settings():
    return current_app.config["SETTINGS"]


def get_db():
    if "db" not in g:
        g.db = db.connect(settings().db_path)
    return g.db


@bp.app_template_filter("eur")
def eur_filter(cents: int) -> str:
    return format_amount(Decimal(cents) / 100)


@bp.app_template_filter("de_date")
def de_date_filter(iso: str | None) -> str:
    return format_date(date.fromisoformat(iso)) if iso else ""


@bp.app_template_filter("local_date")
def local_date_filter(timestamp: str | None) -> str:
    """A logged UTC timestamp as the server's local date, the date a note written then carries."""
    return format_date(datetime.fromisoformat(timestamp).astimezone().date()) if timestamp else ""


@bp.app_template_filter("money")
def money_filter(amount: Decimal | None, currency: str = "EUR") -> str:
    """E-invoice amounts: euro as usual, other currencies with their ISO code."""
    if amount is None:
        return "–"
    text = format_amount(amount)
    return text if currency in ("EUR", "") else f"{text[:-2]} {currency}"


@bp.app_template_filter("de_num")
def de_num_filter(value: Decimal | None) -> str:
    return f"{value.normalize():f}".replace(".", ",") if value is not None else ""


@bp.app_template_filter("event_label")
def event_label_filter(action: str) -> str:
    return EVENT_LABELS.get(action, action)


@lru_cache(maxsize=64)
def _static_version(folder: str, filename: str) -> str:
    try:
        return hashlib.sha256((Path(folder) / filename).read_bytes()).hexdigest()[:10]
    except OSError:
        return ""


@bp.app_url_defaults
def static_cache_busting(endpoint, values):
    # Caddy passes the app's own cache headers through and adds none, so browsers cache static
    # files heuristically. A content hash in the URL makes every deploy fetch changed CSS/JS
    # immediately instead of mixing new HTML with old CSS.
    # Fonts stay unversioned: style.css loads them by plain URL, and preloads must match it.
    if endpoint == "static" and "filename" in values and "v" not in values \
            and not values["filename"].startswith("fonts/"):
        version = _static_version(current_app.static_folder, values["filename"])
        if version:
            values["v"] = version


@bp.app_context_processor
def inject_globals():
    return {
        "csrf_token": auth.csrf_token,
        "status_labels": STATUS_LABELS,
        "status_label": archive.status_label,
        "expense_status_labels": EXPENSE_STATUS_LABELS,
        "payment_labels": archive.PAYMENT_METHODS,
        "quote_status_labels": quotes.STATUS_NAMES,
        "current_user": session.get("user"),
        "app_version": system.app_version(),
        # A year unlocked after its EÜR was filed is flagged on every page until it is locked again.
        "reopened_years": [r for r in yearlock.reopened(get_db()) if not audit_years() or r["year"] in audit_years()]
        if session.get("user") else [],
        "auditor": auditor(),
        "audit_years": audit_years(),
        "einvoice_enabled": einvoice_out.ISSUING_ENABLED,
        "einvoice_profiles": einvoice_out.PROFILE_NAMES,
    }


# ── Roles (docs/GOBD.md item 11) ─────────────────────────────────────────
#
# The owner may do everything. An auditor (Prüferzugang, Z1) may only read: the role check below
# is the single place that decides it, before any view runs. Deny by default: an auditor reaches
# only the endpoints listed here, and only with GET or HEAD; everything else, every POST and every
# endpoint added later, is refused with 403 until it is listed. Only views that change nothing are
# listed: no form for a new record (a write control), no backup or export creation, not the login
# log (opening it writes pending summary rows), not the backups, the account management or the
# sender data. The one POST is the logout, which ends the auditor's own session and changes no
# data. tests/test_auditor.py walks the URL map and checks every endpoint against this list.
AUDITOR_ENDPOINTS = frozenset({
    "static", "web.healthz", "web.login",
    "web.index",
    "web.invoice_list", "web.invoice_detail", "web.invoice_pdf", "web.invoice_xml",
    "web.quote_list", "web.quote_detail", "web.quote_pdf",
    "web.expense_list", "web.expense_detail", "web.expense_file",
    "web.external_receipts",
    "web.year_list", "web.year_euer", "web.year_euer_line",
    "web.control_log", "web.audit_export_download",
})
AUDITOR_POST_ENDPOINTS = frozenset({"web.logout"})
# Every other endpoint, listed so that a new route has to be put into one of the three sets: the
# URL map test fails for an endpoint in none of them. The role check itself does not read this set.
OWNER_ONLY = frozenset({
    "web.invoice_new", "web.invoice_preview", "web.invoice_create", "web.invoice_cancel", "web.invoice_status",
    "web.invoice_notes",
    "web.quote_new", "web.quote_preview", "web.quote_create", "web.quote_status", "web.quote_notes",
    "web.external_receipt_add",
    "web.expense_upload", "web.expense_update", "web.expense_void", "web.expense_unvoid",
    "web.year_lock", "web.year_unlock",
    "web.backup_list", "web.login_log", "web.backup_create", "web.backup_download", "web.export_create",
    "web.export_download",
    "web.auditor_list", "web.auditor_create", "web.auditor_revoke",
})
READ_ONLY = "Der Prüferzugang ist nur lesend: Diese Seite oder Aktion steht ihm nicht zur Verfügung."


@bp.before_app_request
def role_check():
    if not session.get("user"):
        return None  # login_required handles it
    role = auth.session_role()
    if role == "owner":
        return None
    if role == "auditor":
        user = session["user"]
        problem = auth.auditor_problem(user)
        if problem is None:
            g.auditor = auditors.find(get_db(), user)
            allowed = AUDITOR_POST_ENDPOINTS if request.method == "POST" else \
                AUDITOR_ENDPOINTS if request.method in ("GET", "HEAD") else frozenset()
            if request.endpoint in allowed:
                return None
            abort(403, READ_ONLY)
        # Revoked or expired since the login: the session ends with this request.
        auth.log_event("session_ended", account=user, role="auditor", detail=problem)
        session.clear()
        flash(f"{problem}. Die Sitzung wurde beendet.", "error")
        return redirect(url_for("web.login"))
    # A session that is neither the owner's nor an auditor's, e.g. after the owner's name changed.
    session.clear()
    return redirect(url_for("web.login"))


def auditor() -> auditors.Account | None:
    return g.get("auditor")


def audit_years() -> tuple[str, ...]:
    """The years an auditor is limited to; empty for the owner and for an auditor of all years."""
    account = auditor()
    return account.years if account else ()


def _in_years(expr: str, years: tuple[str, ...]) -> tuple[str, list]:
    return f"substr({expr}, 1, 4) IN ({', '.join('?' for _ in years)})", list(years)


def _scope(table: str) -> tuple[str, list]:
    """SQL condition and parameters limiting `table` to the audited years ("1" without a limit).
    A record belongs to an audited year when one of its own dates falls into it: an invoice by its
    date or its payment date (a receipt counts when paid), an expense by its booking date or its
    document date, a quote by its date, or as the quote an invoice in scope was created from, an
    external receipt by its date. The same rule decides the lists, detail pages and files."""
    years = audit_years()
    if not years:
        return "1", []
    if table == "invoices":
        issued, p1 = _in_years("issue_date", years)
        paid, p2 = _in_years("paid_date", years)
        return f"({issued} OR {paid})", p1 + p2
    if table == "expenses":
        booked, p1 = _in_years(expenses.booking_date_sql(), years)
        dated, p2 = _in_years("expense_date", years)
        return f"({booked} OR {dated})", p1 + p2
    if table == "quotes":
        issued, p1 = _in_years("issue_date", years)
        invoices_sql, p2 = _scope("invoices")
        return (f"({issued} OR id IN (SELECT from_quote_id FROM invoices WHERE from_quote_id IS NOT NULL"
                f" AND {invoices_sql}))", p1 + p2)
    if table == "external_receipts":
        return _in_years("received_on", years)
    raise ValueError(table)


def _number_only(table: str, row):
    """A related record for a link (a Stornorechnung, an invoice from a quote). Outside the audited
    years only its number is shown, marked, without date, amount, status or link."""
    if row is None or _visible(table, row["id"]):
        return row
    return {"id": row["id"], "number": row["number"], "outside": True}


def _cash(conn, year: str) -> dict:
    """The income and expense overview; for an auditor limited to some years the count of documents
    still to review covers only those years."""
    cash = expenses.cash_summary(conn, year)
    if audit_years():
        scope, params = _scope("expenses")
        cash["to_review"] = conn.execute(
            f"SELECT COUNT(*) FROM expenses WHERE reviewed = 0 AND status != 'void' AND {scope}", params).fetchone()[0]
    return cash


def _year_choices(found: list[str]) -> list[str]:
    years = audit_years()
    return sorted(years, reverse=True) if years else found


def _require_audit_year(endpoint: str):
    """For an auditor limited to some years, the lists show one audited year at a time, so that every
    sum on them stays within the audit: a missing or other year redirects to the newest audited
    year. None when the request may go on."""
    years = audit_years()
    if years and request.args.get("year", "") not in years:
        args = request.args.to_dict()
        args["year"] = years[-1]
        return redirect(url_for(endpoint, **args))
    return None


@bp.before_app_request
def csrf_protect():
    auth.check_csrf()


@bp.after_app_request
def security_headers(resp: Response) -> Response:
    resp.headers.setdefault(
        "Content-Security-Policy",
        "default-src 'self'; img-src 'self' data:; style-src 'self'; script-src 'self'; "
        "frame-ancestors 'none'; form-action 'self'; base-uri 'none'",
    )
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("X-Frame-Options", "DENY")
    resp.headers.setdefault("Referrer-Policy", "no-referrer")
    if current_app.config["SESSION_COOKIE_SECURE"]:
        resp.headers.setdefault("Strict-Transport-Security", "max-age=31536000")
    if session.get("user"):
        resp.headers.setdefault("Cache-Control", "no-store")
    return resp


@bp.get("/healthz")
def healthz():
    get_db().execute("SELECT 1").fetchone()
    return {"status": "ok"}


# ── Auth ──────────────────────────────────────────────────────────────────


def _safe_next(target: str | None) -> str:
    if target:
        parsed = urlparse(target)
        if (not parsed.scheme and not parsed.netloc and target.startswith("/")
                and not target.startswith("//") and "\\" not in target):
            return target
    return url_for("web.invoice_list")


@bp.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        key = auth.client_key()
        username = request.form.get("username", "")
        # Only a known account name is logged; anything else may be a mistyped password.
        role = auth.account_role(username)
        account = username if role else ""
        if auth.throttle.locked(key):
            auth.log_event("login_locked", account=account, role=role or "")
            flash("Zu viele Fehlversuche. Bitte 15 Minuten warten.", "error")
            return render_template("login.html"), 429
        password = request.form.get("password", "")
        if auth.check_credentials(username, password):
            if role == "auditor":
                # The right password of a revoked or expired account: refused and logged.
                problem = auth.auditor_problem(username)
                if problem:
                    # Counted by the throttle like a failure, so the password of an ended account
                    # cannot drive unlimited scrypt checks; no fail2ban line, since it is no guess.
                    auth.throttle.fail(key)
                    auth.log_event("login_failed", account=account, role=role, detail=problem)
                    flash(f"{problem}. Bitte an den Inhaber wenden.", "error")
                    return render_template("login.html"), 403
            auth.throttle.reset(key)
            auth.login_user(username, role)
            auth.log_event("login_ok", account=account, role=role)
            if role == "owner":
                _failure_hint()
            return redirect(_safe_next(request.args.get("next")))
        auth.throttle.fail(key)
        auth.log_failed_login(key)
        auth.log_event("login_failed", account=account, role=role or "")
        flash("Benutzername oder Passwort falsch.", "error")
        return render_template("login.html"), 401
    return render_template("login.html")


def _failure_hint() -> None:
    """After a login, point to the login log when many attempts failed since the previous one."""
    try:
        failures = loginlog.failures_since_previous_login(get_db())
    except Exception as e:  # noqa: BLE001 - never break a login over the hint
        print(f"login log read failed: {type(e).__name__}: {e}", file=sys.stderr, flush=True)
        return
    if failures >= loginlog.FAILURE_HINT_THRESHOLD:
        flash(Markup('{} fehlgeschlagene Anmeldeversuche seit der vorherigen Anmeldung. '
                     '<a href="{}">Anmeldeprotokoll ansehen</a>.').format(failures, url_for("web.login_log")),
              "warn")


@bp.post("/logout")
def logout():
    user = session.get("user")
    if user:
        auth.log_event("logout", account=user, role=session.get("role") or auth.account_role(user) or "")
    session.clear()
    return redirect(url_for("web.login"))


# ── Invoices ──────────────────────────────────────────────────────────────


@bp.get("/")
@auth.login_required
def index():
    return redirect(url_for("web.invoice_list"))


@bp.get("/invoices")
@auth.login_required
def invoice_list():
    if (forced := _require_audit_year("web.invoice_list")) is not None:
        return forced
    conn = get_db()
    years = _year_choices([r[0] for r in conn.execute(
        "SELECT DISTINCT substr(issue_date, 1, 4) FROM invoices ORDER BY 1 DESC")])
    year = request.args.get("year", "")
    status = request.args.get("status", "")
    q = request.args.get("q", "").strip()

    scope, params = _scope("invoices")
    where = [scope]
    if year:
        where.append("substr(issue_date, 1, 4) = ?")
        params.append(year)
    if status == "storno":
        where.append("kind = ?")
        params.append(archive.CANCELLATION)
    elif status in STATUS_LABELS:
        where.append("kind = '' AND status = ?")
        params.append(status)
    if q:
        where.append("(number LIKE ? OR customer_name LIKE ? OR title LIKE ?)")
        params += [f"%{q}%"] * 3
    sql = "SELECT * FROM invoices"
    if where:
        sql += " WHERE " + " AND ".join(where)
    rows = conn.execute(sql + " ORDER BY issue_date DESC, number DESC", params).fetchall()

    today = date.today().isoformat()
    invoices = [r for r in rows if r["kind"] == ""]
    cancellations = [r for r in rows if r["kind"] == archive.CANCELLATION]
    totals = {
        "count": len(invoices),
        "billed": sum(r["amount_cents"] for r in invoices if r["status"] != "cancelled"),
        "paid": sum(r["amount_cents"] for r in invoices if r["status"] == "paid"),
        "open": sum(r["amount_cents"] for r in invoices if r["status"] == "open"),
        "overdue": sum(1 for r in invoices if r["status"] == "open" and r["due_date"] and r["due_date"] < today),
        "cancellations": len(cancellations),
        "refunds_open": -sum(r["amount_cents"] for r in cancellations if r["status"] == "open"),
    }
    limited = bool(audit_years())
    return render_template("list.html", turnover=None if limited else _turnover(conn), rows=rows, years=years,
                           year=year, status=status, q=q, totals=totals, today=today,
                           cash=_cash(conn, year),
                           year_lock=_year_lock(conn, year),
                           number_findings=archive.number_findings(conn, audit_years()),
                           # Messages naming invoices of any year: not for an auditor limited to some.
                           receipt_findings=[] if limited else archive.lost_receipt_findings(conn))


def _year_lock(conn, year: str):
    """The last lock of a year that is locked now, for the overviews; None otherwise."""
    return yearlock.last_lock(conn, year) if year in yearlock.locked(conn) else None


def _turnover(conn) -> turnover.Status:
    return turnover.status(conn, settings().founding_year)


def _customers(conn):
    """Most recent address per customer, for autofill."""
    return conn.execute(
        """SELECT customer_name, customer_street, customer_city FROM invoices
           WHERE id IN (SELECT MAX(id) FROM invoices WHERE kind = '' GROUP BY customer_name)
           ORDER BY customer_name"""
    ).fetchall()


def _new_form_defaults(conn) -> tuple[dict, list[dict]]:
    """Prefilled form and its position rows; `?from=` copies customer and positions of an invoice,
    `?quote=` takes customer, positions with their amounts and service period of an accepted quote."""
    today = date.today()
    form = {
        "number": archive.next_number(conn, today.year),
        "issue_date": today.isoformat(),
        "service_from": today.isoformat(),
        "service_to": "",
        "payment_days": "14",
    }
    items = [{"title": "", "description": "", "amount": ""}]
    copy_id = request.args.get("from", type=int)
    if copy_id:
        src = conn.execute("SELECT * FROM invoices WHERE id = ? AND kind = ''", (copy_id,)).fetchone()
        if src:
            for key in ("customer_name", "customer_street", "customer_city"):
                form[key] = src[key]
            # Amounts are not copied: they are entered again on purpose.
            copied = archive.payload_items(src) or [{"title": src["title"], "description": src["description"]}]
            items = [{"title": i.get("title", ""), "description": i.get("description", ""), "amount": ""}
                     for i in copied]
            # An e-invoice customer gets one again, with the same buyer data.
            copied_einvoice = archive.payload_einvoice(src)
            if src["einvoice"] and copied_einvoice and einvoice_out.ISSUING_ENABLED:
                form["einvoice"] = "1"
                for key in ("buyer_country", "leitweg_id", "buyer_email"):
                    form[key] = copied_einvoice.get(key, "")
    quote_id = request.args.get("quote", type=int)
    if quote_id:
        src = conn.execute("SELECT * FROM quotes WHERE id = ?", (quote_id,)).fetchone()
        if src:
            form["from_quote"] = str(src["id"])
            for key in ("customer_name", "customer_street", "customer_city"):
                form[key] = src[key]
            start, end = quotes.service_period(src["service_date"])
            if start:
                form["service_from"] = start.isoformat()
                form["service_to"] = end.isoformat() if end else ""
            # The accepted price is taken over; any change is the user's, on the form.
            items = [{"title": i.get("title", ""), "description": i.get("description", ""),
                      "amount": format_amount(Decimal(i["amount_cents"]) / 100).removesuffix(" €")}
                     for i in quotes.items(src)] or items
    return form, items


def _source_quote(conn, form):
    """The quote a new invoice is created from (hidden field `from_quote`), for the form's notice."""
    raw = str(form.get("from_quote") or "").strip()
    if not raw.isdigit():
        return None
    return conn.execute("SELECT id, number, issue_date, amount_cents FROM quotes WHERE id = ?",
                        (int(raw),)).fetchone()


def _form_items(form) -> list[dict]:
    """The position rows as entered, so a rejected form comes back filled in."""
    keys = ("title", "description", "amount")
    entered = {key: archive.form_list(form, f"item_{key}") for key in keys}
    rows = max(max(len(v) for v in entered.values()), 1)
    return [{key: entered[key][i] if i < len(entered[key]) else "" for key in keys}
            for i in range(rows)]


def _load_sender():
    try:
        return load_sender(settings().sender_file)
    except ConfigError as e:
        abort(500, str(e))


@bp.get("/invoices/new")
@auth.login_required
def invoice_new():
    conn = get_db()
    _load_sender()  # fail early if the sender config is missing
    quote_id = request.args.get("quote", type=int)
    if quote_id:
        problem = quotes.invoice_problem(conn, quote_id)
        if problem:
            flash(problem, "error")
            return redirect(url_for("web.quote_detail", quote_id=quote_id) if _source_quote(
                conn, {"from_quote": quote_id}) else url_for("web.quote_list"))
    form, items = _new_form_defaults(conn)
    return render_template("new.html", turnover=_turnover(conn), form=form, items=items,
                           customers=_customers(conn), source_quote=_source_quote(conn, form))


@bp.post("/invoices/preview")
@auth.login_required
def invoice_preview():
    from .pdf import render_invoice

    try:
        inp = archive.parse_invoice_form(request.form)
        references = archive.printed_references(inp.einvoice.to_payload()) if inp.einvoice else ()
        pdf = render_invoice(inp.to_invoice_data(), _load_sender(), references=references)
    except (archive.ArchiveError, LayoutOverflowError) as e:
        return Response(f"Vorschau nicht möglich: {e}", status=400, mimetype="text/plain")
    return Response(pdf, mimetype="application/pdf",
                    headers={"Content-Disposition": 'inline; filename="Vorschau.pdf"'})


@bp.post("/invoices")
@auth.login_required
def invoice_create():
    conn = get_db()
    s = settings()
    try:
        inp = archive.parse_invoice_form(request.form)
        # sender.toml can change without a restart: log it before it shapes a new invoice.
        system.record_config(conn, s)
        invoice_id = archive.issue_invoice(conn, s.archive_dir, inp, _load_sender(), s.retention_years,
                                           founding_year=s.founding_year)
    except (archive.ArchiveError, LayoutOverflowError) as e:
        flash(str(e), "error")
        return render_template("new.html", turnover=_turnover(conn), form=request.form,
                               items=_form_items(request.form), customers=_customers(conn),
                               source_quote=_source_quote(conn, request.form)), 400
    flash("Rechnung erstellt und archiviert.", "ok")
    if inp.from_quote_id is not None:
        amounts = conn.execute(
            "SELECT i.amount_cents AS invoiced, q.amount_cents AS quoted FROM invoices i "
            "JOIN quotes q ON q.id = i.from_quote_id WHERE i.id = ?", (invoice_id,)).fetchone()
        if amounts["invoiced"] != amounts["quoted"]:
            flash("Hinweis: Der Rechnungsbetrag weicht vom Angebot ab. Beide Beträge stehen im Verlauf; "
                  "den Grund bei Bedarf als Notiz festhalten.", "warn")
    return redirect(url_for("web.invoice_detail", invoice_id=invoice_id))


def _get_invoice(invoice_id: int):
    # Outside the audited years a record does not exist for the auditor: 404, as for a wrong id.
    scope, params = _scope("invoices")
    row = get_db().execute(f"SELECT * FROM invoices WHERE id = ? AND {scope}", (invoice_id, *params)).fetchone()
    if row is None:
        abort(404)
    return row


@bp.get("/invoices/<int:invoice_id>")
@auth.login_required
def invoice_detail(invoice_id: int):
    row = _get_invoice(invoice_id)
    events = get_db().execute(
        "SELECT * FROM events WHERE invoice_id = ? ORDER BY id DESC", (invoice_id,)).fetchall()
    problem = archive.verify_invoice(settings().archive_dir, row)
    return render_template("detail.html", inv=row, events=events, problem=problem,
                           items=archive.payload_items(row), einvoice=archive.payload_einvoice(row),
                           links={k: _number_only("invoices", v)
                                  for k, v in archive.cancellation_links(get_db(), invoice_id).items()},
                           source_quote=_source_quote(get_db(), {"from_quote": row["from_quote_id"]}),
                           today=date.today().isoformat())


@bp.post("/invoices/<int:invoice_id>/cancel")
@auth.login_required
def invoice_cancel(invoice_id: int):
    _get_invoice(invoice_id)
    conn = get_db()
    s = settings()
    reason = request.form.get("reason", "")
    try:
        if request.form.get("mode") == "unsent":
            archive.cancel_unsent(conn, invoice_id, reason)
            flash("Rechnung storniert (nicht versandt).", "ok")
            return redirect(url_for("web.invoice_detail", invoice_id=invoice_id))
        doc_id = archive.cancel_invoice(conn, s.archive_dir, invoice_id, reason, _load_sender(), s.retention_years)
    except (archive.ArchiveError, LayoutOverflowError) as e:
        flash(str(e), "error")
        return redirect(url_for("web.invoice_detail", invoice_id=invoice_id))
    flash("Stornorechnung erstellt und archiviert.", "ok")
    return redirect(url_for("web.invoice_detail", invoice_id=doc_id))


@bp.get("/invoices/<int:invoice_id>/pdf")
@auth.login_required
def invoice_pdf(invoice_id: int):
    row = _get_invoice(invoice_id)
    path = settings().archive_dir / row["pdf_path"]
    if not path.is_file():
        abort(404, "PDF fehlt im Archiv.")
    return send_file(path, mimetype="application/pdf", as_attachment=not request.args.get("inline"),
                     download_name=Path(row["pdf_path"]).name)


@bp.get("/invoices/<int:invoice_id>/xml")
@auth.login_required
def invoice_xml(invoice_id: int):
    """The archived XML of an e-invoice, the bytes as written when it was issued (never rebuilt).
    For an XRechnung this file is the invoice the public buyer receives."""
    row = _get_invoice(invoice_id)
    if not row["xml_path"]:
        abort(404, "Diese Rechnung ist keine E-Rechnung.")
    path = settings().archive_dir / row["xml_path"]
    if not path.is_file():
        abort(404, "XML fehlt im Archiv.")
    return send_file(path, mimetype="application/xml", as_attachment=True,
                     download_name=Path(row["xml_path"]).name)


@bp.post("/invoices/<int:invoice_id>/status")
@auth.login_required
def invoice_status(invoice_id: int):
    _get_invoice(invoice_id)
    status = request.form.get("status", "")
    try:
        paid = None
        if status == "paid":
            paid = archive.parse_date(request.form.get("paid_date"), "Zahlungsdatum")
        archive.set_status(get_db(), invoice_id, status, paid, request.form.get("note", ""),
                           request.form.get("payment_method", ""))
        flash(f"Status: {archive.status_label(_get_invoice(invoice_id)['kind'], status)}.", "ok")
    except archive.ArchiveError as e:
        flash(str(e), "error")
    return redirect(url_for("web.invoice_detail", invoice_id=invoice_id))


@bp.post("/invoices/<int:invoice_id>/notes")
@auth.login_required
def invoice_notes(invoice_id: int):
    _get_invoice(invoice_id)
    try:
        archive.set_notes(get_db(), invoice_id, request.form.get("notes", ""))
        flash("Notiz gespeichert.", "ok")
    except archive.ArchiveError as e:
        flash(str(e), "error")
    return redirect(url_for("web.invoice_detail", invoice_id=invoice_id))


# ── Quotes (Angebote) ─────────────────────────────────────────────────────
# Own table and own pages: nothing here reads or changes `invoices` beyond customer autofill.


@bp.get("/quotes")
@auth.login_required
def quote_list():
    if (forced := _require_audit_year("web.quote_list")) is not None:
        return forced
    conn = get_db()
    years = _year_choices(
        [r[0] for r in conn.execute("SELECT DISTINCT substr(issue_date, 1, 4) FROM quotes ORDER BY 1 DESC")])
    year = request.args.get("year", "")
    status = request.args.get("status", "")
    q = request.args.get("q", "").strip()
    today = date.today().isoformat()

    scope, params = _scope("quotes")
    where = [scope]
    if year:
        where.append("substr(issue_date, 1, 4) = ?")
        params.append(year)
    if status == "overdue":
        # Shown as expired, still open: nothing changes the status by itself.
        where.append("status = 'open' AND valid_until < ?")
        params.append(today)
    elif status in quotes.STATUS_NAMES:
        where.append("status = ?")
        params.append(status)
    if q:
        where.append("(number LIKE ? OR customer_name LIKE ? OR title LIKE ?)")
        params += [f"%{q}%"] * 3
    sql = "SELECT * FROM quotes"
    if where:
        sql += " WHERE " + " AND ".join(where)
    rows = conn.execute(sql + " ORDER BY issue_date DESC, number DESC", params).fetchall()
    totals = {
        "count": len(rows),
        "open": sum(r["amount_cents"] for r in rows if r["status"] == "open" and r["valid_until"] >= today),
        "accepted": sum(r["amount_cents"] for r in rows if r["status"] == "accepted"),
        "overdue": sum(1 for r in rows if quotes.is_expired(r)),
    }
    return render_template("quotes.html", rows=rows, years=years, year=year, status=status, q=q,
                           totals=totals, today=today, number_findings=quotes.number_findings(conn, audit_years()))


def _quote_form_defaults(conn) -> tuple[dict, list[dict]]:
    """Prefilled form; `?from=` copies customer and positions of an earlier quote."""
    today = date.today()
    form = {
        "number": quotes.next_number(conn, today.year),
        "issue_date": today.isoformat(),
        "service_from": today.isoformat(),
        "service_to": "",
        "valid_until": (today + timedelta(days=quotes.DEFAULT_VALID_DAYS)).isoformat(),
    }
    items = [{"title": "", "description": "", "amount": ""}]
    copy_id = request.args.get("from", type=int)
    if copy_id:
        src = conn.execute("SELECT * FROM quotes WHERE id = ?", (copy_id,)).fetchone()
        if src:
            for key in ("customer_name", "customer_street", "customer_city"):
                form[key] = src[key]
            # Amounts are not copied: they are entered again on purpose, as for invoices.
            items = [{"title": i.get("title", ""), "description": i.get("description", ""), "amount": ""}
                     for i in quotes.items(src)] or items
    return form, items


@bp.get("/quotes/new")
@auth.login_required
def quote_new():
    conn = get_db()
    _load_sender()
    form, items = _quote_form_defaults(conn)
    return render_template("quote_new.html", form=form, items=items, customers=quotes.customers(conn))


@bp.post("/quotes/preview")
@auth.login_required
def quote_preview():
    try:
        pdf = quotes.render(quotes.parse_quote_form(request.form), _load_sender())
    except (archive.ArchiveError, LayoutOverflowError) as e:
        return Response(f"Vorschau nicht möglich: {e}", status=400, mimetype="text/plain")
    return Response(pdf, mimetype="application/pdf",
                    headers={"Content-Disposition": 'inline; filename="Vorschau.pdf"'})


@bp.post("/quotes")
@auth.login_required
def quote_create():
    conn = get_db()
    s = settings()
    try:
        inp = quotes.parse_quote_form(request.form)
        system.record_config(conn, s)
        quote_id = quotes.issue_quote(conn, s.archive_dir, inp, _load_sender(), s.retention_years)
    except (archive.ArchiveError, LayoutOverflowError) as e:
        flash(str(e), "error")
        return render_template("quote_new.html", form=request.form, items=_form_items(request.form),
                               customers=quotes.customers(conn)), 400
    flash("Angebot erstellt und archiviert.", "ok")
    return redirect(url_for("web.quote_detail", quote_id=quote_id))


def _get_quote(quote_id: int):
    # Outside the audited years a record does not exist for the auditor: 404, as for a wrong id.
    scope, params = _scope("quotes")
    row = get_db().execute(f"SELECT * FROM quotes WHERE id = ? AND {scope}", (quote_id, *params)).fetchone()
    if row is None:
        abort(404)
    return row


@bp.get("/quotes/<int:quote_id>")
@auth.login_required
def quote_detail(quote_id: int):
    row = _get_quote(quote_id)
    events = get_db().execute(
        "SELECT * FROM quote_events WHERE quote_id = ? ORDER BY id DESC", (quote_id,)).fetchall()
    return render_template("quote.html", quote=row, events=events,
                           problem=quotes.verify_quote(settings().archive_dir, row),
                           items=quotes.items(row), expired=quotes.is_expired(row),
                           invoices=[_number_only("invoices", r) for r in quotes.invoices_of(get_db(), quote_id)],
                           invoice_problem=quotes.invoice_problem(get_db(), quote_id))


@bp.get("/quotes/<int:quote_id>/pdf")
@auth.login_required
def quote_pdf(quote_id: int):
    row = _get_quote(quote_id)
    path = settings().archive_dir / row["pdf_path"]
    if not path.is_file():
        abort(404, "PDF fehlt im Archiv.")
    return send_file(path, mimetype="application/pdf", as_attachment=not request.args.get("inline"),
                     download_name=Path(row["pdf_path"]).name)


@bp.post("/quotes/<int:quote_id>/status")
@auth.login_required
def quote_status(quote_id: int):
    _get_quote(quote_id)
    status = request.form.get("status", "")
    try:
        quotes.set_status(get_db(), quote_id, status, request.form.get("note", ""))
        flash(f"Status: {quotes.STATUS_NAMES[status]}.", "ok")
    except archive.ArchiveError as e:
        flash(str(e), "error")
    return redirect(url_for("web.quote_detail", quote_id=quote_id))


@bp.post("/quotes/<int:quote_id>/notes")
@auth.login_required
def quote_notes(quote_id: int):
    _get_quote(quote_id)
    try:
        quotes.set_notes(get_db(), quote_id, request.form.get("notes", ""))
        flash("Notiz gespeichert.", "ok")
    except archive.ArchiveError as e:
        flash(str(e), "error")
    return redirect(url_for("web.quote_detail", quote_id=quote_id))


# ── Expenses ──────────────────────────────────────────────────────────────


@bp.get("/umsaetze-extern")
@auth.login_required
def external_receipts():
    conn = get_db()
    scope, params = _scope("external_receipts")
    rows = conn.execute(f"SELECT * FROM external_receipts WHERE {scope} ORDER BY received_on DESC, id DESC",
                        params).fetchall()
    years: dict[str, dict] = {}
    for row in rows:
        year = years.setdefault(row["received_on"][:4], {"total": 0, "sources": {}})
        year["total"] += row["amount_cents"]
        year["sources"][row["source"]] = year["sources"].get(row["source"], 0) + row["amount_cents"]
    return render_template("external.html", rows=rows, years=sorted(years.items(), reverse=True),
                           today=date.today().isoformat())


@bp.post("/umsaetze-extern")
@auth.login_required
def external_receipt_add():
    conn = get_db()
    try:
        received_on = archive.parse_date(request.form.get("received_on"), "Datum des Zahlungseingangs")
        amount = archive.parse_amount(request.form.get("amount") or "")
        cents = int(amount * 100) * (-1 if request.form.get("direction") == "correction" else 1)
        source = archive._clean(request.form.get("source"), "Herkunft", 120)
        note = archive._clean(request.form.get("note"), "Notiz", 500, required=cents < 0)
        if received_on > date.today():
            raise archive.ArchiveError("Das Datum liegt in der Zukunft.")
        db.add_external_receipt(conn, received_on.isoformat(), cents, source, note)
    except archive.ArchiveError as e:
        flash(str(e), "error")
        return redirect(url_for("web.external_receipts"))
    flash("Umsatz erfasst.", "ok")
    return redirect(url_for("web.external_receipts"))


@bp.get("/expenses")
@auth.login_required
def expense_list():
    if (forced := _require_audit_year("web.expense_list")) is not None:
        return forced
    conn = get_db()
    booked = expenses.booking_date_sql()
    years = _year_choices([r[0] for r in conn.execute(
        f"SELECT DISTINCT substr({booked}, 1, 4) FROM expenses ORDER BY 1 DESC")])
    year = request.args.get("year", "")
    status = request.args.get("status", "")
    category = request.args.get("category", "")
    review = request.args.get("review", "")
    dup = request.args.get("dup", "")
    rc = request.args.get("rc", "")
    asset = request.args.get("asset", "")
    q = request.args.get("q", "").strip()

    scope, params = _scope("expenses")
    where = [scope]
    if asset:
        where.append("treatment = ?")
        params.append(expenses.ASSET)
    if rc:
        where.append("reverse_charge = ?")
        params.append(expenses.REVERSE_CHARGE)
    if year:
        where.append(f"substr({booked}, 1, 4) = ?")
        params.append(year)
    if status in EXPENSE_STATUS_LABELS:
        where.append("status = ?")
        params.append(status)
    if category:
        where.append("category = ?")
        params.append(category)
    if review:
        where.append("reviewed = 0 AND status != 'void'")
    if dup:
        where.append(expenses.near_duplicate_sql())
    if q:
        where.append("(vendor LIKE ? OR invoice_number LIKE ? OR category LIKE ? OR notes LIKE ?"
                     " OR original_filename LIKE ? OR doc_text LIKE ?)")
        params += [f"%{q}%"] * 6
    sql = f"SELECT *, {booked} AS booked_on FROM expenses"
    if where:
        sql += " WHERE " + " AND ".join(where)
    rows = conn.execute(sql + " ORDER BY booked_on DESC, id DESC", params).fetchall()

    totals = {
        "count": len(rows),
        "paid": sum(r["amount_cents"] or 0 for r in rows if r["status"] == "paid"),
        "open": sum(r["amount_cents"] or 0 for r in rows if r["status"] == "open"),
        "to_review": sum(1 for r in rows if not r["reviewed"] and r["status"] != "void"),
        # Only the year filter applies: the count says how many voided documents exist, even
        # while another status or a search is selected.
        "void": conn.execute(
            "SELECT COUNT(*) FROM expenses WHERE status = 'void'"
            + (f" AND substr({booked}, 1, 4) = ?" if year else ""), (year,) if year else ()).fetchone()[0],
    }
    late = {r["id"] for r in rows if expenses.review_overdue(r)}
    return render_template("expenses.html", rows=rows, years=years, year=year, status=status,
                           category=category, categories=_categories(conn), review=review,
                           q=q, totals=totals, late=late, review_days=expenses.REVIEW_DAYS, rc=rc, asset=asset,
                           dup=dup, own_invoices=[] if audit_years() else expenses.own_invoice_findings(conn),
                           year_lock=_year_lock(conn, year),
                           rc_summary=expenses.reverse_charge_summary(
                               conn, int(year) if re.fullmatch(r"[0-9]{4}", year) else date.today().year))


def _visible(table: str, record_id: int) -> bool:
    scope, params = _scope(table)
    return get_db().execute(f"SELECT 1 FROM {table} WHERE id = ? AND {scope}", (record_id, *params)).fetchone() \
        is not None


def _categories(conn) -> list[str]:
    scope, params = _scope("expenses")
    return [r[0] for r in conn.execute(
        f"SELECT DISTINCT category FROM expenses WHERE category != '' AND {scope} ORDER BY category", params)]


@bp.post("/expenses/upload")
@auth.login_required
def expense_upload():
    conn = get_db()
    s = settings()
    files = [f for f in request.files.getlist("files") if f and f.filename]
    if not files:
        flash("Keine Datei ausgewählt.", "error")
        return redirect(url_for("web.expense_list"))
    created, errors = [], []
    for f in files:
        try:
            # Read one byte past the limit so oversized files are rejected without loading them whole.
            data = f.read(expenses.MAX_FILE_SIZE + 1)
            created.append(expenses.store_upload(conn, s.expenses_dir, data, f.filename,
                                                 s.retention_years))
        except expenses.OwnInvoiceError as e:
            errors.append(Markup('{}: {} <a href="{}">Rechnung {} öffnen</a>').format(
                f.filename, str(e), url_for("web.invoice_detail", invoice_id=e.invoice_id), e.number))
        except archive.ArchiveError as e:
            errors.append(f"{f.filename}: {e}")
    for message in errors:
        flash(message, "error")
    if len(files) == 1 and created:
        flash("Beleg hochgeladen. Erkannte Werte prüfen und speichern.", "ok")
        return redirect(url_for("web.expense_detail", expense_id=created[0]))
    if created:
        flash(f"{len(created)} Belege hochgeladen. Bitte die erkannten Werte prüfen.", "ok")
        for exp_id in created:
            row = _get_expense(exp_id)
            if expenses.near_duplicates(conn, row):
                flash(Markup('<a href="{}">{}</a>: möglicherweise schon erfasst, bitte prüfen.').format(
                    url_for("web.expense_detail", expense_id=exp_id),
                    row["vendor"] or row["original_filename"]), "warn")
    return redirect(url_for("web.expense_list", review=1 if created else None))


def _hint_values(form) -> dict:
    """Stored row or a re-shown form after a failed save: both need amount_cents for the hints."""
    values = dict(form)
    if "amount_cents" not in values:
        try:
            values["amount_cents"] = int(archive.parse_amount(form.get("amount") or "") * 100)
        except archive.ArchiveError:
            values["amount_cents"] = None
    return values


def _get_expense(expense_id: int):
    # Outside the audited years a record does not exist for the auditor: 404, as for a wrong id.
    scope, params = _scope("expenses")
    row = get_db().execute(f"SELECT * FROM expenses WHERE id = ? AND {scope}", (expense_id, *params)).fetchone()
    if row is None:
        abort(404)
    return row


@bp.get("/expenses/<int:expense_id>")
@auth.login_required
def expense_detail(expense_id: int, form=None):
    conn = get_db()
    row = _get_expense(expense_id)
    events = conn.execute(
        "SELECT * FROM expense_events WHERE expense_id = ? ORDER BY id DESC", (expense_id,)).fetchall()
    if form is None:
        form = dict(row)
        form["amount"] = format_amount(Decimal(row["amount_cents"]) / 100)[:-2] if row["amount_cents"] else ""
    problem = expenses.verify_expense(settings().expenses_dir, row)
    next_review = conn.execute(
        "SELECT id FROM expenses WHERE reviewed = 0 AND status != 'void' AND id != ? ORDER BY id LIMIT 1",
        (expense_id,)).fetchone()
    suggestion = json.loads(row["suggestion_json"])
    suggestion["amount_cents"] = int(Decimal(suggestion["amount"]) * 100) if suggestion["amount"] else None
    # Uploads before e-invoice support recorded no source.
    suggestion.setdefault("source", "text" if suggestion.get("text_layer") else "none")
    invoice, invoice_error = None, None
    if row["doc_type"] == "xml":
        # Readable view (GoBD Rz. 156): rendered from the archived XML itself, not from stored copies.
        try:
            invoice = einvoice.parse((settings().expenses_dir / row["doc_path"]).read_bytes())
        except (OSError, einvoice.EInvoiceError) as e:
            invoice_error = str(e) if isinstance(e, einvoice.EInvoiceError) else "Datei fehlt im Archiv."
    return render_template("expense.html", exp=row, form=form, events=events, problem=problem,
                           asset_hint=expenses.asset_hint(_hint_values(form)),
                           gwg_limit=expenses.GWG_LIMIT_NET_CENTS,
                           deductible=expenses.deductible_cents(row["amount_cents"], row["business_percent"]),
                           suggestion=suggestion, suggestion_sources=SUGGESTION_SOURCES,
                           invoice=invoice, invoice_error=invoice_error,
                           review_late=expenses.review_overdue(row), review_days=expenses.REVIEW_DAYS,
                           categories=_categories(conn), next_review=next_review,
                           duplicates=[d for d in expenses.near_duplicates(conn, row) if _visible("expenses", d["id"])],
                           void_event=conn.execute(
                               "SELECT * FROM expense_events WHERE expense_id = ? AND action = 'voided'"
                               " ORDER BY id DESC LIMIT 1", (expense_id,)).fetchone()
                           if row["status"] == "void" else None,
                           today=date.today().isoformat())


@bp.post("/expenses/<int:expense_id>")
@auth.login_required
def expense_update(expense_id: int):
    _get_expense(expense_id)
    try:
        values = expenses.parse_expense_form(request.form)
        expenses.update_expense(get_db(), expense_id, values)
    except archive.ArchiveError as e:
        flash(str(e), "error")
        return expense_detail(expense_id, form=request.form), 400
    flash("Beleg gespeichert.", "ok")
    if request.form.get("next") == "review":
        nxt = get_db().execute(
            "SELECT id FROM expenses WHERE reviewed = 0 AND status != 'void' ORDER BY id LIMIT 1").fetchone()
        if nxt:
            return redirect(url_for("web.expense_detail", expense_id=nxt["id"]))
    return redirect(url_for("web.expense_detail", expense_id=expense_id))


@bp.post("/expenses/<int:expense_id>/void")
@auth.login_required
def expense_void(expense_id: int):
    _get_expense(expense_id)
    try:
        expenses.void_expense(get_db(), expense_id, request.form.get("reason", ""))
    except archive.ArchiveError as e:
        flash(str(e), "error")
    else:
        flash("Beleg verworfen. Er bleibt archiviert, zählt aber nicht mehr mit.", "ok")
    return redirect(url_for("web.expense_detail", expense_id=expense_id))


@bp.post("/expenses/<int:expense_id>/unvoid")
@auth.login_required
def expense_unvoid(expense_id: int):
    _get_expense(expense_id)
    try:
        status = expenses.unvoid_expense(get_db(), expense_id, request.form.get("reason", ""))
    except archive.ArchiveError as e:
        flash(str(e), "error")
    else:
        flash(f"Verwerfen aufgehoben, Status jetzt „{EXPENSE_STATUS_LABELS[status]}“. Buchungsdaten prüfen.", "ok")
    return redirect(url_for("web.expense_detail", expense_id=expense_id))


@bp.get("/expenses/<int:expense_id>/file")
@auth.login_required
def expense_file(expense_id: int):
    row = _get_expense(expense_id)
    path = settings().expenses_dir / row["doc_path"]
    if not path.is_file():
        abort(404, "Datei fehlt im Archiv.")
    inline = bool(request.args.get("inline"))
    if inline and row["doc_type"] == "xml":
        # Shown as source text: a browser must never render uploaded XML (XSLT, XHTML scripts).
        resp = send_file(path, mimetype="text/plain", as_attachment=False,  # werkzeug adds charset=utf-8
                         download_name=Path(row["doc_path"]).name)
        resp.headers["Content-Security-Policy"] = "sandbox; default-src 'none'"
        return resp
    return send_file(path, mimetype=expenses.mimetype(row["doc_type"]),
                     as_attachment=not inline, download_name=Path(row["doc_path"]).name)


# ── Years ─────────────────────────────────────────────────────────────────


@bp.get("/jahre")
@auth.login_required
def year_list():
    conn = get_db()
    booked = expenses.booking_date_sql()
    found = {r[0] for r in conn.execute(
        "SELECT substr(issue_date, 1, 4) FROM invoices UNION SELECT substr(paid_date, 1, 4) FROM invoices"
        f" UNION SELECT substr({booked}, 1, 4) FROM expenses UNION SELECT substr(received_on, 1, 4)"
        " FROM external_receipts") if r[0]}
    states = yearlock.latest(conn)
    this_year = date.today().year
    years = sorted(found | set(states) | {str(this_year - 1)}, reverse=True)
    if audit_years():
        years = sorted(audit_years(), reverse=True)
    rows = [{"year": y, "state": states.get(y), "last_lock": yearlock.last_lock(conn, y),
             "past": int(y) < this_year,
             "cash": _cash(conn, y)} for y in years]
    history = [r for r in yearlock.history(conn) if not audit_years() or r["year"] in audit_years()]
    return render_template("years.html", rows=rows, history=history, today=date.today().isoformat())


def _euer_year(year: str) -> str:
    if not re.fullmatch(r"[0-9]{4}", year) or (audit_years() and year not in audit_years()):
        abort(404)
    return year


@bp.get("/jahre/<year>/euer")
@auth.login_required
def year_euer(year: str):
    """The year's figures by the lines of the Anlage EÜR (docs/GOBD.md item 13)."""
    conn = get_db()
    result = euer.year_lines(conn, _euer_year(year), settings().founding_year)
    return render_template("euer.html", r=result, state=yearlock.latest(conn).get(result.year),
                           fallback=euer.form_line(euer.load()["rules"]["fallback"], result.form),
                           income=euer.INCOME, expense=euer.EXPENSE)


@bp.get("/jahre/<year>/euer/<key>")
@auth.login_required
def year_euer_line(year: str, key: str):
    """The documents behind one line, with the amount each contributes."""
    if key not in euer.load()["keys"]:
        abort(404)
    result = euer.year_lines(get_db(), _euer_year(year), settings().founding_year)
    found = result.line(key)
    line = found.line if found else euer.form_line(key, result.form)
    docs = found.documents if found else []
    return render_template("euer_line.html", year=result.year, line=line, docs=docs,
                           total=sum(d.cents for d in docs), mapping_version=result.mapping_version)


@bp.post("/jahre/abschliessen")
@auth.login_required
def year_lock():
    try:
        filed_on = archive.parse_date(request.form.get("filed_on"), "Abgabedatum", required=False)
        year = request.form.get("year", "")
        yearlock.lock_year(get_db(), year, request.form.get("reason", ""), filed_on)
    except yearlock.UnreviewedError as e:
        flash(Markup('{} <a href="{}">Ungeprüfte Belege {} anzeigen</a>').format(
            str(e), url_for("web.expense_list", year=e.year, review=1), e.year), "error")
    except archive.ArchiveError as e:
        flash(str(e), "error")
    else:
        flash(f"Jahr {year} abgeschlossen. Buchungen dieses Jahres sind jetzt gegen Änderungen gesperrt.", "ok")
    return redirect(url_for("web.year_list"))


@bp.post("/jahre/oeffnen")
@auth.login_required
def year_unlock():
    year = request.form.get("year", "")
    try:
        yearlock.unlock_year(get_db(), year, request.form.get("reason", ""))
    except archive.ArchiveError as e:
        flash(str(e), "error")
    else:
        flash(f"Jahr {year} wieder geöffnet. Nach der Korrektur wieder abschließen.", "warn")
    return redirect(url_for("web.year_list"))


# ── Backups ───────────────────────────────────────────────────────────────


@bp.get("/backups")
@auth.login_required
def backup_list():
    conn = get_db()
    problems = archive.verify_all(conn, settings().archive_dir) + quotes.verify_all(conn, settings().archive_dir) \
        + expenses.verify_all(conn, settings().expenses_dir) + chain.verify_chains(conn)
    count = conn.execute("SELECT COUNT(*) FROM invoices").fetchone()[0]
    expense_count = conn.execute("SELECT COUNT(*) FROM expenses").fetchone()[0]
    runs = conn.execute("SELECT * FROM control_runs ORDER BY id DESC LIMIT 20").fetchall()
    return render_template("backups.html", backups=backup.list_backups(settings()),
                           problems=problems, count=count, expense_count=expense_count, runs=runs,
                           quote_count=quotes.count(conn),
                           control_labels=CONTROL_LABELS, exports=export.list_exports(settings()),
                           export_years=export.export_years(conn))


@bp.get("/anmeldungen")
@auth.login_required
def login_log():
    current_app.extensions["login_log"].flush()
    conn = get_db()
    event = request.args.get("event", "")
    event = event if event in loginlog.EVENT_LABELS else ""
    date_from = _iso_date_arg("von")
    date_to = _iso_date_arg("bis")
    rows = loginlog.recent(conn, event, date_from, date_to, limit=LOGIN_LOG_LIMIT)
    return render_template("login_log.html", rows=rows, event=event, date_from=date_from, date_to=date_to,
                           event_labels=loginlog.EVENT_LABELS, limit=LOGIN_LOG_LIMIT,
                           failures=loginlog.failures_since_previous_login(conn),
                           threshold=loginlog.FAILURE_HINT_THRESHOLD)


LOGIN_LOG_LIMIT = 200
CONTROL_LOG_LIMIT = 200


# ── Control log and exports for the auditor (docs/GOBD.md item 11) ───────


def _audit_exports() -> list[Path]:
    """Exports the owner created, for an auditor limited to some years only those of these years.
    The auditor cannot create one: creating writes a file and a control log entry."""
    found = export.list_exports(settings())
    years = audit_years()
    return [p for p in found if export.EXPORT_RE.match(p.name).group(1) in years] if years else found


@bp.get("/kontrollprotokoll")
@auth.login_required
def control_log():
    runs = get_db().execute("SELECT * FROM control_runs ORDER BY id DESC LIMIT ?", (CONTROL_LOG_LIMIT,)).fetchall()
    return render_template("control_log.html", runs=runs, control_labels=CONTROL_LABELS, exports=_audit_exports(),
                           limit=CONTROL_LOG_LIMIT)


@bp.get("/kontrollprotokoll/exporte/<name>")
@auth.login_required
def audit_export_download(name: str):
    if not export.EXPORT_RE.match(name):
        abort(404)
    path = next((p for p in _audit_exports() if p.name == name), None)
    if path is None or not path.is_file():
        abort(404)
    return send_file(path, mimetype="application/zip", as_attachment=True, download_name=name)


# ── Auditor accounts, owner only (docs/GOBD.md item 11) ──────────────────


def _auditor_page(password: str = "", created=None, form=None, status: int = 200):
    conn = get_db()
    auditors.expire_due(conn)
    today = date.today()
    return render_template("auditors.html", accounts=auditors.all_accounts(conn), history=auditors.history(conn),
                           state_labels=auditors.STATE_LABELS, password=password, created=created,
                           form=form or {"username": f"pruefer-{today.year}",
                                         "valid_until": (today + timedelta(days=30)).isoformat(), "years": ""},
                           max_until=(today + timedelta(days=auditors.MAX_DAYS)).isoformat(),
                           today=today.isoformat(), max_days=auditors.MAX_DAYS), status


@bp.get("/pruefer")
@auth.login_required
def auditor_list():
    return _auditor_page()


@bp.post("/pruefer")
@auth.login_required
def auditor_create():
    conn = get_db()
    try:
        until = auditors.parse_valid_until(request.form.get("valid_until", ""))
        years = auditors.parse_years(request.form.get("years", ""))
        username = request.form.get("username", "").strip()
        password = auditors.create(conn, username, until, years, current_app.config["AUTH_USERNAME"])
    except archive.ArchiveError as e:
        flash(str(e), "error")
        return _auditor_page(form=request.form, status=400)
    # Shown once on this response, never stored in clear text or put into the session cookie.
    return _auditor_page(password=password, created=auditors.find(conn, username))


@bp.post("/pruefer/<username>/widerrufen")
@auth.login_required
def auditor_revoke(username: str):
    try:
        auditors.revoke(get_db(), username, request.form.get("reason", ""))
    except archive.ArchiveError as e:
        flash(str(e), "error")
    else:
        flash(f"Prüferzugang {username} widerrufen. Laufende Sitzungen enden mit der nächsten Anfrage.", "ok")
    return redirect(url_for("web.auditor_list"))


def _iso_date_arg(name: str) -> str:
    value = request.args.get(name, "")
    try:
        return date.fromisoformat(value).isoformat() if value else ""
    except ValueError:
        return ""


@bp.post("/backups")
@auth.login_required
def backup_create():
    try:
        path = backup.create_backup(settings())
        flash(f"Backup erstellt: {path.name}", "ok")
    except backup.BackupError as e:
        flash(str(e), "error")
    return redirect(url_for("web.backup_list"))


@bp.get("/backups/<name>")
@auth.login_required
def backup_download(name: str):
    if not backup.BACKUP_RE.match(name):
        abort(404)
    path = settings().backup_dir / name
    if not path.is_file():
        abort(404)
    return send_file(path, mimetype="application/gzip", as_attachment=True, download_name=name)


@bp.post("/backups/exports")
@auth.login_required
def export_create():
    try:
        path = export.create_export(settings(), request.form.get("year") or None)
        flash(f"Datenexport erstellt: {path.name}", "ok")
    except export.ExportError as e:
        flash(str(e), "error")
    return redirect(url_for("web.backup_list"))


@bp.get("/backups/exports/<name>")
@auth.login_required
def export_download(name: str):
    if not export.EXPORT_RE.match(name):
        abort(404)
    path = settings().backup_dir / "exports" / name
    if not path.is_file():
        abort(404)
    return send_file(path, mimetype="application/zip", as_attachment=True, download_name=name)


@bp.app_errorhandler(400)
@bp.app_errorhandler(403)
@bp.app_errorhandler(404)
@bp.app_errorhandler(413)
@bp.app_errorhandler(500)
def error_page(e):
    code = getattr(e, "code", 500)
    message = getattr(e, "description", "Interner Fehler")
    if code == 413:
        message = "Upload zu groß (max. 50 MB)."
    return render_template("error.html", code=code, message=message), code

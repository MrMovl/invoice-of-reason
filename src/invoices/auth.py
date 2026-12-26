"""Login with CSRF protection and a simple login throttle. One owner account (configured in the
environment) and any number of read-only auditor accounts (auditors.py, stored in the database)."""

from __future__ import annotations

import hmac
import ipaddress
import secrets
import threading
import time
from functools import wraps

from flask import abort, current_app, redirect, request, session, url_for
from itsdangerous import BadSignature
from werkzeug.security import check_password_hash

from . import auditors

MAX_FAILURES = 5
MAX_TRACKED_CLIENTS = 10_000
LOCKOUT_SECONDS = 15 * 60

# A throwaway hash so a wrong username costs as much time as a wrong password.
_DUMMY_HASH = "scrypt:32768:8:1$invalidsaltvalue$" + "0" * 128


class LoginThrottle:
    """In-memory per-client failure counter. Gunicorn runs one worker, so this is shared."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._failures: dict[str, tuple[int, float]] = {}

    def locked(self, key: str) -> bool:
        with self._lock:
            count, since = self._failures.get(key, (0, 0.0))
            if count >= MAX_FAILURES and time.monotonic() - since < LOCKOUT_SECONDS:
                return True
            if count >= MAX_FAILURES:
                del self._failures[key]
            return False

    def fail(self, key: str) -> None:
        with self._lock:
            now = time.monotonic()
            if len(self._failures) >= MAX_TRACKED_CLIENTS:
                # Drop entries older than the lockout window so memory stays bounded.
                self._failures = {k: v for k, v in self._failures.items() if now - v[1] < LOCKOUT_SECONDS}
            count, _ = self._failures.get(key, (0, 0.0))
            self._failures[key] = (count + 1, now)

    def reset(self, key: str) -> None:
        with self._lock:
            self._failures.pop(key, None)


throttle = LoginThrottle()


def client_key() -> str:
    # The app only listens on loopback behind Caddy, which always overwrites X-Real-IP with the
    # real client IP. Anything that is not a plain IP address (missing header, a direct request on
    # loopback) falls back to the socket peer, so the value is safe to write into the log line
    # fail2ban reads.
    for candidate in (request.headers.get("X-Real-IP", ""), request.remote_addr or ""):
        try:
            return str(ipaddress.ip_address(candidate.strip()))
        except ValueError:
            continue
    return "unknown"


def log_failed_login(ip: str) -> None:
    # One stable line per failure on stdout (journald, tag "invoices"); fail2ban matches it.
    # Never the username or password.
    print(f"login failed ip={ip}", flush=True)


def _db():
    from .web import get_db  # the request's connection; web imports this module

    return get_db()


def _is_owner(username: str) -> bool:
    return hmac.compare_digest(username.encode(), current_app.config["AUTH_USERNAME"].encode())


def check_credentials(username: str, password: str) -> bool:
    """True for the owner's or an auditor's name with its password, in any state of the auditor
    account; whether that account may still log in is checked separately (auditor_problem)."""
    if _is_owner(username):
        password_hash = current_app.config["AUTH_PASSWORD_HASH"]
    else:
        account = auditors.find(_db(), username)
        password_hash = account.password_hash if account else None
    try:
        # A throwaway hash for an unknown name, so it costs as much time as a wrong password.
        password_ok = check_password_hash(password_hash or _DUMMY_HASH, password)
    except ValueError:
        password_ok = False
    return password_hash is not None and password_ok


def account_role(username: str) -> str | None:
    """The role of a known account, None for any other name: 'owner' for the account configured in
    the environment, 'auditor' for an auditor account in any state (GOBD.md item 11, Z1). The login
    log records account and role as they come from here."""
    if _is_owner(username):
        return "owner"
    return "auditor" if auditors.find(_db(), username) else None


def auditor_problem(username: str) -> str | None:
    """Why an auditor account may not log in or keep its session (revoked or expired), None while it
    is active. Writes a due expiry event first, so the end is in the account history."""
    conn = _db()
    auditors.expire_due(conn)
    account = auditors.find(conn, username)
    if account is None:
        return "Prüferzugang unbekannt"
    if not account.active:
        return f"Prüferzugang {auditors.STATE_LABELS[account.state]}"
    return None


def session_role() -> str | None:
    """Role of the logged-in session: 'owner' only for the owner's own name, 'auditor' for a session
    an auditor login created; None for anything else (no session, or one this version did not
    create). Sessions from before roles were stored count as the owner's when the name matches."""
    user = session.get("user")
    if not isinstance(user, str) or not user:
        return None
    role = session.get("role")
    if role == "auditor":
        return "auditor"
    if role in (None, "owner") and _is_owner(user):
        return "owner"
    return None


def log_event(event: str, account: str = "", role: str = "", detail: str = "") -> None:
    """Record an authentication event in the login log (loginlog.py); never raises on a write
    error. `account` must be a known account name, never free input."""
    log = current_app.extensions.get("login_log")
    if log is not None:
        log.record(event, ip=client_key(), user_agent=request.headers.get("User-Agent", ""),
                   account=account, role=role, detail=detail)


def session_problem() -> tuple[str, str] | None:
    """Why a request without a logged-in session still sent a session cookie: ('session_expired',
    account) for a correctly signed cookie of a login that is past its lifetime, ('session_rejected',
    '') for a cookie with a wrong signature (forged, or signed with an old secret key). None
    otherwise, e.g. the cookie of a visitor of the login page. Browsers usually drop an expired
    cookie themselves, so an expiry is only seen when the browser still sends it."""
    raw = request.cookies.get(current_app.config["SESSION_COOKIE_NAME"])
    serializer = current_app.session_interface.get_signing_serializer(current_app)
    if not raw or serializer is None:
        return None
    try:
        data = serializer.loads(raw)  # without max_age: only the signature is checked
    except BadSignature:
        return ("session_rejected", "")
    except Exception:  # noqa: BLE001 - an odd cookie must not break the redirect to the login
        return None
    user = data.get("user") if isinstance(data, dict) else None
    if not user:
        return None
    return ("session_expired", user if isinstance(user, str) and account_role(user) else "")


def login_user(username: str, role: str = "owner") -> None:
    session.clear()
    session["user"] = username
    session["role"] = role
    session["csrf"] = secrets.token_urlsafe(32)
    session.permanent = True


def csrf_token() -> str:
    if "csrf" not in session:
        session["csrf"] = secrets.token_urlsafe(32)
    return session["csrf"]


def check_csrf() -> None:
    if request.method in ("GET", "HEAD", "OPTIONS"):
        return
    sent = request.form.get("csrf_token", "")
    expected = session.get("csrf", "")
    if not expected or not hmac.compare_digest(sent, expected):
        abort(400, "CSRF-Token ungültig. Seite neu laden und erneut versuchen.")


def login_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if not session.get("user"):
            problem = session_problem()
            if problem:
                event, account = problem
                log_event(event, account=account, role=(account_role(account) or "") if account else "")
                session.clear()  # drops the cookie, so the same cookie is logged once
            return redirect(url_for("web.login", next=request.full_path if request.query_string else request.path))
        return view(*args, **kwargs)

    return wrapped

"""Single-user login with CSRF protection and a simple login throttle."""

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


def check_credentials(username: str, password: str) -> bool:
    expected_user = current_app.config["AUTH_USERNAME"]
    password_hash = current_app.config["AUTH_PASSWORD_HASH"]
    user_ok = hmac.compare_digest(username.encode(), expected_user.encode())
    try:
        password_ok = check_password_hash(password_hash if user_ok else _DUMMY_HASH, password)
    except ValueError:
        password_ok = False
    return user_ok and password_ok


def account_role(username: str) -> str | None:
    """The role of a known account, None for any other name. There is one account, the owner. A
    read-only auditor login (GOBD.md item 11, Z1) adds its own name here with the role 'auditor';
    the login log records account and role as they come from here."""
    expected = current_app.config["AUTH_USERNAME"]
    return "owner" if hmac.compare_digest(username.encode(), expected.encode()) else None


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

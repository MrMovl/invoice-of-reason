"""Persistent login log (docs/GOBD.md item 14): logins, failures, logouts and rejected sessions in
the append-only, hash-chained table `login_events`.

Rules (docs/verfahrensdokumentation/3-technik.md, login_events):
- Writing the log never breaks a login. Every write uses its own short-lived connection and any
  error goes to stderr (journald) only.
- Never a password, and never a username that is not a known account: a name typed by mistake can
  be a password, and an attacker's input does not belong in a chained table.
- The IP is stored shortened (IPv4 /24, IPv6 /48). The full IP of a failure stays only in the
  journald line fail2ban reads (auth.log_failed_login), with journald's own retention.
- Flood cap: noisy events (failures, locked attempts, rejected sessions) from one client are
  collapsed. The first one in a window of WINDOW_SECONDS is written at once, the rest of the window
  becomes one summary row with a count. Above HOURLY_ROW_CAP noisy rows in the last hour, new ones
  from all clients share one bucket per event and hour. Rows cannot be updated, so the counter is a
  second row, written when the window has passed and the next event arrives, on every login or
  logout, and when the log page is opened. Counts still in memory at a restart are lost; journald
  has every failure anyway.

The app runs one gunicorn worker with threads, so the in-memory buckets are shared and locked.
"""

from __future__ import annotations

import ipaddress
import sqlite3
import sys
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import db

EVENT_LABELS = {
    "login_ok": "Anmeldung",
    "login_failed": "Fehlversuch",
    "login_locked": "Abgewiesen (gesperrt)",
    "logout": "Abmeldung",
    "session_expired": "Sitzung abgelaufen",
    "session_rejected": "Sitzung ungültig",
}
COLLAPSED = ("login_failed", "login_locked", "session_expired", "session_rejected")
FAILURES = ("login_failed", "login_locked")
WINDOW_SECONDS = 60
OVERFLOW_WINDOW_SECONDS = 3600
HOURLY_ROW_CAP = 60
FAILURE_HINT_THRESHOLD = 10
USER_AGENT_MAX = 120
BUSY_TIMEOUT_MS = 2000

UNKNOWN_ACCOUNT = "unbekannter Benutzername"
SUMMARY = "Sammeleintrag"
OVERFLOW = "Sammeleintrag über alle Adressen (Obergrenze je Stunde erreicht)"


def short_ip(ip: str) -> str:
    """The network of an address: IPv4 /24, IPv6 /48; '' for anything that is not an IP."""
    try:
        address = ipaddress.ip_address(ip.strip())
    except ValueError:
        return ""
    prefix = 24 if address.version == 4 else 48
    return str(ipaddress.ip_network(f"{address}/{prefix}", strict=False))


def short_user_agent(user_agent: str) -> str:
    printable = "".join(c for c in user_agent if c.isprintable())
    return printable.strip()[:USER_AGENT_MAX]


@dataclass
class _Bucket:
    started: datetime
    ip: str
    user_agent: str
    role: str
    overflow: bool
    first_at: str = ""
    last_at: str = ""
    pending: int = 0
    accounts: set[str] = field(default_factory=set)
    unknown: bool = False


class LoginLog:
    def __init__(self, db_path: Path, clock: Callable[[], datetime] | None = None) -> None:
        self.db_path = db_path
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self._lock = threading.Lock()
        self._buckets: dict[tuple[str, str], _Bucket] = {}

    def record(self, event: str, *, ip: str, user_agent: str = "", account: str = "", role: str = "",
               detail: str = "") -> None:
        """Log one event; never raises. `account` must be a known account name or ''."""
        if event not in EVENT_LABELS:
            raise ValueError(f"unknown login event {event!r}")
        try:
            with self._lock:
                conn = self._connect()
                try:
                    now = self.clock()
                    if event in COLLAPSED:
                        self._flush(conn, now, expired_only=True)
                        self._collapsed(conn, now, event, ip, user_agent, account, role, detail)
                    else:
                        self._flush(conn, now, expired_only=False)
                        self._write(conn, {"at": _iso(now), "event": event, "account": account, "role": role,
                                           "ip": short_ip(ip), "user_agent": short_user_agent(user_agent),
                                           "count": 1, "detail": detail})
                finally:
                    conn.close()
        except Exception as e:  # noqa: BLE001 - the log must never break a login
            print(f"login log write failed: {type(e).__name__}: {e}", file=sys.stderr, flush=True)

    def flush(self) -> None:
        """Write the summary rows of all open buckets, e.g. before the log is shown."""
        try:
            with self._lock:
                if not self._buckets:
                    return
                conn = self._connect()
                try:
                    self._flush(conn, self.clock(), expired_only=False)
                finally:
                    conn.close()
        except Exception as e:  # noqa: BLE001
            print(f"login log write failed: {type(e).__name__}: {e}", file=sys.stderr, flush=True)

    def _connect(self) -> sqlite3.Connection:
        conn = db.connect(self.db_path)
        # A login must not wait long behind a backup holding the write lock.
        conn.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
        return conn

    def _collapsed(self, conn, now, event, ip, user_agent, account, role, detail) -> None:
        key = (event, ip)
        bucket = self._buckets.get(key) or self._buckets.get((event, "*"))
        if bucket is None:
            overflow = _noisy_rows_last_hour(conn, now) >= HOURLY_ROW_CAP
            bucket = _Bucket(started=now, ip=short_ip(ip), user_agent=short_user_agent(user_agent), role=role,
                             overflow=overflow)
            self._buckets[(event, "*") if overflow else key] = bucket
            if not overflow:
                self._write(conn, {"at": _iso(now), "event": event, "account": account, "role": role,
                                   "ip": bucket.ip, "user_agent": bucket.user_agent, "count": 1,
                                   "detail": detail or (UNKNOWN_ACCOUNT if not account and event in FAILURES else "")})
                return
        bucket.pending += 1
        bucket.first_at = bucket.first_at or _iso(now)
        bucket.last_at = _iso(now)
        bucket.accounts.add(account)
        bucket.unknown = bucket.unknown or (not account and event in FAILURES)
        if short_ip(ip) != bucket.ip:
            bucket.ip = ""
        if short_user_agent(user_agent) != bucket.user_agent:
            bucket.user_agent = ""
        if role != bucket.role:
            bucket.role = ""

    def _flush(self, conn, now: datetime, expired_only: bool) -> None:
        for key, bucket in list(self._buckets.items()):
            window = OVERFLOW_WINDOW_SECONDS if bucket.overflow else WINDOW_SECONDS
            if expired_only and now - bucket.started < timedelta(seconds=window):
                continue
            if bucket.pending:
                accounts = bucket.accounts - {""}
                detail = OVERFLOW if bucket.overflow else SUMMARY
                if bucket.unknown:
                    detail += f", darunter {UNKNOWN_ACCOUNT}"
                self._write(conn, {"at": bucket.last_at, "first_at": bucket.first_at, "event": key[0],
                                   "account": accounts.pop() if len(accounts) == 1 else "", "role": bucket.role,
                                   "ip": bucket.ip, "user_agent": bucket.user_agent, "count": bucket.pending,
                                   "detail": detail})
            del self._buckets[key]

    @staticmethod
    def _write(conn: sqlite3.Connection, values: dict) -> None:
        with conn:
            db._append(conn, "login_events", values)


def _iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).isoformat(timespec="seconds")


def _noisy_rows_last_hour(conn: sqlite3.Connection, now: datetime) -> int:
    marks = ", ".join("?" for _ in COLLAPSED)
    return conn.execute(f"SELECT COUNT(*) FROM login_events WHERE at >= ? AND event IN ({marks})",
                        (_iso(now - timedelta(hours=1)), *COLLAPSED)).fetchone()[0]


# ── Reading ───────────────────────────────────────────────────────────────


def failures_since_previous_login(conn: sqlite3.Connection) -> int:
    """Failed and refused attempts after the second newest successful login, i.e. since the login
    before the current one; all of them while there has been at most one login."""
    marks = ", ".join("?" for _ in FAILURES)
    row = conn.execute(
        f"""SELECT COALESCE(SUM(count), 0) FROM login_events WHERE event IN ({marks}) AND id > COALESCE(
                (SELECT id FROM login_events WHERE event = 'login_ok' ORDER BY id DESC LIMIT 1 OFFSET 1), 0)""",
        FAILURES).fetchone()
    return row[0]


def recent(conn: sqlite3.Connection, event: str = "", date_from: str = "", date_to: str = "",
           limit: int = 200) -> list[sqlite3.Row]:
    """Newest first. Dates are ISO yyyy-mm-dd, compared with the UTC date of `at`."""
    where, params = [], []
    if event in EVENT_LABELS:
        where.append("event = ?")
        params.append(event)
    if date_from:
        where.append("substr(at, 1, 10) >= ?")
        params.append(date_from)
    if date_to:
        where.append("substr(at, 1, 10) <= ?")
        params.append(date_to)
    clause = f"WHERE {' AND '.join(where)}" if where else ""
    return conn.execute(f"SELECT * FROM login_events {clause} ORDER BY id DESC LIMIT ?",
                        (*params, limit)).fetchall()

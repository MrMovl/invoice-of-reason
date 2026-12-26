"""Read-only auditor accounts for an Außenprüfung (docs/GOBD.md item 11, unmittelbarer
Datenzugriff Z1, GoBD Rz. 165).

The owner creates an account for the Prüfer with a last valid day (at most MAX_DAYS ahead) and,
optionally, the audited years. The program generates the password, shows it once and stores only its
scrypt hash, the scheme of the owner's password (`invoices hash-password`). The owner can revoke the
account at any time; an account whose last valid day has passed is expired.

Storage (migration "auditor accounts"): `auditor_accounts` holds one row per account that is never
changed or deleted; `auditor_events` is the append-only, hash-chained history: 'created', then at
most one of 'revoked' or 'expired'. Each event seals the account row (state_hash), so a silent change
of expiry date, years or hash breaks `invoices verify`.

An expiry happens by the calendar, not by an action, so its event is written when the program first
notices it: at the start of the app, on a login attempt or a request of that account, on the account
page, by the CLI commands and by `invoices verify`. The event's detail names the last valid day, so
the log shows when the account really ended. An expired account is refused from the first day after
its last valid day, whether its event has been written yet or not.

What an auditor may reach is decided in web.py (AUDITOR_ENDPOINTS, the central role check).
"""

from __future__ import annotations

import hmac
import re
import secrets
import sqlite3
from dataclasses import dataclass
from datetime import date, timedelta

from werkzeug.security import generate_password_hash

from . import db
from .archive import ArchiveError, _clean

MAX_DAYS = 90
NAME_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{2,31}$")
PASSWORD_BYTES = 18  # 24 URL-safe characters, about 144 bits
FIRST_YEAR = 1990
STATE_LABELS = {"active": "aktiv", "revoked": "widerrufen", "expired": "abgelaufen"}


@dataclass(frozen=True)
class Account:
    id: int
    username: str
    password_hash: str
    valid_until: str
    years: tuple[str, ...]  # empty: all years
    created_at: str
    state: str  # active, revoked or expired
    ended_at: str = ""
    ended_detail: str = ""

    @property
    def active(self) -> bool:
        return self.state == "active"


def parse_years(raw: str, today: date | None = None) -> tuple[str, ...]:
    """'2024, 2025' -> ('2024', '2025'); '' -> () for all years."""
    today = today or date.today()
    years = set()
    for part in re.split(r"[\s,;]+", raw or ""):
        if not part:
            continue
        if not re.fullmatch(r"[0-9]{4}", part) or not FIRST_YEAR <= int(part) <= today.year:
            raise ArchiveError(f"Ungültiges Prüfungsjahr: {part[:10]!r}. Jahre als JJJJ angeben, z. B. 2024, 2025.")
        years.add(part)
    return tuple(sorted(years))


def parse_valid_until(raw: str, today: date | None = None) -> date:
    today = today or date.today()
    try:
        until = date.fromisoformat((raw or "").strip())
    except ValueError:
        raise ArchiveError("Gültig bis: Datum als JJJJ-MM-TT angeben.") from None
    if until < today:
        raise ArchiveError("Gültig bis: Das Datum liegt in der Vergangenheit.")
    if until > today + timedelta(days=MAX_DAYS):
        raise ArchiveError(f"Gültig bis: höchstens {MAX_DAYS} Tage im Voraus. Bei Bedarf später einen neuen "
                           "Zugang anlegen.")
    return until


def _state(conn: sqlite3.Connection, row: sqlite3.Row, today: date) -> Account:
    ended = conn.execute(
        "SELECT action, at, detail FROM auditor_events WHERE account_id = ? AND action IN ('revoked', 'expired')",
        (row["id"],)).fetchone()
    if ended:
        state, ended_at, detail = ended["action"], ended["at"], ended["detail"]
    else:
        state = "expired" if row["valid_until"] < today.isoformat() else "active"
        ended_at, detail = "", ""
    return Account(id=row["id"], username=row["username"], password_hash=row["password_hash"],
                   valid_until=row["valid_until"], years=tuple(y for y in row["years"].split(",") if y),
                   created_at=row["created_at"], state=state, ended_at=ended_at, ended_detail=detail)


def _table_exists(conn: sqlite3.Connection) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'auditor_accounts'").fetchone() \
        is not None


def find(conn: sqlite3.Connection, username: str, today: date | None = None) -> Account | None:
    """The account of that name in any state, None if there is none."""
    if not username or not _table_exists(conn):
        return None
    row = conn.execute("SELECT * FROM auditor_accounts WHERE username = ?", (username,)).fetchone()
    return _state(conn, row, today or date.today()) if row else None


def all_accounts(conn: sqlite3.Connection, today: date | None = None) -> list[Account]:
    if not _table_exists(conn):
        return []
    today = today or date.today()
    return [_state(conn, row, today) for row in conn.execute("SELECT * FROM auditor_accounts ORDER BY id DESC")]


def create(conn: sqlite3.Connection, username: str, valid_until: date, years: tuple[str, ...],
           owner_username: str, today: date | None = None) -> str:
    """Create an account and return its password, the only time it exists in clear text."""
    today = today or date.today()
    username = (username or "").strip()
    if not NAME_RE.match(username):
        raise ArchiveError("Benutzername: 3–32 Zeichen, Kleinbuchstaben, Ziffern, Punkt, Binde- oder Unterstrich, "
                           "am Anfang ein Buchstabe oder eine Ziffer.")
    if hmac.compare_digest(username.encode(), owner_username.encode()):
        raise ArchiveError("Der Benutzername ist der des Inhabers. Bitte einen anderen wählen.")
    if valid_until < today or valid_until > today + timedelta(days=MAX_DAYS):
        raise ArchiveError(f"Gültig bis: heute bis höchstens {MAX_DAYS} Tage im Voraus.")
    if conn.execute("SELECT 1 FROM auditor_accounts WHERE username = ?", (username,)).fetchone():
        raise ArchiveError("Diesen Benutzernamen gab es schon. Jeder Prüferzugang bekommt einen eigenen Namen, "
                           "damit das Protokoll eindeutig bleibt.")
    password = secrets.token_urlsafe(PASSWORD_BYTES)
    with conn:
        if not conn.in_transaction:
            conn.execute("BEGIN IMMEDIATE")
        cur = conn.execute(
            "INSERT INTO auditor_accounts (username, password_hash, valid_until, years, created_at) VALUES (?, ?, ?, ?, ?)",
            (username, generate_password_hash(password, method="scrypt"), valid_until.isoformat(), ",".join(years),
             db.now_iso()))
        years_text = ", ".join(years) if years else "alle"
        db._append(conn, "auditor_events", {
            "account_id": cur.lastrowid, "at": db.now_iso(), "action": "created",
            "detail": f"gültig bis {valid_until.isoformat()}, Jahre: {years_text}"})
    return password


def revoke(conn: sqlite3.Connection, username: str, reason: str = "", today: date | None = None) -> None:
    today = today or date.today()
    expire_due(conn, today)
    account = find(conn, username, today)
    if account is None:
        raise ArchiveError(f"Keinen Prüferzugang {username!r} gefunden.")
    if not account.active:
        raise ArchiveError(f"Der Prüferzugang {username} ist bereits {STATE_LABELS[account.state]}.")
    reason = _clean(reason, "Grund", 500, required=False)
    with conn:
        db._append(conn, "auditor_events", {"account_id": account.id, "at": db.now_iso(), "action": "revoked",
                                            "detail": reason})


def expire_due(conn: sqlite3.Connection, today: date | None = None) -> list[str]:
    """Write the 'expired' event of every account past its last valid day that has none yet. Returns
    their names. Cheap when there is nothing to do: one query."""
    if not _table_exists(conn):
        return []
    today = today or date.today()
    due = conn.execute(
        "SELECT id, username, valid_until FROM auditor_accounts a WHERE valid_until < ? AND NOT EXISTS ("
        "SELECT 1 FROM auditor_events e WHERE e.account_id = a.id AND e.action IN ('revoked', 'expired')) ORDER BY id",
        (today.isoformat(),)).fetchall()
    if not due:
        return []
    with conn:
        if not conn.in_transaction:
            conn.execute("BEGIN IMMEDIATE")
        written = []
        for row in due:
            # Re-checked under the write lock: another request may have written it meanwhile.
            if conn.execute("SELECT 1 FROM auditor_events WHERE account_id = ? AND action IN ('revoked', 'expired')",
                            (row["id"],)).fetchone():
                continue
            db._append(conn, "auditor_events", {"account_id": row["id"], "at": db.now_iso(), "action": "expired",
                                                "detail": f"abgelaufen, gültig bis {row['valid_until']}"})
            written.append(row["username"])
    return written


def history(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    if not _table_exists(conn):
        return []
    return conn.execute(
        "SELECT e.*, a.username FROM auditor_events e JOIN auditor_accounts a ON a.id = e.account_id "
        "ORDER BY e.id DESC").fetchall()

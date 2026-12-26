"""Locking a year after its EÜR is filed (docs/GOBD.md item 12).

A lock says: the figures of this year went to the tax office and must not change by accident. It
is a row in the append-only, hash-chained table `locked_years`; unlocking and locking again are
further rows, each with a reason, and each step is also written to the system log. A year is locked
while its newest row is a lock.

What a locked year refuses, here with a German message and in the database with triggers (db.py,
migration "locked years"):

- Invoices: a new invoice or Stornorechnung dated in the year; a change of payment status, payment
  date or payment method when the old or the new payment date falls in the year. A receipt counts
  in the year of its payment date (Zuflussprinzip), a refund on a Stornorechnung likewise.
- Expenses: a change of any booking field (everything but the note) while the expense counts in
  the year before or after the change; voiding and unvoiding are such changes. A paid expense counts
  in its booking year (payment date, else document date, else upload). A § 13b purchase also counts
  in the year of its document date for the § 13b sums, open or paid, as long as it is not voided.
- New paid expenses booked into the year, and external receipts dated in it.

What it leaves alone, because the figures of the locked year stay the same:

- Notes, on invoices and expenses.
- Open invoices and open expenses: they count nowhere yet. Paying one with a date in an open year
  books it there (a late payment of an old invoice), and a Stornorechnung dated in an open year may
  cancel an invoice of a locked year: the original keeps its receipt in its year, the refund counts
  when it is paid.
- Uploads: a document is always archived. If its date points into a locked year it is recorded as
  open, so that it counts nowhere until its payment is entered.
- Quotes: they are no Buchungsbelege.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Mapping
from datetime import date

from . import db
from .archive import ArchiveError, _clean, quote
from .pdf import format_date

REASON_MAX = 500
# Booking fields of an expense: a change of any of them in a locked year is refused. Kept equal to
# the column list of the trigger expenses_locked_year_booking.
EXPENSE_BOOKING_FIELDS = ("vendor", "invoice_number", "expense_date", "amount_cents", "category", "status",
                          "paid_date", "payment_method", "reverse_charge", "treatment", "business_percent")
HOW_TO_CORRECT = ("Korrekturen gehören ins laufende Jahr. Ist das abgeschlossene Jahr selbst falsch, kann es "
                  "unter „Jahre“ mit Begründung wieder geöffnet werden.")


class YearLockedError(ArchiveError):
    pass


class UnreviewedError(ArchiveError):
    """Locking refused: unreviewed uploads count in the year. After the lock they could never be
    reviewed, since every value the review sets is a booking field."""

    def __init__(self, year: str, count: int):
        self.year, self.count = year, count
        super().__init__(f"{count} Beleg(e) aus {year} sind noch nicht geprüft und zählen mit den erkannten Werten "
                         f"in {year}. Erst prüfen, dann das Jahr abschließen.")


def _table_exists(conn: sqlite3.Connection) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'locked_years'").fetchone() \
        is not None


def latest(conn: sqlite3.Connection) -> dict[str, sqlite3.Row]:
    """Newest row per year, i.e. the current state of every year that was ever locked."""
    if not _table_exists(conn):
        return {}
    return {r["year"]: r for r in conn.execute(
        "SELECT * FROM locked_years WHERE id IN (SELECT MAX(id) FROM locked_years GROUP BY year) ORDER BY year")}


def locked(conn: sqlite3.Connection) -> set[str]:
    return {year for year, row in latest(conn).items() if row["action"] == "lock"}


def last_lock(conn: sqlite3.Connection, year: str):
    return conn.execute("SELECT * FROM locked_years WHERE year = ? AND action = 'lock' ORDER BY id DESC LIMIT 1",
                        (year,)).fetchone() if _table_exists(conn) else None


def reopened(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """Years unlocked again after a lock: shown prominently until they are locked again."""
    return [row for row in latest(conn).values() if row["action"] == "unlock"]


def history(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    if not _table_exists(conn):
        return []
    return conn.execute("SELECT * FROM locked_years ORDER BY id DESC").fetchall()


def _refuse(conn: sqlite3.Connection, year: str, what: str) -> None:
    row = last_lock(conn, year)
    filed = f", EÜR abgegeben am {format_date(date.fromisoformat(row['filed_on']))}" \
        if row is not None and row["filed_on"] else ""
    raise YearLockedError(f"Das Jahr {year} ist abgeschlossen{filed}. {what} {HOW_TO_CORRECT}")


def _year(day: str | None) -> str | None:
    return day[:4] if day else None


# ── Invoices ──────────────────────────────────────────────────────────────


def invoice_counts(row: Mapping) -> bool:
    """Whether the payment of an invoice row is a receipt or refund (expenses.cash_summary)."""
    if not row.get("paid_date"):
        return False
    if row.get("kind") == "cancellation":
        return row.get("status") == "paid"
    return row.get("status") in ("paid", "cancelled")


def check_invoice_payment(conn: sqlite3.Connection, old: Mapping, new: Mapping) -> None:
    """Refuse a change of payment status, date or method touching a locked year."""
    old, new = dict(old), {**dict(old), **new}
    if (old.get("paid_date") == new.get("paid_date") and old.get("payment_method") == new.get("payment_method")
            and invoice_counts(old) == invoice_counts(new)):
        return
    years = locked(conn)
    for day in (old.get("paid_date"), new.get("paid_date")):
        if _year(day) in years:
            _refuse(conn, _year(day), f"Die Zahlung zählt in {_year(day)} und kann dort nicht mehr geändert "
                                      "oder neu erfasst werden.")


def check_new_invoice(conn: sqlite3.Connection, issue_date: date, document: str = "Rechnung") -> None:
    year = f"{issue_date.year:04d}"
    if year in locked(conn):
        _refuse(conn, year, f"Eine {document} mit Datum in {year} kann nicht mehr erstellt werden.")


# ── Expenses ──────────────────────────────────────────────────────────────


def expense_booking_year(row: Mapping) -> str | None:
    """The year a paid expense counts in (expenses.booking_date_sql); None if it counts nowhere."""
    if row.get("status") != "paid":
        return None
    return _year(row.get("paid_date") or row.get("expense_date") or (row.get("created_at") or "")[:10])


def expense_rc_year(row: Mapping) -> str | None:
    """The year of a § 13b purchase (expenses.reverse_charge_date_sql); None if it counts nowhere."""
    if row.get("reverse_charge") != "13b" or row.get("status") == "void":
        return None
    return _year(row.get("expense_date") or row.get("paid_date") or (row.get("created_at") or "")[:10])


def _rc_key(row: Mapping) -> tuple:
    """What the § 13b sums see of an expense: its quarter (they are reported per quarter) and amount."""
    if expense_rc_year(row) is None:
        return (None, None, None)
    day = row.get("expense_date") or row.get("paid_date") or row.get("created_at")[:10]
    return (day[:4], (int(day[5:7]) + 2) // 3, row.get("amount_cents"))


def check_expense(conn: sqlite3.Connection, old: Mapping | None, new: Mapping) -> None:
    """Refuse a new expense, or a change of one, that touches the figures of a locked year.
    `old` is None for a new expense; `new` holds the changed values (merged over `old`)."""
    years = locked(conn)
    if not years:
        return
    before = dict(old) if old is not None else {}
    after = {**before, **new}
    if old is None:
        booking_changed, rc_changed = True, True
    else:
        booking_changed = any(before.get(k) != after.get(k) for k in EXPENSE_BOOKING_FIELDS)
        # The § 13b sums only see the quarter, the amount and whether the purchase counts.
        rc_changed = _rc_key(before) != _rc_key(after)
    candidates = []
    if booking_changed:
        candidates += [(expense_booking_year(r), "booking") for r in ((before,) if old is not None else ()) + (after,)]
    if rc_changed:
        candidates += [(expense_rc_year(r), "rc") for r in ((before,) if old is not None else ()) + (after,)]
    for year, part in candidates:
        if year in years:
            if old is None:
                what = f"Ein Beleg kann nicht mehr in {year} gebucht werden."
            elif part == "rc":
                what = (f"Der Beleg zählt in {year} zu den § 13b-Summen; Betrag, Quartal des Rechnungsdatums und "
                        "Markierung bleiben.")
            else:
                what = f"Der Beleg zählt in {year}; seine Buchungsdaten bleiben, nur die Notiz ist noch änderbar."
            if part == "booking" and expense_booking_year(after) == year and not after.get("paid_date"):
                what += " Wurde er in einem offenen Jahr bezahlt, das Zahlungsdatum angeben."
            _refuse(conn, year, what)


# ── External receipts ─────────────────────────────────────────────────────


def check_receipt(conn: sqlite3.Connection, received_on: date) -> None:
    year = f"{received_on.year:04d}"
    if year in locked(conn):
        _refuse(conn, year, f"Ein Umsatz mit Datum in {year} kann nicht mehr erfasst werden.")


# ── Lock and unlock ───────────────────────────────────────────────────────


def _parse_year(year: int | str) -> int:
    try:
        value = int(str(year).strip())
    except ValueError:
        raise ArchiveError("Jahr als JJJJ angeben.") from None
    if not 2000 <= value <= 2999:
        raise ArchiveError("Jahr als JJJJ angeben.")
    return value


def unreviewed(conn: sqlite3.Connection, year: str) -> int:
    """Expenses counting in the year whose recognised values were never checked."""
    from .expenses import booking_date_sql

    return conn.execute(f"SELECT COUNT(*) FROM expenses WHERE reviewed = 0 AND status = 'paid'"
                        f" AND substr({booking_date_sql()}, 1, 4) = ?", (year,)).fetchone()[0]


def lock_year(conn: sqlite3.Connection, year: int | str, reason: str, filed_on: date | None = None,
              today: date | None = None) -> None:
    """Lock a past year, or lock it again after an unlock."""
    today = today or date.today()
    value = _parse_year(year)
    y = f"{value:04d}"
    reason = _clean(reason, "Grund", REASON_MAX)
    if value >= today.year:
        raise ArchiveError("Nur ein abgelaufenes Jahr kann abgeschlossen werden.")
    if filed_on is not None and filed_on <= date(value, 12, 31):
        raise ArchiveError(f"Die EÜR für {y} kann erst nach dem Jahresende abgegeben worden sein.")
    if filed_on is not None and filed_on > today:
        raise ArchiveError("Das Abgabedatum liegt in der Zukunft.")
    open_reviews = unreviewed(conn, y)
    if open_reviews:
        raise UnreviewedError(y, open_reviews)
    with conn:
        state = latest(conn).get(y)
        if state is not None and state["action"] == "lock":
            raise ArchiveError(f"Das Jahr {y} ist bereits abgeschlossen.")
        again = state is not None
        db._append(conn, "locked_years", {"year": y, "action": "lock", "reason": reason,
                                          "filed_on": filed_on.isoformat() if filed_on else None,
                                          "at": db.now_iso()})
        detail = [y + (" erneut abgeschlossen" if again else " abgeschlossen"), f"Grund: {quote(reason)}"]
        if filed_on:
            detail.append(f"EÜR abgegeben am {format_date(filed_on)}")
        db.add_system_event(conn, "year_locked", "; ".join(detail))


def unlock_year(conn: sqlite3.Connection, year: int | str, reason: str) -> None:
    """Open a locked year again. Only with a reason; the year is flagged until it is locked again."""
    y = f"{_parse_year(year):04d}"
    reason = _clean(reason, "Grund für das Wiederöffnen", REASON_MAX)
    with conn:
        state = latest(conn).get(y)
        if state is None or state["action"] != "lock":
            raise ArchiveError(f"Das Jahr {y} ist nicht abgeschlossen.")
        db._append(conn, "locked_years", {"year": y, "action": "unlock", "reason": reason, "at": db.now_iso()})
        db.add_system_event(conn, "year_unlocked", f"{y} wieder geöffnet; Grund: {quote(reason)}")

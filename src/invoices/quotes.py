"""Angebote (quotes): own number range, issuing, status changes and integrity checks.

A quote is not a Buchungsbeleg: nothing is owed and nothing is received. It lives in its own table
`quotes` with its own history `quote_events`, so no sum, number range or check over `invoices`
(cash_summary, the § 19 turnover monitor, the invoice gap analysis) can ever see it. A sent quote
is an abgesandter Handels- oder Geschäftsbrief (§ 147 Abs. 1 Nr. 3 AO), so it is archived like an
invoice: rendered once on creation through the invoice layout, written once, read-only, with its
SHA-256 recorded.

Numbering follows `A-YYYY-NNN` and is checked by a parallel implementation of the invoice rules
rather than a generalised one: the invoice functions stay exactly as they are.
"""

from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import asdict, dataclass
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

from . import db
from .archive import (
    NUMBER_RE,
    ArchiveError,
    _clean,
    _de,
    _write_once,
    items_description,
    items_title,
    parse_date,
    parse_items,
    quote as quoted,
    retain_until,
    sha256_bytes,
    slugify,
    verify_file,
)
from .pdf import SMALL_BUSINESS_NOTE, InvoiceData, LineItem, Quote, Sender, format_date, render_invoice

PREFIX = "A"
SCHEME_RE = re.compile(r"^A-(\d{4})-(\d{3,})$")
SCHEME = "A-JJJJ-NNN"
# Quote PDFs sit below the invoice archive, so backups, restores and the read-only rule cover them
# without a change; the subfolder keeps them apart from the invoice years.
ARCHIVE_SUBDIR = "angebote"
DEFAULT_VALID_DAYS = 30
MAX_VALID_DAYS = 365

STATUS_NAMES = {"open": "Offen", "accepted": "Angenommen", "rejected": "Abgelehnt", "expired": "Abgelaufen"}


def table_exists(conn: sqlite3.Connection) -> bool:
    """False on a database from before the quotes migration, e.g. a restored old backup."""
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'quotes'").fetchone() is not None


# ── Numbering (GoBD Rz. 40, 50, applied to the quote range) ───────────────


def next_number(conn: sqlite3.Connection, year: int) -> str:
    highest = 0
    pattern = re.compile(rf"^{PREFIX}-{year}-(\d+)$")
    for (number,) in conn.execute("SELECT number FROM quotes WHERE number LIKE ?", (f"{PREFIX}-{year}-%",)):
        m = pattern.match(number)
        if m:
            highest = max(highest, int(m.group(1)))
    return f"{PREFIX}-{year}-{highest + 1:03d}"


def number_problem(conn: sqlite3.Connection, number: str, issue_date: date) -> str | None:
    """Why a new quote number breaks the running sequence, or None. Same rules as for invoices:
    the scheme, the year of the quote date, no gap after the highest number; filling a gap is fine."""
    m = SCHEME_RE.match(number)
    if not m:
        return f"Angebot {number} passt nicht zum Nummernschema {SCHEME}."
    if int(m.group(1)) != issue_date.year:
        return f"Angebot {number} passt nicht zum Angebotsdatum {format_date(issue_date)}."
    expected = next_number(conn, int(m.group(1)))
    if int(m.group(2)) > int(expected.rsplit("-", 1)[1]):
        return f"Angebot {number} lässt eine Lücke im Nummernkreis {PREFIX}-{m.group(1)} (nächste Nummer: {expected})."
    return None


def number_gaps(conn: sqlite3.Connection) -> dict[str, dict]:
    """Gap analysis of the quote numbers, newest year first, only years with findings:
    {year: {"missing": [numbers], "irregular": [(number, problem)]}}."""
    found: dict[str, dict] = {}

    def year(y: str) -> dict:
        return found.setdefault(y, {"missing": [], "irregular": []})

    if not table_exists(conn):
        return found
    used: dict[str, set[int]] = {}
    for row in conn.execute("SELECT number, issue_date FROM quotes ORDER BY issue_date, number"):
        issue_year = row["issue_date"][:4]
        m = SCHEME_RE.match(row["number"])
        if not m:
            year(issue_year)["irregular"].append((row["number"], f"passt nicht zum Nummernschema {SCHEME}"))
            continue
        used.setdefault(m.group(1), set()).add(int(m.group(2)))
        if m.group(1) != issue_year:
            year(issue_year)["irregular"].append(
                (row["number"], f"passt nicht zum Angebotsdatum {_de(row['issue_date'])}"))
    for y, numbers in used.items():
        missing = [f"{PREFIX}-{y}-{n:03d}" for n in range(1, max(numbers)) if n not in numbers]
        if missing:
            year(y)["missing"] = missing
    return dict(sorted(found.items(), reverse=True))


def number_findings(conn: sqlite3.Connection, years: tuple[str, ...] = ()) -> list[str]:
    """number_gaps as German messages, consecutive missing numbers joined into ranges; only for
    `years` when given (an auditor limited to them)."""
    messages = []
    for y, result in number_gaps(conn).items():
        if years and y not in years:
            continue
        ranges: list[list[str]] = []
        previous = None
        for number in result["missing"]:
            n = int(number.rsplit("-", 1)[1])
            if previous is not None and n == previous + 1:
                ranges[-1][1] = number
            else:
                ranges.append([number, number])
            previous = n
        if ranges:
            gaps = ", ".join(a if a == b else f"{a} bis {b}" for a, b in ranges)
            messages.append(f"Nummernkreis {PREFIX}-{y}: Lücke bei {gaps}")
        messages += [f"Angebot {number} {problem}" for number, problem in result["irregular"]]
    return messages


def validate_number(conn: sqlite3.Connection, number: str) -> str:
    number = number.strip()
    if not NUMBER_RE.match(number):
        raise ArchiveError("Angebotsnummer darf nur Buchstaben, Ziffern, '-', '_' und '.' enthalten.")
    if conn.execute("SELECT 1 FROM quotes WHERE number = ?", (number,)).fetchone():
        raise ArchiveError(f"Angebotsnummer {number} ist bereits vergeben.")
    # Keep identifiers unambiguous: a quote never carries a number an invoice already has.
    if conn.execute("SELECT 1 FROM invoices WHERE number = ?", (number,)).fetchone():
        raise ArchiveError(f"{number} ist bereits eine Rechnungsnummer.")
    return number


# ── Form ───────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class QuoteInput:
    """Validated form input for a new quote."""

    number: str
    issue_date: date
    service_from: date
    service_to: date | None
    valid_until: date
    customer_name: str
    customer_street: str
    customer_city: str
    items: tuple[LineItem, ...]
    number_reason: str = ""  # why a number outside the running sequence is used on purpose

    @property
    def amount(self) -> Decimal:
        return sum((item.amount for item in self.items), Decimal(0))

    @property
    def service_date(self) -> str:
        service = format_date(self.service_from)
        if self.service_to and self.service_to != self.service_from:
            service = f"{service} bis {format_date(self.service_to)}"
        return service

    def to_invoice_data(self) -> InvoiceData:
        """The layout's input. Due date and payment days are not printed on a quote."""
        return InvoiceData(
            number=self.number, issue_date=self.issue_date, service_date=self.service_date,
            due_date=self.valid_until, payment_days=0, customer_name=self.customer_name,
            customer_street=self.customer_street, customer_city=self.customer_city, items=self.items,
        )

    @property
    def layout(self) -> Quote:
        return Quote(valid_until=self.valid_until)


def parse_quote_form(form) -> QuoteInput:
    issue_date = parse_date(form.get("issue_date"), "Angebotsdatum")
    service_from = parse_date(form.get("service_from"), "Leistungsdatum")
    service_to = parse_date(form.get("service_to"), "Leistungsdatum bis", required=False)
    if service_to and service_to < service_from:
        raise ArchiveError("Leistungszeitraum endet vor seinem Beginn.")
    valid_until = parse_date(form.get("valid_until"), "Angebot gültig bis")
    if valid_until < issue_date:
        raise ArchiveError("Das Angebot kann nicht vor dem Angebotsdatum ablaufen.")
    if valid_until > issue_date + timedelta(days=MAX_VALID_DAYS):
        raise ArchiveError(f"Ein Angebot gilt höchstens {MAX_VALID_DAYS} Tage.")
    reason = ""
    if form.get("number_override"):
        reason = _clean(form.get("number_reason"), "Grund für die abweichende Nummer", 200)
    return QuoteInput(
        number=(form.get("number") or "").strip(),
        issue_date=issue_date,
        service_from=service_from,
        service_to=service_to,
        valid_until=valid_until,
        customer_name=_clean(form.get("customer_name"), "Kunde", 80),
        customer_street=_clean(form.get("customer_street"), "Straße", 80),
        customer_city=_clean(form.get("customer_city"), "PLZ und Ort", 80),
        items=parse_items(form, document="Angebot"),
        number_reason=reason,
    )


def pdf_filename(number: str, customer_name: str) -> str:
    return f"Angebot_{number}_{slugify(customer_name)}.pdf"


# ── Issuing ────────────────────────────────────────────────────────────────


def render(inp: QuoteInput, sender: Sender) -> bytes:
    return render_invoice(inp.to_invoice_data(), sender, quote=inp.layout)


def issue_quote(conn: sqlite3.Connection, archive_dir: Path, inp: QuoteInput, sender: Sender,
                retention_years: int) -> int:
    """Render, archive and record a new quote. Returns the quote id. No turnover check: a quote
    is not a receipt and creates no claim."""
    number = validate_number(conn, inp.number)
    detail = ""
    problem = number_problem(conn, number, inp.issue_date)
    if problem:
        if not inp.number_reason:
            raise ArchiveError(f"{problem} Um sie trotzdem zu verwenden, „Abweichende Nummer bewusst "
                               "verwenden“ ankreuzen und einen Grund angeben.")
        detail = f"Abweichende Nummer: {problem} Grund: {quoted(inp.number_reason)}"
    data = inp.to_invoice_data()
    layout = inp.layout
    pdf = render_invoice(data, sender, quote=layout)
    rel_path = f"{ARCHIVE_SUBDIR}/{inp.issue_date.year}/{pdf_filename(number, inp.customer_name)}"
    payload = {
        "quote": {
            **{k: str(v) for k, v in asdict(data).items() if k not in ("items", "due_date", "payment_days")},
            "valid_until": inp.valid_until.isoformat(),
            "amount": str(data.amount),
            "items": [{"title": i.title, "description": i.description, "amount": str(i.amount)}
                      for i in data.items],
        },
        "sender": asdict(sender),
        # Fixed texts printed on this PDF, as for invoices.
        "texts": {"small_business_note": SMALL_BUSINESS_NOTE, "closing": layout.closing},
    }
    now = db.now_iso()
    row = {
        "number": number,
        "issue_date": inp.issue_date.isoformat(),
        "service_date": data.service_date,
        "valid_until": inp.valid_until.isoformat(),
        "customer_name": inp.customer_name,
        "customer_street": inp.customer_street,
        "customer_city": inp.customer_city,
        "title": items_title(data.items),
        "description": items_description(data.items),
        "amount_cents": int(data.amount * 100),
        "pdf_path": rel_path,
        "pdf_sha256": sha256_bytes(pdf),
        "pdf_size": len(pdf),
        "payload_json": json.dumps(payload, ensure_ascii=False, sort_keys=True),
        "retain_until": retain_until(inp.issue_date, retention_years).isoformat(),
        "created_at": now,
        "updated_at": now,
    }
    cols = ", ".join(row)
    marks = ", ".join("?" for _ in row)
    written = False
    try:
        cur = conn.execute(f"INSERT INTO quotes ({cols}) VALUES ({marks})", tuple(row.values()))
        quote_id = cur.lastrowid
        db.add_quote_event(conn, quote_id, "created",
                           "; ".join(filter(None, [f"sha256={row['pdf_sha256']}", detail])))
        _write_once(archive_dir, rel_path, pdf)
        written = True
        conn.commit()
    except BaseException as e:
        conn.rollback()
        if written:
            (archive_dir / rel_path).unlink(missing_ok=True)
        if isinstance(e, sqlite3.IntegrityError):
            raise ArchiveError(f"Angebot konnte nicht gespeichert werden: {e}") from None
        raise
    return quote_id


# ── Status and notes ───────────────────────────────────────────────────────


def is_expired(row, today: date | None = None) -> bool:
    """Open, but the validity date has passed. Only displayed: nothing changes the status by itself."""
    today = today or date.today()
    return row["status"] == "open" and row["valid_until"] < today.isoformat()


def set_status(conn: sqlite3.Connection, quote_id: int, status: str, note: str = "") -> None:
    """Change the status; the event records old -> new (GoBD Rz. 58). Moving a quote that is
    already decided (accepted, rejected, expired) needs a reason: that is a correction."""
    if status not in STATUS_NAMES:
        raise ArchiveError("Unbekannter Status.")
    note = note.replace("\r\n", "\n").strip()
    if len(note) > 500:
        raise ArchiveError("Grund ist zu lang (max. 500 Zeichen).")
    with conn:
        row = conn.execute("SELECT status FROM quotes WHERE id = ?", (quote_id,)).fetchone()
        if row is None:
            raise ArchiveError("Angebot nicht gefunden.")
        if row["status"] == status:
            raise ArchiveError(f"Das Angebot ist bereits „{STATUS_NAMES[status]}“.")
        if row["status"] == "accepted":
            counting = [inv["number"] for inv in invoices_of(conn, quote_id) if inv["status"] != "cancelled"]
            if counting:
                raise ArchiveError(f"Aus dem Angebot ist die Rechnung {', '.join(counting)} entstanden; es bleibt "
                                   "„Angenommen“, solange diese nicht storniert ist.")
        if row["status"] != "open" and not note:
            raise ArchiveError(f"Das Angebot ist bereits „{STATUS_NAMES[row['status']]}“. Für eine "
                               "Korrektur des Status bitte einen Grund angeben.")
        conn.execute("UPDATE quotes SET status = ?, updated_at = ? WHERE id = ?",
                     (status, db.now_iso(), quote_id))
        changes = [f"Status: {STATUS_NAMES[row['status']]} → {STATUS_NAMES[status]}"]
        if note:
            changes.append(f"Grund: {quoted(note)}")
        db.add_quote_event(conn, quote_id, f"status:{status}", "; ".join(changes))


def set_notes(conn: sqlite3.Connection, quote_id: int, notes: str) -> None:
    notes = notes.replace("\r\n", "\n").strip()
    if len(notes) > 2000:
        raise ArchiveError("Notiz ist zu lang (max. 2000 Zeichen).")
    with conn:
        row = conn.execute("SELECT notes FROM quotes WHERE id = ?", (quote_id,)).fetchone()
        if row is None:
            raise ArchiveError("Angebot nicht gefunden.")
        if row["notes"] == notes:
            return
        conn.execute("UPDATE quotes SET notes = ?, updated_at = ? WHERE id = ?", (notes, db.now_iso(), quote_id))
        db.add_quote_event(conn, quote_id, "notes", f"Notiz: {quoted(row['notes'])} → {quoted(notes)}")


# ── Turning an accepted quote into an invoice (issue #24 part B) ──────────
#
# The invoice is issued through the normal invoice form and archive.issue_invoice, with all its
# checks (own invoice number, number sequence, § 19 turnover limit). Only the link is new:
# invoices.from_quote_id, logged in both histories. A quote can lead to a new invoice again only
# when every earlier invoice from it is cancelled (e.g. by a Stornorechnung after a mistake), so
# one accepted quote never has two invoices that both count.


def invoices_of(conn: sqlite3.Connection, quote_id: int) -> list:
    """The invoices created from a quote, oldest first. Empty before the migration."""
    if "from_quote_id" not in db._columns(conn, "invoices"):
        return []
    return conn.execute(
        "SELECT id, number, issue_date, amount_cents, status FROM invoices WHERE from_quote_id = ? ORDER BY id",
        (quote_id,)).fetchall()


def invoice_problem(conn: sqlite3.Connection, quote_id: int) -> str | None:
    """Why no invoice may be created from this quote now, or None."""
    row = conn.execute("SELECT number, status FROM quotes WHERE id = ?", (quote_id,)).fetchone()
    if row is None:
        return "Angebot nicht gefunden."
    if row["status"] != "accepted":
        return (f"Angebot {row['number']} ist „{STATUS_NAMES[row['status']]}“; nur ein angenommenes "
                "Angebot kann in eine Rechnung übernommen werden.")
    active = [inv["number"] for inv in invoices_of(conn, quote_id) if inv["status"] != "cancelled"]
    if active:
        return (f"Aus Angebot {row['number']} ist bereits die Rechnung {', '.join(active)} entstanden. "
                "Eine weitere Rechnung ist erst möglich, wenn diese storniert ist.")
    return None


SERVICE_DATE_RE = re.compile(r"^(\d{2})\.(\d{2})\.(\d{4})(?: bis (\d{2})\.(\d{2})\.(\d{4}))?$")


def service_period(service_date: str) -> tuple[date | None, date | None]:
    """The printed service date ("16.09.2026" or "16.09.2026 bis 30.09.2026") as dates, for
    prefilling the invoice form. (None, None) if the text has another form."""
    m = SERVICE_DATE_RE.match(service_date.strip())
    if not m:
        return None, None
    try:
        start = date(int(m.group(3)), int(m.group(2)), int(m.group(1)))
        end = date(int(m.group(6)), int(m.group(5)), int(m.group(4))) if m.group(4) else None
    except ValueError:
        return None, None
    return start, end


def items(row) -> list[dict]:
    """The positions of a quote from payload_json, with amount_cents for display."""
    payload = json.loads(row["payload_json"] or "{}")
    result = []
    for item in payload.get("quote", {}).get("items") or []:
        if isinstance(item, dict):
            result.append({**item, "amount_cents": int(Decimal(str(item.get("amount", "0"))) * 100)})
    return result


# ── Integrity ──────────────────────────────────────────────────────────────


def verify_quote(archive_dir: Path, row) -> str | None:
    return verify_file(archive_dir / row["pdf_path"], row["pdf_sha256"])


def verify_all(conn: sqlite3.Connection, archive_dir: Path) -> list[tuple[str, str]]:
    """Every archived quote PDF against its recorded hash. Nothing to check before the migration."""
    if not table_exists(conn):
        return []
    problems = []
    for row in conn.execute("SELECT number, pdf_path, pdf_sha256 FROM quotes ORDER BY number"):
        problem = verify_quote(archive_dir, row)
        if problem:
            problems.append((f"Angebot {row['number']}", problem))
    return problems


def count(conn: sqlite3.Connection) -> int:
    return conn.execute("SELECT COUNT(*) FROM quotes").fetchone()[0] if table_exists(conn) else 0


def customers(conn: sqlite3.Connection):
    """Most recent address per customer from invoices and quotes, for autofill: a new customer
    often gets a quote first."""
    return conn.execute(
        """SELECT customer_name, customer_street, customer_city, MAX(created_at) AS latest FROM (
               SELECT customer_name, customer_street, customer_city, created_at FROM invoices WHERE kind = ''
               UNION ALL
               SELECT customer_name, customer_street, customer_city, created_at FROM quotes)
           GROUP BY customer_name ORDER BY customer_name"""
    ).fetchall()

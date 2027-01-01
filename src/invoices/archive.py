"""Invoice archive: numbering, issuing, status changes and integrity checks.

Archived PDFs are write-once. They are created with exclusive mode, made read-only,
and their SHA-256 is stored so any later modification is detectable. An e-invoice archives its
XML the same way, as its own file next to its hybrid PDF (docs/EINVOICE-ISSUE.md).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import unicodedata
from dataclasses import asdict, dataclass
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path

from . import db, einvoice_out, pdfa
from .pdf import (
    SMALL_BUSINESS_NOTE,
    InvoiceData,
    LineItem,
    Sender,
    format_amount,
    format_date,
    LayoutOverflowError,
    reference_size,
    render_invoice,
)

NUMBER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,39}$")
SCHEME_RE = re.compile(r"^(\d{4})-(\d{3,})$")
MAX_AMOUNT = Decimal("10000000")
# Positions flow onto further pages, but an invoice with more than this is a different kind of
# document: a sanity bound on the form, not a layout limit.
MAX_ITEMS = 20


class ArchiveError(ValueError):
    pass


def parse_amount(raw: str) -> Decimal:
    """Accept '700', '700.00', '700,00', '1.234,56' and '1,234.56'."""
    s = raw.strip().replace("€", "").replace(" ", "")
    if not s:
        raise ArchiveError("Betrag fehlt.")
    if "," in s and "." in s:
        if s.rfind(",") > s.rfind("."):
            s = s.replace(".", "").replace(",", ".")
        else:
            s = s.replace(",", "")
    elif "," in s:
        s = s.replace(",", ".")
    try:
        value = Decimal(s)
    except InvalidOperation:
        raise ArchiveError(f"Ungültiger Betrag: {raw!r}") from None
    if not value.is_finite() or value <= 0 or value >= MAX_AMOUNT:
        raise ArchiveError("Betrag muss größer als 0 sein.")
    if value != value.quantize(Decimal("0.01")):
        raise ArchiveError("Betrag darf höchstens zwei Nachkommastellen haben.")
    return value.quantize(Decimal("0.01"))


def slugify(text: str, fallback: str = "Kunde") -> str:
    """'Nordlicht Werkstatt GmbH' -> 'Nordlicht-Werkstatt-GmbH', umlauts transliterated."""
    for a, b in (("ä", "ae"), ("ö", "oe"), ("ü", "ue"), ("Ä", "Ae"), ("Ö", "Oe"), ("Ü", "Ue"), ("ß", "ss")):
        text = text.replace(a, b)
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    slug = re.sub(r"[^A-Za-z0-9]+", "-", text).strip("-")
    return slug[:60].rstrip("-") or fallback


def pdf_filename(number: str, customer_name: str) -> str:
    return f"Rechnung_{number}_{slugify(customer_name)}.pdf"


def xml_rel_path(pdf_rel_path: str) -> str:
    """The archived XML of an e-invoice sits next to its PDF, same name, suffix .xml."""
    return str(Path(pdf_rel_path).with_suffix(".xml"))


def retain_until(issue_date: date, years: int) -> date:
    # The retention period starts at the end of the calendar year of issue.
    return date(issue_date.year + years, 12, 31)


def next_number(conn: sqlite3.Connection, year: int) -> str:
    highest = 0
    pattern = re.compile(rf"^{year}-(\d+)$")
    for (number,) in conn.execute(
        "SELECT number FROM invoices WHERE number LIKE ?", (f"{year}-%",)
    ):
        m = pattern.match(number)
        if m:
            highest = max(highest, int(m.group(1)))
    return f"{year}-{highest + 1:03d}"


def number_problem(conn: sqlite3.Connection, number: str, issue_date: date) -> str | None:
    """Why a new invoice number breaks the running sequence (GoBD Rz. 50), or None.

    A number fits if it follows `YYYY-NNN`, its year is the issue year, and it leaves no gap
    after the highest number issued so far. Filling an existing gap is allowed.
    """
    m = SCHEME_RE.match(number)
    if not m:
        return f"Rechnung {number} passt nicht zum Nummernschema JJJJ-NNN."
    if int(m.group(1)) != issue_date.year:
        return f"Rechnung {number} passt nicht zum Rechnungsdatum {format_date(issue_date)}."
    expected = next_number(conn, int(m.group(1)))
    if int(m.group(2)) > int(expected.split("-")[1]):
        return f"Rechnung {number} lässt eine Lücke im Nummernkreis {m.group(1)} (nächste Nummer: {expected})."
    return None


def number_gaps(conn: sqlite3.Connection) -> dict[str, dict]:
    """Gap analysis of the invoice numbers (GoBD Rz. 40 Lückenanalyse, Rz. 50).

    Returns only years with findings, newest first:
    {year: {"missing": [numbers], "irregular": [(number, problem)]}}.
    Gaps are found per number year between 1 and the highest issued number; cancelled invoices
    keep their number. Irregular numbers (outside `YYYY-NNN`, or a year other than the issue
    year) are listed under their issue year. Duplicates cannot exist (UNIQUE).
    """
    found: dict[str, dict] = {}

    def year(y: str) -> dict:
        return found.setdefault(y, {"missing": [], "irregular": []})

    used: dict[str, set[int]] = {}
    for row in conn.execute("SELECT number, issue_date FROM invoices ORDER BY issue_date, number"):
        issue_year = row["issue_date"][:4]
        m = SCHEME_RE.match(row["number"])
        if not m:
            year(issue_year)["irregular"].append((row["number"], "passt nicht zum Nummernschema JJJJ-NNN"))
            continue
        used.setdefault(m.group(1), set()).add(int(m.group(2)))
        if m.group(1) != issue_year:
            year(issue_year)["irregular"].append(
                (row["number"], f"passt nicht zum Rechnungsdatum {_de(row['issue_date'])}"))
    for y, numbers in used.items():
        missing = [f"{y}-{n:03d}" for n in range(1, max(numbers)) if n not in numbers]
        if missing:
            year(y)["missing"] = missing
    return dict(sorted(found.items(), reverse=True))


PAID_CANCEL_MESSAGE = (
    "Eine bezahlte Rechnung kann nicht einfach storniert werden: Der Zahlungseingang bliebe sonst "
    "nicht erhalten. Bitte unter „Stornieren“ eine Stornorechnung erstellen und die Erstattung dort "
    "erfassen. War die Zahlung irrtümlich erfasst, zuerst „Wieder auf offen setzen“."
)


def lost_receipt_findings(conn: sqlite3.Connection) -> list[str]:
    """Cancelled invoices that were paid right before being cancelled: until the guard in
    set_status, cancelling cleared the payment date, so the receipt is missing from the overview and
    the turnover monitor. A payment that was first set back to open is a correction, not a finding.
    Report only; nothing is changed."""
    messages = []
    # A cancellation document keeps the payment date of its original, so those are not affected.
    for inv in conn.execute(
            "SELECT id, number FROM invoices i WHERE kind = '' AND status = 'cancelled' AND paid_date IS NULL "
            "AND NOT EXISTS (SELECT 1 FROM invoices c WHERE c.cancels_invoice_id = i.id) ORDER BY number").fetchall():
        statuses = conn.execute(
            "SELECT action, detail FROM events WHERE invoice_id = ? AND action LIKE 'status:%' ORDER BY id",
            (inv["id"],)).fetchall()
        for before, after in zip(statuses, statuses[1:]):
            if before["action"] == "status:paid" and after["action"] == "status:cancelled":
                messages.append(f"Rechnung {inv['number']} wurde nach erfasster Zahlung storniert "
                                f"({before['detail']}). Der Zahlungseingang fehlt in der Übersicht und bei "
                                "der Umsatzgrenze; es gibt keine Stornorechnung.")
                break
    return messages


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
            n = int(number.split("-")[1])
            if previous is not None and n == previous + 1:
                ranges[-1][1] = number
            else:
                ranges.append([number, number])
            previous = n
        if ranges:
            gaps = ", ".join(a if a == b else f"{a} bis {b}" for a, b in ranges)
            messages.append(f"Nummernkreis {y}: Lücke bei {gaps}")
        messages += [f"Rechnung {number} {problem}" for number, problem in result["irregular"]]
    return messages


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def validate_number(conn: sqlite3.Connection, number: str) -> str:
    number = number.strip()
    if not NUMBER_RE.match(number):
        raise ArchiveError(
            "Rechnungsnummer darf nur Buchstaben, Ziffern, '-', '_' und '.' enthalten."
        )
    if conn.execute("SELECT 1 FROM invoices WHERE number = ?", (number,)).fetchone():
        raise ArchiveError(f"Rechnungsnummer {number} ist bereits vergeben.")
    # Identifiers stay unambiguous both ways: no invoice takes a quote number (quotes.py checks
    # the other direction). The table is missing on a database from before the quotes migration.
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'quotes'").fetchone() \
            and conn.execute("SELECT 1 FROM quotes WHERE number = ?", (number,)).fetchone():
        raise ArchiveError(f"{number} ist bereits eine Angebotsnummer.")
    return number


def _write_once(archive_dir: Path, rel_path: str, data: bytes) -> None:
    target = archive_dir / rel_path
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        f = target.open("xb")
    except FileExistsError:
        raise ArchiveError(f"Archivdatei existiert bereits: {rel_path}") from None
    try:
        with f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        target.chmod(0o444)
    except BaseException:
        # The file is ours (created just now by "xb"): a partial write must not block a retry.
        target.unlink(missing_ok=True)
        raise


ORPHANS_DIR = ".orphans"


def _move_orphans(conn: sqlite3.Connection, archive_dir: Path, rel_paths: list[str]) -> None:
    """Move aside files no invoice refers to that sit where a new invoice's files go. They are left
    by a crash between writing the files and the commit (the rollback cannot remove them). Each
    move goes to `archive/.orphans/<UTC time>_<path>` and is logged in the system log, in its own
    transaction, before the new invoice is written. A file a row refers to is never touched."""
    moved = []
    for rel in rel_paths:
        target = archive_dir / rel
        if not target.exists():
            continue
        if conn.execute("SELECT 1 FROM invoices WHERE pdf_path = ? OR xml_path = ?", (rel, rel)).fetchone():
            continue  # a real archived document: _write_once refuses to overwrite it
        stamp = db.now_iso()[:19].replace("-", "").replace(":", "")
        dest = archive_dir / ORPHANS_DIR / f"{stamp}Z_{rel.replace('/', '_')}"
        dest.parent.mkdir(parents=True, exist_ok=True)
        n = 1
        while dest.exists():
            dest = dest.with_name(f"{stamp}Z-{n}_{rel.replace('/', '_')}")
            n += 1
        target.rename(dest)
        moved.append(f"{rel} -> {dest.relative_to(archive_dir)} (sha256={sha256_file(dest)})")
    if moved:
        with conn:
            db.add_system_event(conn, "archive_orphan",
                                "Verwaiste Archivdatei ohne Rechnung verschoben: " + "; ".join(moved))


@dataclass(frozen=True)
class InvoiceInput:
    """Validated form input for a new invoice."""

    number: str
    issue_date: date
    service_from: date
    service_to: date | None
    payment_days: int
    customer_name: str
    customer_street: str
    customer_city: str
    items: tuple[LineItem, ...]
    number_reason: str = ""  # why a number outside the running sequence is used on purpose
    limit_reason: str = ""  # why a § 19 invoice is issued although the turnover limit check objects
    from_quote_id: int | None = None  # the accepted quote this invoice is created from
    einvoice: einvoice_out.Options | None = None  # opted in as e-invoice (docs/EINVOICE-ISSUE.md)

    @property
    def amount(self) -> Decimal:
        """The invoice total, the sum of its positions."""
        return sum((item.amount for item in self.items), Decimal(0))

    def to_invoice_data(self) -> InvoiceData:
        service = format_date(self.service_from)
        if self.service_to and self.service_to != self.service_from:
            service = f"{service} bis {format_date(self.service_to)}"
        return InvoiceData(
            number=self.number,
            issue_date=self.issue_date,
            service_date=service,
            due_date=self.issue_date + timedelta(days=self.payment_days),
            payment_days=self.payment_days,
            customer_name=self.customer_name,
            customer_street=self.customer_street,
            customer_city=self.customer_city,
            items=self.items,
        )


def items_title(items: tuple[LineItem, ...]) -> str:
    """The `title` column of the invoice row: the position title, several joined. The positions
    themselves stay in payload_json and on the PDF; this column is for lists and the search."""
    text = "; ".join(item.title for item in items)
    return text if len(text) <= 200 else text[:199].rstrip() + "…"


def items_description(items: tuple[LineItem, ...]) -> str:
    """The `description` column: the description of a single position, or all positions with their
    amounts, so the record stays readable without parsing payload_json."""
    if len(items) == 1:
        return items[0].description
    lines = []
    for number, item in enumerate(items, start=1):
        lines.append(f"{number}. {item.title} – {format_amount(item.amount)}")
        lines += [f"   {line}" for line in item.description.split("\n") if item.description]
    return "\n".join(lines)


def payload_items(row) -> list[dict]:
    """The positions as recorded in payload_json, each with its amount in cents for display.
    Empty for imported invoices and for invoices created before an invoice could have more than
    one position."""
    try:
        payload = json.loads(row["payload_json"] or "{}")
    except (TypeError, ValueError):
        return []
    items = []
    for item in payload.get("invoice", {}).get("items") or []:
        if not isinstance(item, dict):
            continue
        try:
            cents = int(Decimal(str(item.get("amount", "0"))) * 100)
        except InvalidOperation:
            cents = 0
        items.append({**item, "amount_cents": cents})
    return items


def payload_einvoice(row) -> dict:
    """The e-invoice data recorded in payload_json, empty for every other invoice."""
    try:
        data = json.loads(row["payload_json"] or "{}").get("einvoice")
    except (TypeError, ValueError, AttributeError):
        return {}
    return data if isinstance(data, dict) else {}


# Characters XML 1.0 cannot carry and no printed text needs. Vertical tab and form feed (Word pastes
# a soft line break as \x0b) become line breaks; tab, LF and CR stay. Everything the form records
# ends up in the immutable payload_json and, for an e-invoice, in its XML.
_SOFT_BREAKS = str.maketrans({"\x0b": "\n", "\x0c": "\n", "\u2028": "\n", "\u2029": "\n"})


def control_free(value: str, label: str) -> str:
    """Line endings unified, soft breaks made line breaks, other control characters refused."""
    value = value.replace("\r\n", "\n").replace("\r", "\n").translate(_SOFT_BREAKS)
    if einvoice_out.INVALID_XML_CHARS.search(value):
        raise ArchiveError(f"{label} enthält unzulässige Steuerzeichen (z. B. aus einer kopierten Vorlage). "
                           "Bitte den Text neu eingeben.")
    return value


def _clean(value: str | None, label: str, max_len: int, required: bool = True) -> str:
    value = control_free(value or "", label).strip()
    if required and not value:
        raise ArchiveError(f"{label} fehlt.")
    if len(value) > max_len:
        raise ArchiveError(f"{label} ist zu lang (max. {max_len} Zeichen).")
    if label != "Beschreibung" and "\n" in value:
        value = " ".join(value.split())
    return value


def parse_date(value: str | None, label: str, required: bool = True) -> date | None:
    value = (value or "").strip()
    if not value:
        if required:
            raise ArchiveError(f"{label} fehlt.")
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise ArchiveError(f"{label} ist kein gültiges Datum.") from None


def form_list(form, name: str) -> list[str]:
    """All values of a repeated form field, also from a plain dict (tests, CLI)."""
    if hasattr(form, "getlist"):
        return form.getlist(name)
    value = form.get(name)
    if value is None:
        return []
    return list(value) if isinstance(value, (list, tuple)) else [value]


def parse_items(form, document: str = "Rechnung") -> tuple[LineItem, ...]:
    """The positions from the repeated fields item_title, item_description and item_amount.
    At least one is needed; rows left completely empty are ignored, so an added row may stay blank.
    `document` names the document in the messages (quotes use the same positions)."""
    titles = form_list(form, "item_title")
    descriptions = form_list(form, "item_description")
    amounts = form_list(form, "item_amount")
    rows = max(len(titles), len(descriptions), len(amounts))
    if rows > MAX_ITEMS:
        raise ArchiveError(f"Mehr als {MAX_ITEMS} Positionen passen nicht auf "
                           f"{'ein Angebot' if document == 'Angebot' else 'eine Rechnung'}.")
    items = []
    for i in range(rows):
        title = titles[i] if i < len(titles) else ""
        description = descriptions[i] if i < len(descriptions) else ""
        amount = amounts[i] if i < len(amounts) else ""
        if not (title.strip() or description.strip() or amount.strip()):
            continue
        # With a single position the messages stay as they are; with several they name the row.
        prefix = "" if rows == 1 else f"Position {i + 1}: "
        try:
            items.append(LineItem(
                title=_clean(title, "Leistungstitel", 200),
                description=_clean(description, "Beschreibung", 1000, required=False),
                amount=parse_amount(amount),
            ))
        except ArchiveError as e:
            raise ArchiveError(f"{prefix}{e}") from None
    if not items:
        raise ArchiveError(f"{'Das Angebot' if document == 'Angebot' else 'Die Rechnung'} braucht mindestens eine Position.")
    return tuple(items)


def parse_invoice_form(form) -> InvoiceInput:
    issue_date = parse_date(form.get("issue_date"), "Rechnungsdatum")
    service_from = parse_date(form.get("service_from"), "Leistungsdatum")
    service_to = parse_date(form.get("service_to"), "Leistungsdatum bis", required=False)
    if service_to and service_to < service_from:
        raise ArchiveError("Leistungszeitraum endet vor seinem Beginn.")
    try:
        payment_days = int(form.get("payment_days") or 14)
    except ValueError:
        raise ArchiveError("Zahlungsziel muss eine Zahl sein.") from None
    if not 0 <= payment_days <= 120:
        raise ArchiveError("Zahlungsziel muss zwischen 0 und 120 Tagen liegen.")
    customer_city = _clean(form.get("customer_city"), "PLZ und Ort", 80)
    try:
        einvoice = einvoice_out.parse_form(form, customer_city, service_from, service_to)
    except einvoice_out.EInvoiceError as e:
        raise ArchiveError(str(e)) from None
    if einvoice is not None:
        # The references are printed on the PDF too: measure them with its font now, so a value
        # that does not fit is refused here and not when the invoice is issued.
        for label, value in printed_references(asdict(einvoice)):
            try:
                reference_size(label, value)
            except LayoutOverflowError:
                raise ArchiveError(f"{label} passt nicht in eine Zeile der Rechnung; bitte kürzen "
                                   f"(je nach Zeichen passen etwa 45 bis 70).") from None
    return InvoiceInput(
        number=(form.get("number") or "").strip(),
        issue_date=issue_date,
        service_from=service_from,
        service_to=service_to,
        payment_days=payment_days,
        customer_name=_clean(form.get("customer_name"), "Kunde", 80),
        customer_street=_clean(form.get("customer_street"), "Straße", 80),
        customer_city=customer_city,
        items=parse_items(form),
        number_reason=_number_reason(form),
        limit_reason=_limit_reason(form),
        from_quote_id=_from_quote_id(form),
        einvoice=einvoice,
    )


def _from_quote_id(form) -> int | None:
    raw = (form.get("from_quote") or "").strip()
    if not raw:
        return None
    if not raw.isdigit():
        raise ArchiveError("Unbekanntes Angebot.")
    return int(raw)


def _limit_reason(form) -> str:
    if not form.get("limit_override"):
        return ""
    return _clean(form.get("limit_reason"), "Grund für die Rechnung trotz Umsatzgrenze", 300)


def _number_reason(form) -> str:
    if not form.get("number_override"):
        return ""
    return _clean(form.get("number_reason"), "Grund für die abweichende Nummer", 200)


def issue_invoice(
    conn: sqlite3.Connection,
    archive_dir: Path,
    inp: InvoiceInput,
    sender: Sender,
    retention_years: int,
    founding_year: int | None = None,
) -> int:
    """Render, archive and record a new invoice. Returns the invoice id."""
    from . import turnover

    from . import yearlock

    yearlock.check_new_invoice(conn, inp.issue_date)
    if inp.einvoice is not None:
        if not einvoice_out.ISSUING_ENABLED:
            raise ArchiveError("E-Rechnungen können noch nicht erzeugt werden.")
        try:
            einvoice_out.check_sender(sender, inp.einvoice.profile)
        except einvoice_out.EInvoiceError as e:
            raise ArchiveError(str(e)) from None
    number = validate_number(conn, inp.number)
    details = []
    problem = number_problem(conn, number, inp.issue_date)
    if problem:
        if not inp.number_reason:
            raise ArchiveError(f"{problem} Um sie trotzdem zu verwenden, „Abweichende Nummer bewusst "
                               "verwenden“ ankreuzen und einen Grund angeben.")
        details.append(f"Abweichende Nummer: {problem} Grund: {quote(inp.number_reason)}")
    limit = turnover.issue_problem(conn, founding_year, inp.issue_date, int(inp.amount * 100))
    if limit:
        if not inp.limit_reason:
            raise ArchiveError(f"{limit} Um die Rechnung trotzdem zu erstellen, „Trotz Umsatzgrenze erstellen“ "
                               "ankreuzen und einen Grund angeben.")
        details.append(f"Umsatzgrenze § 19 UStG: {limit} Grund: {quote(inp.limit_reason)}")
    source_quote = None
    if inp.from_quote_id is not None:
        from . import quotes

        problem = quotes.invoice_problem(conn, inp.from_quote_id)
        if problem:
            raise ArchiveError(problem)
        source_quote = conn.execute(
            "SELECT id, number, amount_cents, customer_name, customer_street, customer_city FROM quotes WHERE id = ?",
            (inp.from_quote_id,)).fetchone()
        if source_quote["customer_name"].strip() != inp.customer_name.strip():
            raise ArchiveError(f"Angebot {source_quote['number']} ist an „{source_quote['customer_name']}“ gerichtet, "
                               f"nicht an „{inp.customer_name}“. Eine Rechnung aus einem Angebot geht an denselben Kunden.")
        link = f"Aus Angebot {source_quote['number']}"
        quoted_address = (source_quote["customer_street"].strip(), source_quote["customer_city"].strip())
        invoiced_address = (inp.customer_street.strip(), inp.customer_city.strip())
        if quoted_address != invoiced_address:
            # Allowed (e.g. the customer moved), recorded like a differing total.
            link += (f", Anschrift im Angebot {quote(', '.join(filter(None, quoted_address)))}, "
                     f"Anschrift der Rechnung {quote(', '.join(filter(None, invoiced_address)))}")
        if source_quote["amount_cents"] != int(inp.amount * 100):
            # A plain fact, no reason required (Steuerberater question 13 in docs/GOBD.md).
            link += (f", Angebotssumme {format_amount(Decimal(source_quote['amount_cents']) / 100)}, "
                     f"Rechnungssumme {format_amount(inp.amount)}")
        details.insert(0, link)
    if inp.einvoice is not None and (warning := einvoice_out.leitweg_warning(inp.einvoice.leitweg_id)):
        details.append(f"{warning} Bewusst so verwendet.")
    detail = "; ".join(details)
    data = inp.to_invoice_data()
    references = printed_references(inp.einvoice.to_payload()) if inp.einvoice else ()
    pdf = render_invoice(data, sender, references=references)
    rel_path = f"{data.issue_date.year}/{pdf_filename(number, data.customer_name)}"
    payload = {
        "invoice": {
            **{k: str(v) for k, v in asdict(data).items() if k != "items"},
            "amount": str(data.amount),
            "items": [{"title": i.title, "description": i.description, "amount": str(i.amount)}
                      for i in data.items],
        },
        "sender": asdict(sender),
        # Fixed texts printed on this PDF; they change over time (e.g. the § 19 note in 2026).
        "texts": {"small_business_note": SMALL_BUSINESS_NOTE},
    }
    xml = None
    if inp.einvoice is not None:
        payload["einvoice"] = inp.einvoice.to_payload()
        xml, pdf = _einvoice_documents(payload, pdf)
    return _record(
        conn,
        archive_dir,
        rel_path,
        pdf,
        source="generated",
        xml=xml,
        row={
            "number": number,
            "issue_date": data.issue_date.isoformat(),
            "service_date": data.service_date,
            "due_date": data.due_date.isoformat(),
            "customer_name": data.customer_name,
            "customer_street": data.customer_street,
            "customer_city": data.customer_city,
            "title": items_title(data.items),
            "description": items_description(data.items),
            "amount_cents": int(data.amount * 100),
            "payload_json": json.dumps(payload, ensure_ascii=False, sort_keys=True),
            "retain_until": retain_until(data.issue_date, retention_years).isoformat(),
            **({"from_quote_id": source_quote["id"]} if source_quote else {}),
            **({"einvoice": inp.einvoice.profile} if inp.einvoice else {}),
        },
        detail=detail,
        before_commit=(lambda invoice_id: db.add_quote_event(
            conn, source_quote["id"], "invoiced", f"Rechnung {number}")) if source_quote else None,
    )


def printed_references(einvoice: dict) -> tuple[tuple[str, str], ...]:
    """The buyer's references of an e-invoice (BT-10, BT-13) as rows for the PDF, so the readable
    half of the hybrid carries the same references as its XML."""
    rows = []
    if einvoice.get("leitweg_id"):
        rows.append(("Leitweg-ID", einvoice["leitweg_id"]))
    if einvoice.get("order_reference"):
        rows.append(("Ihre Bestellnummer / Referenz", einvoice["order_reference"]))
    return tuple(rows)


def _einvoice_documents(payload: dict, pdf: bytes) -> tuple[bytes, bytes]:
    """The XML of an e-invoice from its payload and the rendered PDF made a hybrid with it. The
    XML is built from the payload as it will be recorded, so `einvoice_out.from_payload` of the
    stored row gives the same bytes; that rebuild is only a check, the archive keeps these bytes."""
    try:
        xml = einvoice_out.from_payload(json.loads(json.dumps(payload, ensure_ascii=False, sort_keys=True)))
        return xml, pdfa.make_hybrid(pdf, xml, payload["einvoice"]["profile"])
    except einvoice_out.EInvoiceError as e:
        raise ArchiveError(str(e)) from None


def _record(conn, archive_dir: Path, rel_path: str, pdf: bytes, source: str, row: dict,
            detail: str = "", before_commit=None, xml: bytes | None = None) -> int:
    """Insert the row, log it, write the PDF (and the XML of an e-invoice) once and commit, all or
    nothing. `before_commit(id)` runs inside the same transaction (a cancellation updates its
    original there)."""
    now = db.now_iso()
    row = {
        **row,
        "source": source,
        "pdf_path": rel_path,
        "pdf_sha256": sha256_bytes(pdf),
        "pdf_size": len(pdf),
        "created_at": now,
        "updated_at": now,
    }
    files = [(rel_path, pdf)]
    if xml is not None:
        row.update(xml_path=xml_rel_path(rel_path), xml_sha256=sha256_bytes(xml), xml_size=len(xml))
        files.append((row["xml_path"], xml))
    cols = ", ".join(row)
    marks = ", ".join("?" for _ in row)
    _move_orphans(conn, archive_dir, [path for path, _content in files])
    written = []
    try:
        cur = conn.execute(f"INSERT INTO invoices ({cols}) VALUES ({marks})", tuple(row.values()))
        invoice_id = cur.lastrowid
        hashes = [f"sha256={row['pdf_sha256']}"] + ([f"xml_sha256={row['xml_sha256']}"] if xml is not None else [])
        db.add_event(conn, invoice_id, "created" if source == "generated" else "imported",
                     "; ".join(filter(None, [*hashes, detail])))
        if before_commit:
            before_commit(invoice_id)
        for path, content in files:
            _write_once(archive_dir, path, content)
            written.append(path)
        conn.commit()
    except BaseException as e:
        conn.rollback()
        for path in written:
            (archive_dir / path).unlink(missing_ok=True)
        if isinstance(e, sqlite3.IntegrityError):
            raise ArchiveError(f"Rechnung konnte nicht gespeichert werden: {e}") from None
        raise
    return invoice_id


STATUS_NAMES = {"open": "Offen", "paid": "Bezahlt", "cancelled": "Storniert"}
CANCELLATION = "cancellation"
# On a cancellation document the status describes the refund (docs/CANCELLATION.md).
REFUND_STATUS_NAMES = {"cancelled": "Keine Erstattung", "open": "Erstattung offen", "paid": "Erstattet"}


def status_label(kind: str, status: str) -> str:
    return (REFUND_STATUS_NAMES if kind == CANCELLATION else STATUS_NAMES)[status]
# GoBD Rz. 79. '' = unknown (recorded before the payment method existed).
PAYMENT_METHODS = {"bank": "Überweisung/Karte", "cash": "Bar", "private": "Privat bezahlt (Einlage)"}


def payment_label(method: str | None) -> str:
    return PAYMENT_METHODS.get(method or "", "–")


def quote(text: str) -> str:
    return f"„{text}“" if text else "–"


def set_status(conn: sqlite3.Connection, invoice_id: int, status: str,
               paid_date: date | None = None, note: str = "", payment_method: str = "") -> None:
    """Change the payment status. The event records old and new values (GoBD Rz. 58).
    Payment date and method belong to the payment: they are cleared when it is undone."""
    if status not in STATUS_NAMES:
        raise ArchiveError("Unbekannter Status.")
    if status == "paid" and paid_date is None:
        raise ArchiveError("Zahlungsdatum fehlt.")
    # Money received on a private account is still a bank receipt; "private" only fits expenses.
    if status == "paid" and payment_method not in ("bank", "cash"):
        raise ArchiveError("Zahlungsart fehlt.")
    note = note.replace("\r\n", "\n").strip()
    if len(note) > 500:
        raise ArchiveError("Grund ist zu lang (max. 500 Zeichen).")
    if status == "cancelled" and not note:
        raise ArchiveError("Grund für die Stornierung fehlt.")
    new_paid = paid_date.isoformat() if status == "paid" else None
    new_method = payment_method if status == "paid" else ""
    with conn:
        row = conn.execute("SELECT * FROM invoices WHERE id = ?", (invoice_id,)).fetchone()
        if row is None:
            raise ArchiveError("Rechnung nicht gefunden.")
        if row["kind"] == CANCELLATION:
            # The status of a cancellation document is its refund: due -> refunded and back.
            if row["status"] == "cancelled" or status == "cancelled":
                raise ArchiveError("Bei dieser Stornorechnung gibt es keine Erstattung zu erfassen.")
        else:
            cancelled_by = conn.execute("SELECT number FROM invoices WHERE cancels_invoice_id = ?",
                                        (invoice_id,)).fetchone()
            if cancelled_by:
                raise ArchiveError(f"Die Rechnung ist durch die Stornorechnung {cancelled_by['number']} storniert; "
                                   "ihr Status kann nicht mehr geändert werden.")
            if row["status"] == "paid" and status == "cancelled":
                # Cancelling would clear paid_date and erase a real receipt from the cash overview and
                # the § 19 turnover monitor, even for a past year. A receipt is undone by a refund.
                raise ArchiveError(PAID_CANCEL_MESSAGE)
            quote_id = row["from_quote_id"] if "from_quote_id" in row.keys() else None
            if quote_id is not None and row["status"] == "cancelled" and status != "cancelled":
                # Reopening would leave two counting invoices for one quote (quotes.invoice_problem).
                other = conn.execute(
                    "SELECT number FROM invoices WHERE from_quote_id = ? AND id != ? AND status != 'cancelled'",
                    (quote_id, invoice_id)).fetchone()
                if other:
                    raise ArchiveError(f"Aus demselben Angebot ist bereits die Rechnung {other['number']} "
                                       "entstanden; diese Rechnung bleibt storniert.")
        from . import yearlock

        yearlock.check_invoice_payment(conn, row, {"status": status, "paid_date": new_paid,
                                                   "payment_method": new_method})
        conn.execute("UPDATE invoices SET status = ?, paid_date = ?, payment_method = ?, updated_at = ? "
                     "WHERE id = ?", (status, new_paid, new_method, db.now_iso(), invoice_id))
        label = "Erstattung" if row["kind"] == CANCELLATION else "Status"
        changes = [f"{label}: {status_label(row['kind'], row['status'])} → {status_label(row['kind'], status)}"]
        if row["paid_date"] != new_paid:
            changes.append(f"Bezahlt am: {_de(row['paid_date'])} → {_de(new_paid)}")
        if row["payment_method"] != new_method:
            changes.append(f"Zahlungsart: {payment_label(row['payment_method'])} → {payment_label(new_method)}")
        if note:
            changes.append(f"Grund: {quote(note)}")
        db.add_event(conn, invoice_id, f"status:{status}", "; ".join(changes))


def _de(iso: str | None) -> str:
    return format_date(date.fromisoformat(iso)) if iso else "–"


def set_notes(conn: sqlite3.Connection, invoice_id: int, notes: str) -> None:
    notes = notes.replace("\r\n", "\n").strip()
    if len(notes) > 2000:
        raise ArchiveError("Notiz ist zu lang (max. 2000 Zeichen).")
    with conn:
        row = conn.execute("SELECT notes FROM invoices WHERE id = ?", (invoice_id,)).fetchone()
        if row is None:
            raise ArchiveError("Rechnung nicht gefunden.")
        if row["notes"] == notes:
            return
        conn.execute("UPDATE invoices SET notes = ?, updated_at = ? WHERE id = ?",
                     (notes, db.now_iso(), invoice_id))
        db.add_event(conn, invoice_id, "notes", f"Notiz: {quote(row['notes'])} → {quote(notes)}")


def verify_file(path: Path, sha256: str, missing: str = "PDF fehlt") -> str | None:
    """Return None if the file matches its recorded hash, else a problem description."""
    if not path.is_file():
        return missing
    if sha256_file(path) != sha256:
        return "Prüfsumme stimmt nicht"
    return None


def verify_invoice(archive_dir: Path, row) -> str | None:
    """Return None if the archived PDF, and the XML of an e-invoice, match their recorded hashes,
    else a problem description."""
    problem = verify_file(archive_dir / row["pdf_path"], row["pdf_sha256"])
    xml_path = row["xml_path"] if "xml_path" in row.keys() else None
    if problem is None and xml_path:
        problem = verify_file(archive_dir / xml_path, row["xml_sha256"], missing="XML fehlt")
        if problem:
            problem = f"E-Rechnung (XML): {problem}"
    if problem is None and xml_path:
        # Defence in depth: the XML in the hybrid PDF must be the archived XML, byte for byte.
        try:
            attached = pdfa.attached_xml((archive_dir / row["pdf_path"]).read_bytes())
        except einvoice_out.EInvoiceError as e:
            return f"E-Rechnung: {e}"
        if attached is None or attached[1] != (archive_dir / xml_path).read_bytes():
            problem = "E-Rechnung: die in der PDF eingebettete XML stimmt nicht mit der archivierten XML überein"
    return problem


def verify_all(conn: sqlite3.Connection, archive_dir: Path) -> list[tuple[str, str]]:
    problems = []
    for row in conn.execute("SELECT * FROM invoices ORDER BY number"):
        problem = verify_invoice(archive_dir, row)
        if problem:
            problems.append((row["number"], problem))
    return problems


def cancel_unsent(conn: sqlite3.Connection, invoice_id: int, reason: str) -> None:
    """Cancel an invoice that never reached the customer: status and reason, no document. Only for
    unpaid invoices; a paid invoice has reached the customer by definition."""
    reason = control_free(reason, "Grund").strip()
    if not reason:
        raise ArchiveError("Grund für die Stornierung fehlt.")
    row = conn.execute("SELECT kind, status FROM invoices WHERE id = ?", (invoice_id,)).fetchone()
    if row is None:
        raise ArchiveError("Rechnung nicht gefunden.")
    if row["kind"] == CANCELLATION or row["status"] != "open":
        raise ArchiveError("Ohne Stornorechnung kann nur eine offene, nicht versandte Rechnung storniert werden.")
    set_status(conn, invoice_id, "cancelled", note=f"Nicht versandt. {reason}"[:500])


def cancel_invoice(
    conn: sqlite3.Connection,
    archive_dir: Path,
    invoice_id: int,
    reason: str,
    sender: Sender,
    retention_years: int,
    issue_date: date | None = None,
) -> int:
    """Create the Stornorechnung for an invoice the customer received (docs/CANCELLATION.md).
    Next number of the same sequence, negative amount, archived like an invoice. The original
    becomes cancelled but keeps its payment; a paid original leaves a refund due on the new row.
    Both rows and both events are committed together. Returns the id of the cancellation."""
    from .pdf import Cancellation

    issue_date = issue_date or date.today()
    reason = control_free(reason, "Grund").strip()
    if not reason:
        raise ArchiveError("Grund für die Stornierung fehlt.")
    if len(reason) > 500:
        raise ArchiveError("Grund ist zu lang (max. 500 Zeichen).")
    orig = conn.execute("SELECT * FROM invoices WHERE id = ?", (invoice_id,)).fetchone()
    if orig is None:
        raise ArchiveError("Rechnung nicht gefunden.")
    if orig["kind"] == CANCELLATION:
        raise ArchiveError("Eine Stornorechnung kann nicht storniert werden.")
    existing = conn.execute("SELECT number FROM invoices WHERE cancels_invoice_id = ?", (invoice_id,)).fetchone()
    if existing:
        raise ArchiveError(f"Die Rechnung ist bereits durch die Stornorechnung {existing['number']} storniert.")
    original_date = date.fromisoformat(orig["issue_date"])
    if issue_date < original_date:
        raise ArchiveError("Die Stornorechnung kann nicht vor der Rechnung datiert sein.")
    from . import yearlock

    # A locked original may be cancelled: its receipt stays in its year, the Stornorechnung and any
    # refund belong to the open year it is dated in (yearlock.py).
    yearlock.check_new_invoice(conn, issue_date, "Stornorechnung")

    refund = orig["status"] == "paid"
    number = next_number(conn, issue_date.year)
    note = _printed_note(orig)
    data = InvoiceData(
        number=number, issue_date=issue_date, service_date=orig["service_date"], due_date=issue_date,
        payment_days=0, customer_name=orig["customer_name"], customer_street=orig["customer_street"],
        customer_city=orig["customer_city"],
        items=(LineItem(title=f"Storno: {orig['title']}", description="",
                        amount=(-Decimal(orig["amount_cents"]) / 100).quantize(Decimal("0.01"))),),
    )
    info = Cancellation(original_number=orig["number"], original_date=original_date, refund=refund,
                        small_business_note=note)
    rel_path = f"{issue_date.year}/Stornorechnung_{number}_{slugify(orig['customer_name'])}.pdf"
    payload = {
        "invoice": {
            **{k: str(v) for k, v in asdict(data).items() if k != "items"},
            "amount": str(data.amount),
            "items": [{"title": i.title, "description": i.description, "amount": str(i.amount)}
                      for i in data.items],
        },
        "sender": asdict(sender),
        "texts": {"small_business_note": note, "reference": info.reference},
        "cancels": {"id": orig["id"], "number": orig["number"], "issue_date": orig["issue_date"],
                    "amount_cents": orig["amount_cents"]},
        "reason": reason,
    }
    original_einvoice = json.loads(orig["payload_json"] or "{}").get("einvoice")
    if original_einvoice and orig["einvoice"]:
        # The Stornorechnung of an e-invoice is one too, of the same profile and to the same buyer
        # (docs/EINVOICE-ISSUE.md): type 384 with a reference to the original.
        if not einvoice_out.ISSUING_ENABLED:
            raise ArchiveError("Die Rechnung ist eine E-Rechnung, ihre Stornorechnung muss auch eine sein. "
                               "Das Erzeugen von E-Rechnungen ist derzeit ausgeschaltet "
                               "(einvoice_out.ISSUING_ENABLED); die Stornorechnung kann erstellt werden, "
                               "sobald es nach Behebung des Fehlers wieder eingeschaltet ist.")
        payload["einvoice"] = {**original_einvoice, "refund": refund}
        try:
            einvoice_out.check_sender(sender, orig["einvoice"])
        except einvoice_out.EInvoiceError as e:
            raise ArchiveError(str(e)) from None
    references = printed_references(payload["einvoice"]) if "einvoice" in payload else ()
    pdf = render_invoice(data, sender, cancellation=info, references=references)
    xml = None
    if "einvoice" in payload:
        xml, pdf = _einvoice_documents(payload, pdf)

    def update_original(cancellation_id: int) -> None:
        conn.execute("UPDATE invoices SET status = 'cancelled', updated_at = ? WHERE id = ?",
                     (db.now_iso(), orig["id"]))
        db.add_event(conn, orig["id"], "status:cancelled",
                     f"Status: {STATUS_NAMES[orig['status']]} → Storniert; Stornorechnung {number}; "
                     f"Grund: {quote(reason)}")

    return _record(
        conn, archive_dir, rel_path, pdf, source="generated", xml=xml,
        row={
            "number": number,
            "issue_date": issue_date.isoformat(),
            "service_date": orig["service_date"],
            "due_date": None,
            "customer_name": orig["customer_name"],
            "customer_street": orig["customer_street"],
            "customer_city": orig["customer_city"],
            "title": items_title(data.items),
            "description": info.reference,
            "amount_cents": -orig["amount_cents"],
            "status": "open" if refund else "cancelled",
            "payload_json": json.dumps(payload, ensure_ascii=False, sort_keys=True),
            "retain_until": retain_until(issue_date, retention_years).isoformat(),
            "kind": CANCELLATION,
            "cancels_invoice_id": orig["id"],
            **({"einvoice": orig["einvoice"]} if "einvoice" in payload else {}),
        },
        detail=f"{info.reference}; Grund: {quote(reason)}",
        before_commit=update_original,
    )


def _printed_note(orig) -> str:
    """The § 19 note as printed on the original, so both documents agree."""
    from .pdf import OLD_SMALL_BUSINESS_NOTE

    texts = json.loads(orig["payload_json"] or "{}").get("texts") or {}
    if texts.get("small_business_note"):
        return texts["small_business_note"]
    # Created before the note was recorded: generated invoices carried the old sentence. For
    # imported invoices the original PDF is unknown here, so the current wording is used.
    return OLD_SMALL_BUSINESS_NOTE if orig["source"] == "generated" else SMALL_BUSINESS_NOTE


def cancellation_links(conn: sqlite3.Connection, invoice_id: int) -> dict:
    """Both directions: the document cancelling this invoice, or the invoice this one cancels."""
    row = conn.execute("SELECT kind, cancels_invoice_id FROM invoices WHERE id = ?", (invoice_id,)).fetchone()
    if row is None:
        return {}
    if row["kind"] == CANCELLATION:
        orig = conn.execute("SELECT id, number, issue_date FROM invoices WHERE id = ?",
                            (row["cancels_invoice_id"],)).fetchone()
        return {"cancels": orig}
    doc = conn.execute("SELECT id, number, status FROM invoices WHERE cancels_invoice_id = ?", (invoice_id,)).fetchone()
    return {"cancelled_by": doc}

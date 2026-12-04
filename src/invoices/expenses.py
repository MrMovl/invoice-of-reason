"""Expenses: received invoices and receipts, uploaded as PDF, image or e-invoice XML.

The uploaded document is archived like an issued invoice: exclusive create, read-only,
SHA-256 recorded, never deleted. Its booking data (vendor, date, amount, ...) starts as a
suggestion read from the e-invoice XML (plain or embedded in a ZUGFeRD PDF) or else from the PDF
text layer, and stays correctable; every change is logged.
"""

from __future__ import annotations

import json
import re
import sqlite3
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

from . import db, einvoice, extract, yearlock
from .archive import (
    PAYMENT_METHODS,
    ArchiveError,
    payment_label,
    quote,
    _clean,
    _write_once,
    parse_amount,
    parse_date,
    retain_until,
    sha256_bytes,
    slugify,
    verify_file,
)
from .pdf import format_amount, format_date

MAX_FILE_SIZE = 20 * 1024 * 1024
DOC_TYPES = {
    "pdf": (b"%PDF-", "application/pdf"),
    "jpg": (b"\xff\xd8\xff", "image/jpeg"),
    "png": (b"\x89PNG\r\n\x1a\n", "image/png"),
    "xml": (None, "application/xml"),  # detected by parsing, see detect_type
}
STATUSES = ("paid", "open", "void")
STATUS_NAMES = {"paid": "Bezahlt", "open": "Offen", "void": "Verworfen"}
REVIEW_DAYS = 10  # GoBD Rz. 47: unbare Geschäftsvorfälle within ten days
FIELD_LABELS = {
    "vendor": "Lieferant",
    "invoice_number": "Rechnungsnummer",
    "expense_date": "Rechnungsdatum",
    "amount_cents": "Betrag",
    "category": "Kategorie",
    "status": "Status",
    "paid_date": "Bezahlt am",
    "payment_method": "Zahlungsart",
    "reverse_charge": "Steuerschuldnerschaft § 13b UStG",
    "treatment": "Anlagegut (AfA)",
    "business_percent": "Betrieblicher Anteil",
    "notes": "Notiz",
}
ASSET = "asset"
# Geringwertige Wirtschaftsgüter: up to 800 € net they may be deducted at once (§ 6 Abs. 2 Satz 1
# EStG, applied in the EÜR via § 4 Abs. 3 Satz 3 EStG); above that, depreciable assets are
# depreciated and listed in an asset register (§ 4 Abs. 3 Satz 5 EStG). The limit is tested against
# the net price even without input VAT deduction, but the tool only knows gross amounts: the review
# hint uses the gross amount, which is never below the net price, so no case is missed.
GWG_LIMIT_NET_CENTS = 80_000
FULL_BUSINESS_PERCENT = 100
REVERSE_CHARGE = "13b"
# § 13b Abs. 5 UStG: a Kleinunternehmer owes the VAT on these purchases (typically services from
# suppliers abroad, § 13b Abs. 1 UStG) and has to declare it. Standard rate § 12 Abs. 1 UStG;
# shown as an orientation value only, the correct rate depends on the supply.
REVERSE_CHARGE_ORIENTATION_RATE = Decimal("0.19")
# Wording on PDF invoices that points to reverse charge. Only a hint for the review, never set
# automatically.
REVERSE_CHARGE_TEXT = re.compile(
    r"reverse[\s-]*charge|steuerschuldnerschaft\s+des\s+leistungsempf|umkehr(?:ung)?\s+der\s+steuerschuld"
    r"|art(?:icle|\.|ikel)?\s*196\b",
    re.IGNORECASE,
)
# A line that states VAT, e.g. "VAT - Germany (19% on €18.00) €3.42", "Umsatzsteuer 19 % 1,90 €",
# "MwSt. 7 % 0,70". The identification number is not a VAT line.
VAT_LINE = re.compile(r"\b(?:ust|u\.?\s?st|mwst|umsatzsteuer|vat|tax|sales\s+tax)\b(?!\s*-?\s*id)", re.IGNORECASE)
PERCENT = re.compile(r"(\d{1,2}(?:[.,]\d{1,2})?)\s*%")
MONEY = re.compile(r"(?<![\d.,])(\d{1,3}(?:[.\u00a0']\d{3})*|\d+)(?:[.,](\d{2}))?(?![\d.,%])")


class DuplicateError(ArchiveError):
    def __init__(self, expense_id: int):
        super().__init__(f"Dieser Beleg wurde bereits hochgeladen (Beleg {expense_id}).")
        self.expense_id = expense_id


class OwnInvoiceError(ArchiveError):
    """The upload is a PDF this tool archived as an issued invoice: income, not an expense."""

    def __init__(self, invoice_id: int, number: str):
        super().__init__(f"Diese Datei ist die eigene Ausgangsrechnung {number}, keine Ausgabe. "
                         "Nicht als Beleg hochgeladen.")
        self.invoice_id = invoice_id
        self.number = number


def detect_type(data: bytes) -> str:
    """By content, not by file name. XML counts only if it parses as an e-invoice."""
    for ext, (magic, _mime) in DOC_TYPES.items():
        if magic and data.startswith(magic):
            return ext
    if einvoice.looks_like_xml(data):
        einvoice.parse(data)
        return "xml"
    raise ArchiveError("Nur PDF, JPEG, PNG oder E-Rechnungen (XRechnung-XML) werden unterstützt.")


def mimetype(doc_type: str) -> str:
    return DOC_TYPES[doc_type][1]


def store_upload(
    conn: sqlite3.Connection,
    expenses_dir: Path,
    data: bytes,
    original_filename: str,
    retention_years: int,
    today: date | None = None,
) -> int:
    """Archive an uploaded document and record it with suggested booking data. Returns the id."""
    today = today or date.today()
    if not data:
        raise ArchiveError("Die Datei ist leer.")
    if len(data) > MAX_FILE_SIZE:
        raise ArchiveError("Datei zu groß (max. 20 MB pro Beleg).")
    doc_type = detect_type(data)
    sha = sha256_bytes(data)
    # An own invoice uploaded as an expense would count the income as a cost (invoice_import
    # checks the same two tables the other way round). Checked first, so a second upload of an own
    # invoice that slipped in before this check says what it is, not only "already uploaded".
    own = conn.execute("SELECT id, number FROM invoices WHERE pdf_sha256 = ?", (sha,)).fetchone()
    if own:
        raise OwnInvoiceError(own["id"], own["number"])
    existing = conn.execute("SELECT id FROM expenses WHERE doc_sha256 = ?", (sha,)).fetchone()
    if existing:
        raise DuplicateError(existing["id"])

    original_filename = original_filename.replace("\\", "/").rsplit("/", 1)[-1][:200]
    text = extract.pdf_text(data) if doc_type == "pdf" else ""
    text_layer = bool(text.strip())
    # Structured e-invoice data beats text heuristics; a ZUGFeRD PDF stays the archived document.
    invoice = einvoice.parse(data) if doc_type == "xml" else None
    if doc_type == "pdf":
        invoice = einvoice.from_pdf(data)
    if invoice:
        suggestion = invoice.suggestion()
        source = "xml" if doc_type == "xml" else "zugferd"
        text = text if text_layer else invoice.as_text()
        extra = {"credit_note": invoice.credit_note, "currency": invoice.currency}
    else:
        suggestion = extract.suggest(text)
        source = "text" if text_layer else "none"
        extra = {}
    vat = charged_vat(invoice, text)
    if vat:
        extra["vat_charged"] = vat
    hint = reverse_charge_hint(invoice, text)
    if hint:
        extra["reverse_charge_hint"] = hint
    in_euro = extra.get("currency") in (None, "", "EUR")  # other currencies are not prefilled
    stem = slugify(original_filename.rsplit(".", 1)[0], fallback="Beleg")
    rel_path = f"{today.year}/{today:%Y%m%d}_{stem}_{sha[:8]}.{doc_type}"
    now = db.now_iso()
    detail = f"sha256={sha}"
    row = {
        "vendor": suggestion.vendor[:120],
        "invoice_number": suggestion.invoice_number[:60],
        "expense_date": suggestion.expense_date.isoformat() if suggestion.expense_date else None,
        "amount_cents": int(suggestion.amount * 100)
        if in_euro and suggestion.amount and suggestion.amount < 10_000_000 else None,
        "doc_path": rel_path,
        "doc_sha256": sha,
        "doc_size": len(data),
        "doc_type": doc_type,
        "original_filename": original_filename,
        "doc_text": text,
        "suggestion_json": json.dumps({**suggestion.as_dict(), **extra, "source": source,
                                       "text_layer": text_layer},
                                      ensure_ascii=False, sort_keys=True),
        # Counted from the upload, which is never earlier than the document date.
        "retain_until": retain_until(today, retention_years).isoformat(),
        "created_at": now,
        "updated_at": now,
    }
    # A document is always archived. Dated in a locked year it would be booked there at once (an
    # upload is "paid" until reviewed), so it starts open and counts nowhere until its payment is
    # entered: in an open year it is booked there, in the locked year it is refused (yearlock.py).
    locked_year = yearlock.expense_booking_year({**row, "status": "paid"})
    if locked_year in yearlock.locked(conn):
        row["status"] = "open"
        detail += f"; Belegdatum im abgeschlossenen Jahr {locked_year}: als offen erfasst"
    cols = ", ".join(row)
    marks = ", ".join("?" for _ in row)
    written = False
    try:
        cur = conn.execute(f"INSERT INTO expenses ({cols}) VALUES ({marks})", tuple(row.values()))
        expense_id = cur.lastrowid
        db.add_expense_event(conn, expense_id, "uploaded", detail)
        _write_once(expenses_dir, rel_path, data)
        written = True
        conn.commit()
    except BaseException as e:
        conn.rollback()
        if written:
            (expenses_dir / rel_path).unlink(missing_ok=True)
        if isinstance(e, sqlite3.IntegrityError):
            raise ArchiveError(f"Beleg konnte nicht gespeichert werden: {e}") from None
        raise
    return expense_id


def near_duplicates(conn: sqlite3.Connection, row) -> list[dict]:
    """Other non-void expenses that look like the same document: same vendor and invoice number,
    or same amount and document date. Catches a re-downloaded PDF whose bytes differ, which the
    hash check cannot see. Only a warning: two real purchases can share an amount and a day."""
    if row["status"] == "void":
        return []
    found = {}
    if row["vendor"].strip() and row["invoice_number"].strip():
        for other in conn.execute(
            "SELECT id, vendor, invoice_number, expense_date, amount_cents FROM expenses"
            " WHERE id != ? AND status != 'void' AND lower(trim(vendor)) = lower(trim(?))"
            " AND lower(trim(invoice_number)) = lower(trim(?)) ORDER BY id",
            (row["id"], row["vendor"], row["invoice_number"]),
        ):
            found[other["id"]] = {**dict(other), "reason": "gleicher Lieferant und gleiche Rechnungsnummer"}
    if row["amount_cents"] and row["expense_date"]:
        for other in conn.execute(
            "SELECT id, vendor, invoice_number, expense_date, amount_cents FROM expenses"
            " WHERE id != ? AND status != 'void' AND amount_cents = ? AND expense_date = ? ORDER BY id",
            (row["id"], row["amount_cents"], row["expense_date"]),
        ):
            found.setdefault(other["id"], {**dict(other), "reason": "gleicher Betrag und gleiches Rechnungsdatum"})
    return [found[k] for k in sorted(found)]


def own_invoice_findings(conn: sqlite3.Connection) -> list[str]:
    """Non-void expenses whose document is an invoice issued by this tool (same SHA-256), e.g.
    uploaded before the upload refused them. Report only; the fix is to void them."""
    return [f"Beleg {r['id']} ist die eigene Ausgangsrechnung {r['number']} und zählt als Ausgabe. "
            "Bitte verwerfen."
            for r in conn.execute(
                "SELECT e.id, i.number FROM expenses e JOIN invoices i ON i.pdf_sha256 = e.doc_sha256"
                " WHERE e.status != 'void' ORDER BY e.id")]


def near_duplicate_sql(alias: str = "expenses") -> str:
    """SQL condition: the row `alias` is not void and has a near-duplicate (see near_duplicates)."""
    a = alias
    return (f"{a}.status != 'void' AND EXISTS (SELECT 1 FROM expenses o WHERE o.id != {a}.id"
            f" AND o.status != 'void' AND ((trim({a}.vendor) != '' AND trim({a}.invoice_number) != ''"
            f" AND lower(trim(o.vendor)) = lower(trim({a}.vendor))"
            f" AND lower(trim(o.invoice_number)) = lower(trim({a}.invoice_number)))"
            f" OR ({a}.amount_cents IS NOT NULL AND {a}.expense_date IS NOT NULL"
            f" AND o.amount_cents = {a}.amount_cents AND o.expense_date = {a}.expense_date)))")


def charged_vat(invoice: einvoice.EInvoice | None, text: str) -> str:
    """The VAT rate the document charges ("19 %"), or '' if it charges none.

    A supplier abroad may treat the sale as B2C and charge German VAT through the OSS scheme while
    still printing conditional boilerplate about reverse charge. Charged VAT settles it: then it is
    not a § 13b case, whatever the footer says."""
    if invoice:
        positive = [rate for rate in invoice.vat_rates if rate > 0]
        if invoice.tax_total and invoice.tax_total > 0 or ("S" in invoice.vat_categories and positive):
            return f"{_rate_text(max(positive))} %" if positive else "ausgewiesen"
    for line in (text or "").splitlines():
        if not VAT_LINE.search(line):
            continue
        rates = [Decimal(m.group(1).replace(",", ".")) for m in PERCENT.finditer(line)]
        amounts = [Decimal(f"{m.group(1).replace('.', '').replace(chr(160), '').replace(chr(39), '')}"
                           f".{m.group(2) or '00'}") for m in MONEY.finditer(PERCENT.sub(" ", line))]
        if any(rate > 0 for rate in rates) and any(amount > 0 for amount in amounts):
            return f"{_rate_text(max(rates))} %"
    return ""


def _rate_text(rate: Decimal) -> str:
    return f"{rate.normalize():f}".replace(".", ",")


def reverse_charge_hint(invoice: einvoice.EInvoice | None, text: str) -> str:
    """Why an upload may fall under § 13b UStG, or ''. A hint for the review only: the field is
    never set without a person deciding. Documents that charge VAT get no hint at all."""
    if charged_vat(invoice, text):
        return ""
    reasons = []
    if invoice and "AE" in invoice.vat_categories:
        reasons.append("E-Rechnung mit Steuerkategorie AE (Steuerschuldnerschaft des Leistungsempfängers)")
    if invoice and invoice.seller_country and invoice.seller_country != "DE":
        reasons.append(f"Rechnungssteller mit Sitz im Ausland ({invoice.seller_country})")
    match = REVERSE_CHARGE_TEXT.search(text or "")
    if match:
        reasons.append(f"Belegtext enthält „{' '.join(match.group(0).split())}“")
    return "; ".join(reasons)


def parse_expense_form(form) -> dict:
    """Validate the review form. A voided expense (wrong upload) needs no booking data, and the
    form leaves its payment data alone: voiding keeps it, see void_expense.
    The category is the minimum business assignment (GoBD Rz. 50); a paid expense needs its
    payment method (Rz. 79)."""
    status = form.get("status") or ""
    if status not in STATUSES:
        raise ArchiveError("Unbekannter Status.")
    required = status != "void"
    amount = (form.get("amount") or "").strip()
    paid_date = parse_date(form.get("paid_date"), "Zahlungsdatum", required=False)
    payment_method = form.get("payment_method") or ""
    if payment_method and payment_method not in PAYMENT_METHODS:
        raise ArchiveError("Unbekannte Zahlungsart.")
    values = {
        "vendor": _clean(form.get("vendor"), "Lieferant", 120, required=required),
        "invoice_number": _clean(form.get("invoice_number"), "Rechnungsnummer", 60, required=False),
        "expense_date": _iso(parse_date(form.get("expense_date"), "Rechnungsdatum", required=required)),
        "amount_cents": int(parse_amount(amount) * 100) if amount or required else None,
        "category": _clean(form.get("category"), "Kategorie", 60, required=required),
        "status": status,
        "paid_date": _iso(paid_date) if status == "paid" else None,
        "payment_method": _payment_method(status, payment_method),
        "reverse_charge": _reverse_charge(form.get("reverse_charge")),
        "treatment": _treatment(form.get("treatment")),
        "business_percent": _business_percent(form.get("business_percent")),  # None = 100 %
        "notes": _clean_notes(form.get("notes")),
    }
    if status == "void":
        del values["paid_date"], values["payment_method"]
    if values["status"] != "void" and values["business_percent"] is not None and not values["notes"]:
        # The Aufteilungsmaßstab belongs to the record, not only its result: a share has to be
        # explained to be verifiable (§ 4 Abs. 4 EStG, H 4.7 EStH; GoBD Rz. 50).
        raise ArchiveError("Bei einem betrieblichen Anteil unter 100 % gehört der Aufteilungsmaßstab "
                           "in die Notiz (wie der Anteil ermittelt wurde).")
    return values


def _business_percent(value: str | None) -> int | None:
    """The share of the amount that is a Betriebsausgabe (§ 4 Abs. 4 EStG), in whole percent.
    None for the normal case of 100 %: an expense is business unless something says otherwise,
    and a column that stays empty keeps the record hashes of older entries valid (db.canonical)."""
    text = (value or "").strip().removesuffix("%").strip().replace(",", ".")
    if not text:
        return None
    try:
        percent = Decimal(text)
    except ArithmeticError:
        raise ArchiveError("Betrieblicher Anteil ist keine Zahl.")
    if percent != percent.to_integral_value():
        raise ArchiveError("Betrieblicher Anteil muss eine ganze Zahl in Prozent sein.")
    if not 0 <= percent <= FULL_BUSINESS_PERCENT:
        raise ArchiveError("Betrieblicher Anteil muss zwischen 0 und 100 Prozent liegen.")
    return None if percent == FULL_BUSINESS_PERCENT else int(percent)


def business_percent(value: int | None) -> int:
    """The stored share as a number, with the empty column read as fully business."""
    return FULL_BUSINESS_PERCENT if value is None else value


def deductible_cents(amount_cents: int | None, percent: int | None) -> int:
    """The part of an expense that counts as a Betriebsausgabe, rounded to the cent."""
    if not amount_cents:
        return 0
    share = Decimal(amount_cents) * business_percent(percent) / 100
    return int(share.quantize(Decimal("1"), "ROUND_HALF_UP"))


def deductible_sql(column: str = "amount_cents") -> str:
    """The same calculation in SQL, per row: integer division after +50 rounds half up, which is
    exact because amounts are positive whole cents. An empty share is a full one."""
    return f"(({column} * COALESCE(business_percent, {FULL_BUSINESS_PERCENT}) + 50) / 100)"


def _treatment(value: str | None) -> str:
    if value in (None, ""):
        return ""
    if value != ASSET:
        raise ArchiveError("Unbekannte Behandlung der Ausgabe.")
    return value


def asset_hint(values) -> bool:
    """True when the amount may exceed the GWG limit and the expense is not marked as an asset.
    Non-blocking: the net price and whether it is a depreciable asset at all need a person."""
    return (values.get("status") != "void" and not values.get("treatment")
            and (values.get("amount_cents") or 0) > GWG_LIMIT_NET_CENTS)


def _reverse_charge(value: str | None) -> str:
    if value in (None, ""):
        return ""
    if value != REVERSE_CHARGE:
        raise ArchiveError("Unbekannter Wert für die Steuerschuldnerschaft.")
    return value


def _payment_method(status: str, method: str) -> str:
    if status != "paid":
        return ""
    if not method:
        raise ArchiveError("Zahlungsart fehlt.")
    return method


def review_overdue(row, today: date | None = None) -> bool:
    """True if an unreviewed expense was uploaded more than REVIEW_DAYS days ago (GoBD Rz. 47)."""
    if row["reviewed"] or row["status"] == "void":
        return False
    today = today or date.today()
    return date.fromisoformat(row["created_at"][:10]) < today - timedelta(days=REVIEW_DAYS)


def _clean_notes(value: str | None) -> str:
    notes = (value or "").replace("\r\n", "\n").strip()
    if len(notes) > 2000:
        raise ArchiveError("Notiz ist zu lang (max. 2000 Zeichen).")
    return notes


def _iso(d: date | None) -> str | None:
    return d.isoformat() if d else None


def _show(field: str, value) -> str:
    if field == "business_percent":
        return f"{business_percent(value)} %"
    if value in (None, ""):
        return "–"
    if field == "amount_cents":
        return format_amount(Decimal(value) / 100)
    if field in ("expense_date", "paid_date"):
        return format_date(date.fromisoformat(value))
    if field == "notes":
        return quote(value)
    if field == "payment_method":
        return payment_label(value)
    if field == "status":
        return STATUS_NAMES.get(value, value)
    if field in ("reverse_charge", "treatment"):
        return "ja"
    return str(value)


def update_expense(conn: sqlite3.Connection, expense_id: int, values: dict) -> None:
    """Store reviewed booking data, mark the expense as checked and log what changed."""
    row = conn.execute("SELECT * FROM expenses WHERE id = ?", (expense_id,)).fetchone()
    if row is None:
        raise ArchiveError("Beleg nicht gefunden.")
    if (values["status"] == "void") != (row["status"] == "void"):
        # A note written earlier must not pass as the reason (GoBD Rz. 64): voiding and its
        # reversal each take their own reason, see void_expense and unvoid_expense.
        raise ArchiveError("Verwerfen und Zurückholen nur über den Abschnitt „Verwerfen“, mit Grund.")
    yearlock.check_expense(conn, row, values)
    changes = [
        f"{FIELD_LABELS[k]}: {_show(k, row[k])} → {_show(k, v)}"
        for k, v in values.items() if row[k] != v
    ]
    with conn:
        sets = ", ".join(f"{k} = ?" for k in values)
        conn.execute(f"UPDATE expenses SET {sets}, reviewed = 1, updated_at = ? WHERE id = ?",
                     (*values.values(), db.now_iso(), expense_id))
        if changes or not row["reviewed"]:
            db.add_expense_event(conn, expense_id, "reviewed" if not row["reviewed"] else "updated",
                                 "; ".join(changes))


VOID_REASON_MAX = 500


def _append_note(notes: str, line: str) -> str:
    notes = f"{notes}\n{line}" if notes else line
    if len(notes) > 2000:
        raise ArchiveError("Notiz wäre zu lang (max. 2000 Zeichen). Notiz kürzen oder kürzeren Grund angeben.")
    return notes


def void_expense(conn: sqlite3.Connection, expense_id: int, reason: str, today: date | None = None) -> None:
    """Void a wrong upload (own invoice, private receipt, wrong file, duplicate). Nothing is
    deleted: the document stays archived and in the export, only the booking stops counting.
    The reason belongs to this step and is appended to the note; an older note does not count.
    Payment data stays: a voided expense may still have been paid, and erasing it would lose
    information (the mistake fixed for invoices in #21). The event records the status before, which
    unvoid_expense restores."""
    reason = _clean(reason, "Grund für das Verwerfen", VOID_REASON_MAX)
    row = conn.execute("SELECT * FROM expenses WHERE id = ?", (expense_id,)).fetchone()
    if row is None:
        raise ArchiveError("Beleg nicht gefunden.")
    if row["status"] == "void":
        raise ArchiveError("Beleg ist bereits verworfen.")
    yearlock.check_expense(conn, row, {"status": "void"})
    today = today or date.today()
    notes = _append_note(row["notes"], f"Verworfen am {format_date(today)}: {reason}")
    with conn:
        # The status check in the WHERE clause makes a concurrent second void a no-op, not a
        # second event.
        cur = conn.execute("UPDATE expenses SET status = 'void', notes = ?, updated_at = ?"
                           " WHERE id = ? AND status = ?",
                           (notes, db.now_iso(), expense_id, row["status"]))
        if cur.rowcount == 0:
            raise ArchiveError("Beleg wurde inzwischen geändert. Bitte neu laden.")
        db.add_expense_event(conn, expense_id, "voided",
                             f"Status: {_show('status', row['status'])} → Verworfen; Grund: {quote(reason)}")


VOIDED_FROM = re.compile(r"Status: (\S+) → Verworfen")


def _state_before_void(conn: sqlite3.Connection, expense_id: int) -> tuple[str | None, bool]:
    """Status and review state right before the last void, read from the log. Also finds voids
    from before the `voided` action, which were logged as `reviewed`/`updated` with the same text.
    Reviewed before the void means a `reviewed` event earlier than the voiding one."""
    names = {label: key for key, label in STATUS_NAMES.items()}
    for event in conn.execute("SELECT id, action, detail FROM expense_events WHERE expense_id = ?"
                              " ORDER BY id DESC", (expense_id,)):
        match = VOIDED_FROM.search(event["detail"])
        if match:
            reviewed = conn.execute(
                "SELECT 1 FROM expense_events WHERE expense_id = ? AND action = 'reviewed' AND id < ?",
                (expense_id, event["id"])).fetchone() is not None
            return names.get(match.group(1)), reviewed
    return None, False


def unvoid_expense(conn: sqlite3.Connection, expense_id: int, reason: str, today: date | None = None) -> str:
    """Take back a void that was a mistake, again with its own reason. The status from before
    the void comes back (from the log; if none is found: paid with a stored payment method, else
    open). An expense that was unreviewed before the void, or whose booking data is incomplete,
    needs a review again. Returns the new status."""
    reason = _clean(reason, "Grund für das Zurückholen", VOID_REASON_MAX)
    row = conn.execute("SELECT * FROM expenses WHERE id = ?", (expense_id,)).fetchone()
    if row is None:
        raise ArchiveError("Beleg nicht gefunden.")
    if row["status"] != "void":
        raise ArchiveError("Beleg ist nicht verworfen.")
    today = today or date.today()
    before, was_reviewed = _state_before_void(conn, expense_id)
    status = before if before in ("paid", "open") else ("paid" if row["payment_method"] else "open")
    complete = all(row[k] for k in ("vendor", "expense_date", "amount_cents", "category")) \
        and (status != "paid" or bool(row["payment_method"]))
    reviewed = was_reviewed and complete
    yearlock.check_expense(conn, row, {"status": status})
    notes = _append_note(row["notes"], f"Verwerfen aufgehoben am {format_date(today)}: {reason}")
    with conn:
        cur = conn.execute("UPDATE expenses SET status = ?, notes = ?, reviewed = ?, updated_at = ?"
                           " WHERE id = ? AND status = 'void'",
                           (status, notes, int(reviewed), db.now_iso(), expense_id))
        if cur.rowcount == 0:
            raise ArchiveError("Beleg wurde inzwischen geändert. Bitte neu laden.")
        db.add_expense_event(conn, expense_id, "unvoided",
                             f"Status: Verworfen → {_show('status', status)}; Grund: {quote(reason)}"
                             + ("" if reviewed else "; erneut prüfen"))
    return status


def booking_date_sql() -> str:
    """SQL expression for the date an expense counts in: payment, else document, else upload."""
    return "COALESCE(paid_date, expense_date, substr(created_at, 1, 10))"


def verify_expense(expenses_dir: Path, row) -> str | None:
    return verify_file(expenses_dir / row["doc_path"], row["doc_sha256"], missing="Datei fehlt")


def verify_all(conn: sqlite3.Connection, expenses_dir: Path) -> list[tuple[str, str]]:
    problems = []
    for row in conn.execute("SELECT id, doc_path, doc_sha256 FROM expenses ORDER BY id"):
        problem = verify_expense(expenses_dir, row)
        if problem:
            problems.append((f"Beleg {row['id']}", problem))
    return problems


def cash_summary(conn: sqlite3.Connection, year: str = "") -> dict:
    """Income and expenses by payment date (Zufluss-/Abflussprinzip), optionally for one year.

    Income is every receipt of an invoice (kind ''), also of one cancelled later by a cancellation
    document: the receipt stays in its year. Refunds recorded on cancellation documents are a
    separate line in the year they are paid out. Cancellation documents never count as income."""
    year_ok = bool(re.fullmatch(r"\d{4}", year))
    in_year = " AND substr(paid_date, 1, 4) = ?" if year_ok else ""
    params = (year,) if year_ok else ()
    income = conn.execute(
        "SELECT COALESCE(SUM(amount_cents), 0) FROM invoices WHERE kind = '' AND paid_date IS NOT NULL"
        " AND status IN ('paid', 'cancelled')" + in_year, params,
    ).fetchone()[0]
    refunds = -conn.execute(
        "SELECT COALESCE(SUM(amount_cents), 0) FROM invoices WHERE kind = 'cancellation' AND status = 'paid'"
        " AND paid_date IS NOT NULL" + in_year, params,
    ).fetchone()[0]
    deductible = deductible_sql()
    spent, assets, paid_out = conn.execute(
        f"SELECT COALESCE(SUM(CASE WHEN treatment = '' THEN {deductible} END), 0),"
        f" COALESCE(SUM(CASE WHEN treatment = ? THEN {deductible} END), 0),"
        " COALESCE(SUM(amount_cents), 0)"
        " FROM expenses WHERE status = 'paid'"
        + (f" AND substr({booking_date_sql()}, 1, 4) = ?" if year_ok else ""),
        (ASSET, year) if year_ok else (ASSET,),
    ).fetchone()
    to_review = conn.execute(
        "SELECT COUNT(*) FROM expenses WHERE reviewed = 0 AND status != 'void'").fetchone()[0]
    # Assets are not deductible at once; their AfA is calculated outside the tool, so the surplus
    # shown here is before AfA. Expenses and assets are the business share of what was paid;
    # `private` is the rest, which reconciles the two against the bank account.
    return {"year": year if year_ok else "", "income": income, "refunds": refunds, "expenses": spent,
            "assets": assets, "private": paid_out - spent - assets,
            "surplus_before_afa": income - refunds - spent, "to_review": to_review,
            "reverse_charge": reverse_charge_summary(conn, int(year) if year_ok else date.today().year)}


def reverse_charge_date_sql() -> str:
    """The date a § 13b purchase counts in: the invoice date, else payment, else upload. The tax
    arises with the end of the period of the supply (§ 13b Abs. 1 and 2 UStG), which the tool does
    not record; the invoice date is the closest available approximation."""
    return "COALESCE(expense_date, paid_date, substr(created_at, 1, 10))"


def reverse_charge_summary(conn: sqlite3.Connection, year: int) -> dict:
    """Tax base of § 13b purchases per quarter of one year, plus 19 % as an orientation value.
    Open and paid expenses count (the tax does not depend on payment), voided ones do not.

    The full amount is the tax base, not the business share: the tax is owed on the Entgelt of the
    supply received (§ 13b Abs. 1 and 2, § 10 Abs. 1 UStG); a private share reduces the income tax
    deduction, not the VAT the recipient owes."""
    day = reverse_charge_date_sql()
    quarters = {q: 0 for q in (1, 2, 3, 4)}
    count = 0
    for month, cents in conn.execute(
        f"SELECT CAST(substr({day}, 6, 2) AS INTEGER), amount_cents FROM expenses "
        f"WHERE reverse_charge = ? AND status != 'void' AND substr({day}, 1, 4) = ?",
        (REVERSE_CHARGE, f"{year:04d}"),
    ):
        quarters[(month - 1) // 3 + 1] += cents or 0
        count += 1
    base = sum(quarters.values())

    def tax(cents: int) -> int:
        return int((Decimal(cents) * REVERSE_CHARGE_ORIENTATION_RATE).quantize(Decimal("1"), "ROUND_HALF_UP"))

    return {
        "year": year,
        "count": count,
        "base": base,
        "tax_orientation": tax(base),
        "quarters": [{"quarter": q, "base": quarters[q], "tax_orientation": tax(quarters[q])}
                     for q in (1, 2, 3, 4)],
        "rate_percent": int(REVERSE_CHARGE_ORIENTATION_RATE * 100),
    }

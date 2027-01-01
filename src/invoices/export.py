"""Datenüberlassung (GoBD Rz. 128, 167 and Anlage): a ZIP the tax office can load into its audit
software without extra tools. SQLite is not one of the accepted formats, so every table becomes a
CSV described by an index.xml in the GDPdU "Beschreibungsstandard", next to all documents.

Columns are read from the schema, never listed by hand: a column added by a later migration is
exported automatically, and nothing is filtered out (Rz. 173). See docs/EXPORT.md.
"""

from __future__ import annotations

import csv
import io
import re
import sqlite3
import tempfile
import xml.etree.ElementTree as ET
import zipfile
from datetime import datetime, timezone
from pathlib import Path

from . import archive, backup, chain, db, euer, expenses, system
from .config import ConfigError, Settings, load_sender

EXPORT_RE = re.compile(r"^gobd-export-(\d{4}|alle)-\d{8}-\d{6}\.zip$")
YEAR_RE = re.compile(r"^\d{4}$")
# The standard requires the DTD next to index.xml. Version 1.6 is backwards compatible with 1.5.
DTD = "gdpdu-01-03-2019.dtd"
DTD_PATH = Path(__file__).with_name(DTD)

# Known tables in export order; any other table found in the schema follows, unfiltered.
TABLES = {
    "invoices": "Ausgangsrechnungen",
    "events": "Änderungsprotokoll der Ausgangsrechnungen",
    "expenses": "Eingangsbelege (Ausgaben)",
    "expense_events": "Änderungsprotokoll der Eingangsbelege",
    "system_events": "Systemprotokoll: Programmversionen, Schemaänderungen, Konfiguration",
    "control_runs": "Kontrollprotokoll: Integritätsprüfungen, Backups, Wiederherstellungstests, Exporte",
    "external_receipts": "Außerhalb dieses Programms vereinnahmte Beträge, nur für die Umsatzgrenzen des § 19 UStG",
    "quotes": "Angebote (keine Buchungsbelege: zählen weder zu Einnahmen noch zu Umsatzgrenzen)",
    "quote_events": "Änderungsprotokoll der Angebote",
    "locked_years": "Jahressperre (EÜR abgegeben): Sperren eines Jahres nach Abgabe der EÜR und Wiederöffnen, mit Grund. "
                    "Ein Jahr ist gesperrt, solange sein letzter Eintrag lock ist",
}
# Tables left out on purpose. The login log (GOBD.md item 14) documents access to the program, not
# a business transaction: it is no Buchungsbeleg and no record of the books, so it is not part of
# the data access of Rz. 158 ff., and it holds personal data (networks of IP addresses) of the
# owner and of strangers. It stays in every backup and is shown in the program. The auditor accounts
# (GOBD.md item 11) are left out for the same reason, and they hold password hashes.
NOT_EXPORTED = {"login_events", "auditor_accounts", "auditor_events"}
# Derived analyses, computed at export time and not stored in the database (docs/GOBD.md item 13).
EUER_TABLES = {
    "euer_zeilen": "Auswertung: Einnahmen und Ausgaben je Jahr nach den Zeilen der Anlage EÜR (Zufluss-/Abflussprinzip, "
                   "wie die Übersicht im Programm); Zeilennummern und -texte aus dem amtlichen Vordruck des Jahres",
    "euer_belege": "Auswertung: Zuordnung jedes Belegs, der in einem Jahr zählt, zu seiner Zeile der Anlage EÜR, mit dem "
                   "Betrag, der zählt; die Summe je Jahr und Zeile ergibt euer_zeilen",
}
EUER_COLUMNS = {
    "euer_zeilen": [("id", "int"), ("year", "alnum"), ("form_year", "alnum"), ("line", "int"), ("line_key", "alnum"),
                    ("line_text", "alnum"), ("side", "alnum"), ("amount_cents", "int"), ("amount_eur", "money"),
                    ("documents", "int"), ("unassigned_documents", "int"), ("mapping_version", "alnum"),
                    ("form_source", "alnum"), ("note", "alnum")],
    "euer_belege": [("id", "int"), ("year", "alnum"), ("line", "int"), ("line_key", "alnum"), ("source", "alnum"),
                    ("document_id", "int"), ("label", "alnum"), ("category", "alnum"), ("payment_date", "date"),
                    ("document_amount_cents", "int"), ("amount_cents", "int"), ("amount_eur", "money"),
                    ("unassigned", "int")],
}
# Per table, (column, referenced table) for each link; the DTD allows several ForeignKey elements.
FOREIGN_KEYS = {"events": [("invoice_id", "invoices")], "expense_events": [("expense_id", "expenses")],
                "invoices": [("cancels_invoice_id", "invoices"), ("from_quote_id", "quotes")],
                "quote_events": [("quote_id", "quotes")]}
# Columns holding ISO dates (YYYY-MM-DD). Timestamps (UTC, ISO 8601 with time) stay alphanumeric.
DATE_COLUMNS = {"issue_date", "due_date", "paid_date", "retain_until", "expense_date", "valid_until", "filed_on"}
# Money is stored as integer cents; each such column gets a derived euro column right after it.
MONEY_COLUMNS = {"amount_cents": "amount_eur"}

DESCRIPTIONS = {
    "id": "Eindeutige laufende Nummer des Datensatzes",
    "number": "Rechnungsnummer",
    "issue_date": "Rechnungsdatum",
    "service_date": "Leistungsdatum bzw. -zeitraum wie auf der Rechnung gedruckt",
    "due_date": "Fälligkeitsdatum",
    "customer_name": "Kunde",
    "customer_street": "Straße des Kunden",
    "customer_city": "PLZ und Ort des Kunden",
    "title": "Leistungsbezeichnung",
    "description": "Leistungsbeschreibung",
    "amount_cents": "Betrag in Cent (ganze Zahl)",
    "amount_eur": "Betrag in Euro (aus amount_cents abgeleitet)",
    "status": "Zahlungsstatus",
    "paid_date": "Zahlungsdatum",
    "notes": "Interne Notiz",
    "source": "Herkunft: generated = im Programm erstellt, imported = importiert",
    "kind": "Art des Dokuments: leer = Ausgangsrechnung, cancellation = Stornorechnung (negativer Betrag)",
    "cancels_invoice_id": "Bei einer Stornorechnung: Verweis auf invoices.id der stornierten Rechnung",
    "from_quote_id": "Bei einer Rechnung aus einem angenommenen Angebot: Verweis auf quotes.id; leer = ohne Angebot",
    "einvoice": "E-Rechnung: leer = keine, en16931 = ZUGFeRD/Factur-X (EN 16931), xrechnung = XRechnung",
    "pdf_path": "Pfad der archivierten PDF im Ordner archive/",
    "pdf_sha256": "SHA-256-Prüfsumme der archivierten PDF",
    "pdf_size": "Dateigröße der PDF in Bytes",
    "xml_path": "Bei einer E-Rechnung: Pfad der archivierten XML (CII) im Ordner archive/; leer = keine E-Rechnung",
    "xml_sha256": "SHA-256-Prüfsumme der archivierten XML",
    "xml_size": "Dateigröße der XML in Bytes",
    "payload_json": "Vollständige Eingabedaten inkl. Absenderdaten zum Erstellungszeitpunkt (JSON)",
    "retain_until": "Frühestes Ende der Aufbewahrung (Mindestfrist, läuft nicht ab, solange die Festsetzungsfrist offen ist, § 147 Abs. 3 AO)",
    "created_at": "Erfasst am (UTC)",
    "updated_at": "Zuletzt geändert am (UTC)",
    "invoice_id": "Verweis auf invoices.id",
    "expense_id": "Verweis auf expenses.id",
    "at": "Zeitpunkt (UTC)",
    "action": "Art des Eintrags",
    "detail": "Details, bei Änderungen alter und neuer Wert",
    "vendor": "Lieferant bzw. Rechnungssteller",
    "invoice_number": "Rechnungsnummer des Lieferanten",
    "expense_date": "Belegdatum",
    "category": "Kategorie",
    "reviewed": "Erkannte Werte manuell geprüft (1 = ja, 0 = nein)",
    "doc_path": "Pfad des Belegs im Ordner expenses/",
    "doc_sha256": "SHA-256-Prüfsumme des Belegs",
    "doc_size": "Dateigröße des Belegs in Bytes",
    "doc_type": "Dateityp des Belegs: pdf, jpg, png oder xml (E-Rechnung XRechnung/UBL/CII)",
    "original_filename": "Ursprünglicher Dateiname beim Hochladen",
    "doc_text": "Textebene der PDF bzw. lesbare Fassung der E-Rechnung (für die Suche)",
    "suggestion_json": "Beim Hochladen aus dem Beleg gelesene Werte (JSON), mit Quelle (xml, zugferd, text, none), ggf. ausgewiesener Umsatzsteuer und § 13b-Hinweis",
    "kind": "Art der Kontrolle",
    "ok": "Ergebnis (1 = erfolgreich, 0 = fehlgeschlagen)",
    "app_version": "Programmversion",
    "received_on": "Tag des Zahlungseingangs",
    "source": "Herkunft des Umsatzes (Tätigkeit, Plattform, Abnehmer)",
    "payment_method": "Zahlungsart: bank = Überweisung/Karte, cash = bar, private = privat bezahlt (Einlage), leer = nicht erfasst",
    "reverse_charge": "Steuerschuldnerschaft des Leistungsempfängers: 13b = § 13b UStG, leer = nein bzw. nicht markiert",
    "treatment": "Behandlung der Ausgabe: asset = Anlagegut, wird abgeschrieben (nicht in der Ausgabensumme), leer = sofort abziehbare Ausgabe",
    "business_percent": "Betrieblicher Anteil in Prozent (ganze Zahl 0-99); leer = vollständig betrieblich (100 %). Betriebsausgabe ist amount_cents * Anteil / 100, kaufmännisch auf ganze Cent gerundet",
    "hash": "SHA-256 der Hash-Kette: Hash des vorigen Eintrags + Inhalt dieses Eintrags (siehe README)",
    "state_hash": "SHA-256 des Datensatzes (Rechnung, Beleg bzw. Angebot) nach dieser Änderung",
    "quote_id": "Verweis auf quotes.id",
    "valid_until": "Angebot gültig bis",
    "year": "Geschäftsjahr (Kalenderjahr, JJJJ)",
    "reason": "Grund (Pflicht)",
    "filed_on": "Tag der Abgabe der EÜR für dieses Jahr (optional)",
}
# Columns whose meaning differs in one table; they win over DESCRIPTIONS there.
TABLE_DESCRIPTIONS = {
    "locked_years": {
        "action": "lock = Jahr abgeschlossen (Buchungen gesperrt), unlock = wieder geöffnet",
    },
    "euer_zeilen": {
        "id": "Laufende Nummer der Zeile in dieser Auswertung (nicht gespeichert, bei jedem Export neu vergeben)",
        "year": "Steuerjahr (Kalenderjahr, JJJJ)",
        "form_year": "Jahr des Vordrucks Anlage EÜR, nach dem die Zeilen benannt sind; leer = für dieses Jahr ist kein "
                     "Vordruck im Programm hinterlegt, dann gibt es keine Zeilennummer",
        "line": "Zeile auf dem Vordruck Anlage EÜR des Jahres; leer ohne hinterlegten Vordruck oder bei entfallener "
                "Kleinunternehmerregelung (siehe note)",
        "line_key": "Kennung der Zeile im Programm, über die Jahre gleich (euer_zeilen.toml)",
        "line_text": "Text der Zeile wie auf dem Vordruck (ohne Vordruck: Bezeichnung im Programm)",
        "side": "income = Betriebseinnahmen, expense = Betriebsausgaben",
        "amount_cents": "Summe der Zeile in Cent; Erstattungen (bezahlte Stornorechnungen) mindern die Einnahmen, "
                        "gemischte Ausgaben zählen mit dem betrieblichen Anteil",
        "amount_eur": "Summe der Zeile in Euro (aus amount_cents abgeleitet)",
        "documents": "Zahl der Belege (Rechnungen, Stornorechnungen, Eingangsbelege) in der Zeile",
        "unassigned_documents": "Davon Eingangsbelege, deren Kategorie keiner Zeile zugeordnet ist und die deshalb in "
                                "den übrigen unbeschränkt abziehbaren Betriebsausgaben stehen",
        "mapping_version": "Version der Zuordnung von Kategorien zu Zeilen (euer_zeilen.toml)",
        "form_source": "Amtliche Quelle der Zeilennummern und -texte",
        "note": "Hinweis zur Zeile; bei entfallener Kleinunternehmerregelung (§ 19 UStG) bleibt line der Einnahmen "
                "leer, weil sie in die Zeilen 15-17 statt 12 gehören",
    },
    "euer_belege": {
        "id": "Laufende Nummer der Zuordnung in dieser Auswertung (nicht gespeichert, bei jedem Export neu vergeben)",
        "year": "Steuerjahr (Kalenderjahr, JJJJ), in dem der Beleg zählt",
        "line": "Zeile auf dem Vordruck Anlage EÜR des Jahres; leer ohne hinterlegten Vordruck",
        "line_key": "Kennung der Zeile im Programm (euer_zeilen.line_key)",
        "source": "Tabelle des Belegs: invoices = Rechnung oder Stornorechnung, expenses = Eingangsbeleg",
        "document_id": "Verweis auf invoices.id bzw. expenses.id, je nach source",
        "label": "Rechnungsnummer bzw. Lieferant und Rechnungsnummer",
        "category": "Kategorie des Eingangsbelegs (leer bei Rechnungen)",
        "payment_date": "Datum, nach dem der Beleg im Jahr zählt: Zahlungsdatum; bei Eingangsbelegen ohne "
                        "Zahlungsdatum das Belegdatum, sonst der Tag des Hochladens",
        "document_amount_cents": "Betrag auf dem Beleg in Cent (amount_cents des Datensatzes)",
        "amount_cents": "Betrag in Cent, der in der Zeile zählt: bei Ausgaben der betriebliche Anteil, bei "
                        "Stornorechnungen die Erstattung (negativ)",
        "amount_eur": "Betrag in Euro (aus amount_cents abgeleitet)",
        "unassigned": "1 = Kategorie keiner Zeile zugeordnet, deshalb in den übrigen Betriebsausgaben; 0 = zugeordnet",
    },
    "quotes": {
        "number": "Angebotsnummer (eigener Nummernkreis A-JJJJ-NNN)",
        "issue_date": "Angebotsdatum",
        "service_date": "Leistungsdatum bzw. -zeitraum wie auf dem Angebot gedruckt",
        "customer_name": "Kunde wie auf dem Angebot",
        "amount_cents": "Angebotssumme in Cent (ganze Zahl)",
        "amount_eur": "Angebotssumme in Euro (aus amount_cents abgeleitet)",
        "status": "Angebotsstatus: open = offen, accepted = angenommen, rejected = abgelehnt, expired = abgelaufen",
        "pdf_path": "Pfad der archivierten Angebots-PDF im Ordner archive/",
        "pdf_sha256": "SHA-256-Prüfsumme der archivierten Angebots-PDF",
        "pdf_size": "Dateigröße der Angebots-PDF in Bytes",
        "payload_json": "Vollständige Eingabedaten des Angebots inkl. Positionen und Absenderdaten zum Erstellungszeitpunkt (JSON)",
    },
}


def column_description(table: str, column: str) -> str:
    return TABLE_DESCRIPTIONS.get(table, {}).get(column) or DESCRIPTIONS.get(column, "")


class ExportError(RuntimeError):
    pass


def create_export(settings: Settings, year: str | None = None) -> Path:
    """Create an export and record the run, successful or not, in control_runs."""
    label = year or "alle"
    try:
        target = _create_export(settings, year)
    except Exception as e:
        backup.record_run(settings, "export", False, f"{label}: {e}")
        raise
    backup.record_run(settings, "export", True, target.name)
    return target


def list_exports(settings: Settings) -> list[Path]:
    folder = settings.backup_dir / "exports"
    if not folder.is_dir():
        return []
    return sorted((p for p in folder.iterdir() if EXPORT_RE.match(p.name)), reverse=True)


def export_years(conn: sqlite3.Connection) -> list[str]:
    rows = conn.execute(
        "SELECT substr(issue_date, 1, 4) FROM invoices UNION "
        f"SELECT substr({expenses.booking_date_sql()}, 1, 4) FROM expenses ORDER BY 1 DESC")
    return [r[0] for r in rows if r[0] and YEAR_RE.match(r[0])]


def _create_export(settings: Settings, year: str | None) -> Path:
    if year is not None and not YEAR_RE.match(year):
        raise ExportError("Jahr muss vierstellig sein, z. B. 2026.")
    folder = settings.backup_dir / "exports"
    folder.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    target = folder / f"gobd-export-{year or 'alle'}-{stamp}.zip"
    if target.exists():
        raise ExportError(f"{target.name} existiert bereits.")

    conn = db.connect(settings.db_path)
    try:
        db.init_db(conn)
        conn.execute("BEGIN")  # one read snapshot for all tables
        # Hand over nothing whose log history is broken: the export must match the records.
        chain_problems = chain.verify_chains(conn)
        tables = [(name, _columns(conn, name), _rows(conn, name, year)) for name in _table_names(conn)]
        # A difference in the derived analysis must not stop the Datenüberlassung: the base tables
        # go out, the two analysis tables stay out and README.txt names the problem.
        derived, euer_problems = euer_tables(conn, year, settings.founding_year)
        tables += derived
        conn.rollback()
    finally:
        conn.close()

    rows = {name: r for name, _cols, r in tables}
    documents = [(f"archive/{r['pdf_path']}", settings.archive_dir / r["pdf_path"], r["pdf_sha256"], r["number"])
                 for r in rows["invoices"]]
    # The XML of an e-invoice, exactly as archived (never rebuilt).
    documents += [(f"archive/{r['xml_path']}", settings.archive_dir / r["xml_path"], r["xml_sha256"],
                   f"{r['number']} (XML)") for r in rows["invoices"] if r["xml_path"]]
    documents += [(f"expenses/{r['doc_path']}", settings.expenses_dir / r["doc_path"], r["doc_sha256"],
                   f"Beleg {r['id']}") for r in rows["expenses"]]
    documents += [(f"archive/{r['pdf_path']}", settings.archive_dir / r["pdf_path"], r["pdf_sha256"],
                   f"Angebot {r['number']}") for r in rows.get("quotes", [])]
    problems = chain_problems + [(label, p) for _arc, path, sha, label in documents
                                 if (p := archive.verify_file(path, sha, missing="Datei fehlt"))]
    if problems:
        raise ExportError("Archiv inkonsistent, Export abgebrochen: "
                          + "; ".join(f"{n}: {p}" for n, p in problems))

    with tempfile.TemporaryDirectory(dir=folder, prefix=".tmp-") as tmp:
        partial = Path(tmp) / target.name
        with zipfile.ZipFile(partial, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("index.xml", index_xml(settings, year, [(n, c) for n, c, _r in tables]))
            zf.write(DTD_PATH, DTD)
            zf.writestr("README.txt", README.replace("\n", "\r\n").format(
                zeitraum=f"Jahr {year}" if year else "alle Jahre",
                euer_status=_euer_status(euer_problems),
                erstellt=db.now_iso(), version=system.app_version()))
            for name, cols, table_rows in tables:
                zf.writestr(f"{name}.csv", to_csv(cols, table_rows))
            for arcname, path, _sha, _label in documents:
                zf.write(path, arcname)
        partial.rename(target)
    target.chmod(0o440)
    return target


# ── Tables ────────────────────────────────────────────────────────────────


def _table_names(conn: sqlite3.Connection) -> list[str]:
    present = [r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%' ORDER BY name")]
    return [t for t in TABLES if t in present] + [t for t in present if t not in TABLES and t not in NOT_EXPORTED]


def _columns(conn: sqlite3.Connection, table: str) -> list[tuple[str, str, bool]]:
    """(name, kind, primary key) per exported column, kind being alnum, int, date or money."""
    cols = []
    info = sorted(conn.execute(f'PRAGMA table_info("{table}")'), key=lambda c: (not c["pk"], c["cid"]))
    for c in info:
        name = c["name"]
        if name in DATE_COLUMNS:
            kind = "date"
        elif "INT" in (c["type"] or "").upper():
            kind = "int"
        else:
            kind = "alnum"
        cols.append((name, kind, bool(c["pk"])))
        if name in MONEY_COLUMNS:
            cols.append((MONEY_COLUMNS[name], "money", False))
    return cols


QUOTED = "SELECT from_quote_id FROM invoices WHERE substr(issue_date, 1, 4) = :year AND from_quote_id IS NOT NULL"


def _rows(conn: sqlite3.Connection, table: str, year: str | None) -> list[sqlite3.Row]:
    booked = expenses.booking_date_sql()
    where = {
        "invoices": "substr(issue_date, 1, 4) = :year",
        "events": "invoice_id IN (SELECT id FROM invoices WHERE substr(issue_date, 1, 4) = :year)",
        "expenses": f"substr({booked}, 1, 4) = :year",
        "expense_events": f"expense_id IN (SELECT id FROM expenses WHERE substr({booked}, 1, 4) = :year)",
        # Quotes of the year, plus older quotes an exported invoice was created from, so that
        # invoices.from_quote_id always finds its row.
        "quotes": f"substr(issue_date, 1, 4) = :year OR id IN ({QUOTED})",
        "quote_events": f"quote_id IN (SELECT id FROM quotes WHERE substr(issue_date, 1, 4) = :year) "
                        f"OR quote_id IN ({QUOTED})",
        # The logs of the year only: a year export must not carry other years' data, e.g. the
        # sender configuration logged in system_events or the external receipts of later years.
        "external_receipts": "substr(received_on, 1, 4) = :year",
        "locked_years": "year = :year",
        "control_runs": "substr(at, 1, 4) = :year",
        "system_events": "substr(at, 1, 4) = :year",
    }.get(table) if year else None
    order = "id" if any(c["name"] == "id" for c in conn.execute(f'PRAGMA table_info("{table}")')) else "rowid"
    sql = f'SELECT * FROM "{table}"' + (f" WHERE {where}" if where else "") + f" ORDER BY {order}"
    return conn.execute(sql, {"year": year}).fetchall()


def _euer_years(conn: sqlite3.Connection) -> list[str]:
    """Years in which a receipt, refund or expense counts."""
    rows = conn.execute(
        "SELECT substr(paid_date, 1, 4) FROM invoices WHERE paid_date IS NOT NULL UNION "
        f"SELECT substr({expenses.booking_date_sql()}, 1, 4) FROM expenses WHERE status = 'paid' ORDER BY 1")
    return [r[0] for r in rows if r[0] and YEAR_RE.match(r[0])]


def _euer_status(problems: list[str]) -> str:
    if not problems:
        return "Die Summen je Jahr stimmen mit den Einnahmen und Ausgaben der Übersicht im Programm überein."
    return ("ACHTUNG: euer_zeilen.csv und euer_belege.csv fehlen in diesem Export, weil die Zeilen nicht mit der "
            "Übersicht übereinstimmten: " + "; ".join(problems) + ". Alle übrigen Tabellen und Dokumente sind "
            "vollständig enthalten.")


def euer_tables(conn: sqlite3.Connection, year: str | None,
                founding_year: int | None = None) -> tuple[list[tuple[str, list, list[dict]]], list[str]]:
    """The Anlage-EÜR analysis of the exported year, or of every year, as two derived tables, and
    the reconciliation problems. With a problem the tables are left out entirely."""
    lines, documents, problems = [], [], []
    for y in [year] if year else _euer_years(conn):
        result = euer.year_lines(conn, y, founding_year)
        if result.problems:
            problems.append(f"Anlage EÜR {y}: " + ", ".join(result.problems))
            continue
        for line in result.lines:
            fl = line.line
            lines.append({"year": y, "form_year": y if result.form else "", "line": fl.number, "line_key": fl.key,
                          "line_text": fl.text, "side": fl.side, "amount_cents": line.cents,
                          "documents": line.count, "unassigned_documents": line.fallback_count,
                          "mapping_version": result.mapping_version,
                          "note": (euer.LOST_TEXT + f" ({result.small_business_lost})")
                          if result.small_business_lost and fl.side == euer.INCOME else "",
                          "form_source": f"{result.form['source']}, {result.form['url']}" if result.form else ""})
            documents += [{"year": y, "line": fl.number, "line_key": fl.key, "source": d.source, "document_id": d.id,
                           "label": d.label, "category": d.category, "payment_date": d.day,
                           "document_amount_cents": d.paid_cents, "amount_cents": d.cents,
                           "unassigned": int(d.fallback)} for d in line.documents]
    for rows in (lines, documents):
        for number, row in enumerate(rows, 1):
            row["id"] = number
    if problems:
        return [], problems
    return [(name, [(col, kind, col == "id") for col, kind in EUER_COLUMNS[name]], rows)
            for name, rows in (("euer_zeilen", lines), ("euer_belege", documents))], []


def _value(row: sqlite3.Row, name: str, kind: str) -> str:
    if kind == "money":
        cents = row[next(k for k, v in MONEY_COLUMNS.items() if v == name)]
        if cents is None:
            return ""
        sign = "-" if cents < 0 else ""
        return f"{sign}{abs(cents) // 100},{abs(cents) % 100:02d}"
    value = row[name]
    if value is None:
        return ""
    if isinstance(value, float):
        return repr(value).replace(".", ",")
    if isinstance(value, bytes):
        return value.hex()
    # CR LF is the record delimiter; line breaks inside a text are written as a bare LF so no
    # reader can mistake them for the end of a record.
    return str(value).replace("\r\n", "\n").replace("\r", "\n")


def to_csv(cols: list[tuple[str, str, bool]], rows: list[sqlite3.Row]) -> bytes:
    """Anlage 1.4 defaults: header row, ';', '"' quoting with doubled quotes, CRLF, UTF-8."""
    buf = io.StringIO(newline="")
    writer = csv.writer(buf, delimiter=";", quotechar='"', doublequote=True,
                        quoting=csv.QUOTE_MINIMAL, lineterminator="\r\n")
    writer.writerow([name for name, _kind, _pk in cols])
    for row in rows:
        writer.writerow([_value(row, name, kind) for name, kind, _pk in cols])
    return buf.getvalue().encode("utf-8")


# ── index.xml ─────────────────────────────────────────────────────────────


CRLF_MARK = "@@CRLF@@"


def index_xml(settings: Settings, year: str | None, tables: list[tuple[str, list]]) -> bytes:
    """Describe the CSVs in the GDPdU Beschreibungsstandard (gdpdu-01-09-2004.dtd)."""
    root = ET.Element("DataSet")
    ET.SubElement(root, "Version").text = "1.0"
    try:
        sender = load_sender(settings.sender_file)
        supplier_name, location = sender.name, sender.city
    except ConfigError:
        supplier_name = location = ""
    supplier = ET.SubElement(root, "DataSupplier")
    ET.SubElement(supplier, "Name").text = supplier_name
    ET.SubElement(supplier, "Location").text = location
    ET.SubElement(supplier, "Comment").text = (
        f"Datenüberlassung nach GoBD, {'Jahr ' + year if year else 'alle Jahre'}, "
        f"erstellt {db.now_iso()}, Programmversion {system.app_version()}")
    media = ET.SubElement(root, "Media")
    ET.SubElement(media, "Name").text = f"Rechnungsarchiv {year or 'alle Jahre'}"
    for name, cols in tables:
        table = ET.SubElement(media, "Table")
        ET.SubElement(table, "URL").text = f"{name}.csv"
        ET.SubElement(table, "Name").text = name
        ET.SubElement(table, "Description").text = TABLES.get(name) or EUER_TABLES.get(name, "")
        ET.SubElement(table, "UTF8")
        ET.SubElement(table, "DecimalSymbol").text = ","
        ET.SubElement(table, "DigitGroupingSymbol").text = "."
        # Every CSV starts with a header row; without this the audit software imports it as data.
        ET.SubElement(ET.SubElement(table, "Range"), "From").text = "2"
        layout = ET.SubElement(table, "VariableLength")
        ET.SubElement(layout, "ColumnDelimiter").text = ";"
        ET.SubElement(layout, "RecordDelimiter").text = CRLF_MARK
        ET.SubElement(layout, "TextEncapsulator").text = '"'
        for col, kind, pk in cols:
            column = ET.SubElement(layout, "VariablePrimaryKey" if pk else "VariableColumn")
            ET.SubElement(column, "Name").text = col
            ET.SubElement(column, "Description").text = column_description(name, col)
            if kind == "date":
                ET.SubElement(ET.SubElement(column, "Date"), "Format").text = "YYYY-MM-DD"
            elif kind == "money":
                ET.SubElement(ET.SubElement(column, "Numeric"), "Accuracy").text = "2"
            elif kind == "int":
                ET.SubElement(column, "Numeric")
            else:
                ET.SubElement(column, "AlphaNumeric")
        present = {col for col, _kind, _pk in cols}
        for col, ref in FOREIGN_KEYS.get(name, []):
            if col not in present:  # e.g. an export of a database from before the column
                continue
            fk = ET.SubElement(layout, "ForeignKey")
            ET.SubElement(fk, "Name").text = col
            ET.SubElement(fk, "References").text = ref
    ET.indent(root)
    # A literal CR LF in element text would be normalised to LF by any XML parser.
    body = ET.tostring(root, encoding="unicode").replace(CRLF_MARK, "&#13;&#10;")
    return (f'<?xml version="1.0" encoding="UTF-8"?>\n<!DOCTYPE DataSet SYSTEM "{DTD}">\n{body}\n'
            ).encode("utf-8")


README = """\
Datenüberlassung nach GoBD (Rz. 128, 167 und Anlage)
=====================================================

Zeitraum: {zeitraum}
Erstellt: {erstellt} (UTC)
Programmversion: {version}

Inhalt
------
index.xml             Beschreibung aller Tabellen nach dem GDPdU-Beschreibungsstandard
                      (DTD gdpdu-01-03-2019.dtd, Version 1.6, liegt bei). Datensätze beginnen in
                      Zeile 2 jeder CSV-Datei (Range/From = 2), Zeile 1 enthält die Feldnamen.
gdpdu-01-03-2019.dtd  DTD des Beschreibungsstandards
invoices.csv          Ausgangsrechnungen
events.csv            Änderungsprotokoll der Ausgangsrechnungen
expenses.csv          Eingangsbelege (Ausgaben)
expense_events.csv    Änderungsprotokoll der Eingangsbelege
system_events.csv     Systemprotokoll (Programmversionen, Schemaänderungen, Konfiguration)
control_runs.csv      Kontrollprotokoll (Integritätsprüfungen, Backups, Wiederherstellungstests,
                      Exporte)
quotes.csv            Angebote (keine Buchungsbelege)
quote_events.csv      Änderungsprotokoll der Angebote
euer_zeilen.csv       Auswertung: Einnahmen und Ausgaben je Jahr nach den Zeilen der Anlage EÜR
euer_belege.csv       Auswertung: Zuordnung jedes zählenden Belegs zu seiner Zeile der Anlage EÜR
archive/              Die archivierten Rechnungs-PDFs, Pfad wie in invoices.pdf_path, bei
                      E-Rechnungen daneben die XML, Pfad wie in invoices.xml_path, und unter
                      archive/angebote/ die Angebots-PDFs, Pfad wie in quotes.pdf_path
expenses/             Die hochgeladenen Belege im Originalformat, Pfad wie in expenses.doc_path

Weitere Tabellen, die eine spätere Programmversion anlegt, liegen ebenfalls als CSV bei und sind in
index.xml beschrieben. Alle Spalten der Datenbank sind enthalten, es wird nichts herausgefiltert.
Nicht enthalten sind nur das Anmeldeprotokoll (login_events) und die Prüferzugänge
(auditor_accounts, auditor_events): Sie dokumentieren den Zugriff auf das Programm, keine
Geschäftsvorfälle, und enthalten personenbezogene Daten und Passwort-Hashes. Sie liegen in jeder
Datensicherung; das Anmeldeprotokoll ist im Programm einsehbar.

Format der CSV-Dateien
----------------------
- Zeichensatz UTF-8 (ohne BOM)
- Erste Zeile: Feldnamen
- Feldtrenner Semikolon (;), Datensatztrenner CR LF
- Textbegrenzer " (Anführungszeichen im Text werden verdoppelt); Texte können Zeilenumbrüche
  enthalten, stehen dann in Anführungszeichen und verwenden als Zeilenumbruch nur LF, sodass
  CR LF ausschließlich Datensätze trennt
- Dezimaltrenner Komma, Tausendertrenner Punkt (wird nicht verwendet)
- Datumsfelder im Format JJJJ-MM-TT (ISO 8601), z. B. 2026-09-17
- Zeitstempel (at, created_at, updated_at) in UTC nach ISO 8601, z. B. 2026-09-17T08:30:00+00:00
- Leere Felder bedeuten "kein Wert"

Beträge
-------
amount_cents ist der Betrag in Cent als ganze Zahl (so gespeichert). amount_eur ist daraus
abgeleitet: derselbe Betrag in Euro mit Dezimalkomma, z. B. 700,00. Die Ausgangsrechnungen fallen
unter die Steuerbefreiung für Kleinunternehmer (§ 19 UStG); es wird keine Umsatzsteuer ausgewiesen,
die Beträge sind Endbeträge.

Verknüpfungen
-------------
invoices.cancels_invoice_id -> invoices.id (Stornorechnung -> stornierte Rechnung)
invoices.from_quote_id     -> quotes.id (Rechnung -> angenommenes Angebot, aus dem sie entstand)
events.invoice_id          -> invoices.id
expense_events.expense_id  -> expenses.id
quote_events.quote_id      -> quotes.id
invoices.pdf_path          -> Datei archive/<pdf_path>, Prüfsumme invoices.pdf_sha256
invoices.xml_path          -> Datei archive/<xml_path>, Prüfsumme invoices.xml_sha256 (E-Rechnung)
expenses.doc_path          -> Datei expenses/<doc_path>, Prüfsumme expenses.doc_sha256
quotes.pdf_path            -> Datei archive/<pdf_path>, Prüfsumme quotes.pdf_sha256
Alle Dateien wurden vor dem Export gegen ihre SHA-256-Prüfsumme geprüft.

Auswahl bei Export eines Jahres
-------------------------------
Rechnungen nach Rechnungsdatum (issue_date), Angebote nach Angebotsdatum (issue_date) und dazu
jedes ältere Angebot, aus dem eine exportierte Rechnung entstand (from_quote_id); Belege nach Buchungsdatum: Zahlungsdatum
(paid_date), sonst Belegdatum (expense_date), sonst Tag des Hochladens. Die Änderungsprotokolle
enthalten alle Einträge zu den exportierten Rechnungen, Angeboten und Belegen. Außerhalb erfasste
Umsätze nach Datum des Zahlungseingangs (received_on), die Jahressperre nach Jahr (year), System-
und Kontrollprotokoll nach dem Jahr ihres Zeitpunkts (at, UTC). Diese vier Tabellen sind damit im
Export eines Jahres Ausschnitte ihrer Hash-Kette: Der erste Eintrag verweist auf einen Vorgänger,
der nicht im Export liegt, die Kette lässt sich innerhalb des Ausschnitts nachrechnen. Ein Export
aller Jahre enthält sie vollständig.

Statuswerte
-----------
invoices.status:  bei Ausgangsrechnungen (kind leer): open = offen, paid = bezahlt,
                  cancelled = storniert;
                  bei Stornorechnungen (kind = cancellation) beschreibt der Status die Erstattung:
                  cancelled = keine Erstattung (die Rechnung war nicht bezahlt), open = Erstattung
                  offen, paid = erstattet (paid_date = Tag der Auszahlung)
expenses.status:  paid = bezahlt, open = offen, void = verworfen (Fehl-Upload, z. B. eigene
                  Rechnung, privater Beleg, falsche Datei, Duplikat; Grund in notes und im
                  Änderungsprotokoll). Ein verworfener Beleg zählt nicht zu den Ausgaben;
                  paid_date und payment_method bleiben beim Verwerfen erhalten.
quotes.status:    open = offen, accepted = angenommen, rejected = abgelehnt, expired = abgelaufen.
                  Ein offenes Angebot nach valid_until wird nur als abgelaufen angezeigt; der
                  Status ändert sich nie von selbst.
invoices.source:  generated = im Programm erstellt, imported = vor Einführung des Programms
                  erstellte Rechnung, Original-PDF unverändert übernommen (Grund im Verlauf)
expenses.reverse_charge:
                  13b = Eingangsleistung mit Steuerschuldnerschaft des Leistungsempfängers
                  (§ 13b UStG, bei der Prüfung von Hand gesetzt), leer = nein bzw. nicht markiert.
                  Einträge vor Einführung des Feldes sind leer. Die Umsatzsteuer darauf ist nicht
                  in amount_cents enthalten.
expenses.treatment:
                  asset = Anlagegut über der GWG-Grenze, wird abgeschrieben (AfA); zählt nicht zu
                  den sofort abziehbaren Ausgaben. Anlagenverzeichnis und AfA werden außerhalb des
                  Programms geführt. leer = gewöhnliche Ausgabe.
expenses.business_percent:
                  Betrieblicher Anteil einer gemischt genutzten Leistung in ganzen Prozent (0-99).
                  Leer = vollständig betrieblich (100 %); leer sind auch alle Belege, die vor
                  Einführung des Feldes erfasst wurden. Als Betriebsausgabe zählt
                  amount_cents * Anteil / 100, je Beleg kaufmännisch auf ganze Cent gerundet; der
                  Rest ist privat. Der Aufteilungsmaßstab steht in notes bzw. im
                  Änderungsprotokoll. Die Bemessungsgrundlage nach § 13b UStG bleibt der volle
                  Betrag (amount_cents).

Einträge in den Protokollen (action bzw. kind)
----------------------------------------------
events:          created = erstellt und archiviert, imported = importiert,
                 status:open / status:paid / status:cancelled = Statusänderung (alt -> neu),
                 notes = Notiz geändert (alter und neuer Text),
                 sealed = Zustand beim Einführen der Hash-Kette festgehalten
expense_events:  uploaded = Beleg hochgeladen, reviewed = erkannte Werte erstmals geprüft,
                 updated = Buchungsdaten geändert (alter und neuer Wert),
                 voided = verworfen (alter Status und Grund),
                 unvoided = Verwerfen aufgehoben (neuer Status und Grund); ältere
                 Verwerfungen stehen als reviewed bzw. updated mit „Status: … → Verworfen“,
                 sealed = Zustand beim Einführen der Hash-Kette festgehalten
system_events:   version = Programmversion in Betrieb genommen,
                 schema_migration = Datenbankschema geändert,
                 config_changed = Konfiguration (Absenderdaten, Aufbewahrung) geändert,
                 trigger_missing = beim Start fehlende Schutz-Trigger festgestellt und
                 wiederhergestellt
quote_events:    created = erstellt und archiviert, status:open / status:accepted /
                 status:rejected / status:expired = Statusänderung (alt -> neu, ggf. Grund),
                 notes = Notiz geändert
control_runs:    verify = Integritätsprüfung, backup = Backup,
                 restore_test = Wiederherstellungstest, export = Datenexport
                 (dieser Export selbst wird erst nach seiner Erstellung protokolliert)

Summen über invoices
--------------------
Jede Summe ist nach kind zu trennen. Einnahmen sind die Zahlungseingänge der Ausgangsrechnungen
(kind leer, paid_date gesetzt, status paid oder cancelled): Der Zahlungseingang einer später
stornierten Rechnung bleibt im Jahr seines Eingangs. Stornorechnungen (kind = cancellation) haben
einen negativen Betrag und sind nie Einnahmen; eine erstattete Stornorechnung (status paid) mindert
die Einnahmen im Jahr der Auszahlung (paid_date). Für die Umsatzgrenzen des § 19 UStG zählen nur
die Zahlungseingänge der Ausgangsrechnungen.

Angebote (quotes) sind keine Buchungsbelege und gehen in keine Summe ein.

Anlage EÜR (euer_zeilen, euer_belege)
-------------------------------------
Beide Tabellen werden beim Export aus den Buchungen berechnet und sind nicht gespeichert. Sie
zeigen den Weg vom Beleg zur Zeile der Anlage EÜR: Einnahmen sind die Zahlungseingänge der
Ausgangsrechnungen, gemindert um bezahlte Erstattungen (Stornorechnungen), Ausgaben die bezahlten,
nicht verworfenen Eingangsbelege ohne Anlagegüter mit ihrem betrieblichen Anteil, jeweils im Jahr
der Zahlung. Die Zeile einer Ausgabe folgt aus ihrer Kategorie nach der Zuordnung in der Version
mapping_version; eine Kategorie ohne Zuordnung steht in den übrigen unbeschränkt abziehbaren
Betriebsausgaben und ist mit unassigned = 1 gekennzeichnet. Zeilennummern stammen aus dem amtlichen
Vordruck des Jahres (form_source); ist für ein Jahr keiner hinterlegt, bleiben form_year und line
leer. Anlagegüter (AfA), Umsätze außerhalb des Programms und die Bemessungsgrundlage nach § 13b
UStG sind in keiner Zeile enthalten. Die Summen je Jahr stimmen mit den Einnahmen und Ausgaben der
Übersicht im Programm überein; nur dann liegen beide Tabellen bei. Ist für ein Jahr die
Kleinunternehmerregelung entfallen, bleibt line der Einnahmen leer und note nennt den Grund.

Stand: {euer_status}

Rechnungen, Angebote, Belege und Protokolleinträge können im Programm nicht gelöscht werden; die
identitätsbildenden Felder sind unveränderlich.

Hash-Kette
----------
Die Protokolltabellen (events, expense_events, quote_events, system_events, control_runs,
external_receipts) sind jeweils eine Hash-Kette. hash = SHA-256 über (hash des Eintrags
mit der nächstkleineren id, als Hex-Text; beim ersten Eintrag leer) gefolgt von der kanonischen
Darstellung des Eintrags: JSON-Objekt aller Spalten außer hash, Schlüssel sortiert, ohne leere
Werte (NULL und leerer Text), ohne Leerzeichen, UTF-8. state_hash in events, expense_events und
quote_events ist SHA-256 über die kanonische Darstellung des Datensatzes aus invoices, expenses
bzw. quotes nach der Änderung, ohne die Spalte updated_at. Der jeweils letzte Eintrag je Rechnung,
Beleg bzw. Angebot muss zum exportierten Datensatz passen. Der Export wurde nur erstellt, nachdem alle Ketten geprüft waren.
"""

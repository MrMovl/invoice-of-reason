"""Figures by the lines of the Anlage EÜR (docs/GOBD.md item 13). All data fictitious."""

import csv
import io
import zipfile
from datetime import date

import pytest

from invoices import archive, db, euer, expenses, export
from invoices.config import load_sender, load_settings
from tests.conftest import invoice_form

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64


@pytest.fixture
def store(env):
    s = load_settings()
    conn = db.connect(s.db_path)
    db.init_db(conn)
    yield s, conn
    conn.close()


def issue(s, conn, number, amount, issue_on, paid_on=None):
    inv = archive.issue_invoice(conn, s.archive_dir, archive.parse_invoice_form(invoice_form(
        number=number, title=f"Leistung {number}", amount=amount, issue_date=issue_on, service_from=issue_on,
        limit_override="1", limit_reason="Testdaten")), load_sender(s.sender_file), s.retention_years)
    if paid_on:
        archive.set_status(conn, inv, "paid", date.fromisoformat(paid_on), payment_method="bank")
    return inv


def expense(s, conn, marker, amount, day, category="Büro", status="paid", **extra):
    exp = expenses.store_upload(conn, s.expenses_dir, PNG + marker, "beleg.png", s.retention_years,
                                today=date(2026, 9, 16))
    form = {"vendor": f"Lieferant {marker.decode()}", "expense_date": day, "paid_date": day, "category": category,
            "payment_method": "bank", "amount": amount, "status": status, **extra}
    expenses.update_expense(conn, exp, expenses.parse_expense_form(form))
    return exp


@pytest.fixture
def book(store):
    """Fictitious 2025: receipts, a refunded cancellation, mixed, voided, asset, § 13b, unknown category."""
    s, conn = store
    issue(s, conn, "2025-001", "3.000,00", "2025-02-01", paid_on="2025-02-20")
    beta = issue(s, conn, "2025-002", "1.000,00", "2025-03-01", paid_on="2025-03-15")
    issue(s, conn, "2025-003", "250,00", "2025-04-01")  # open: counts nowhere
    storno = archive.cancel_invoice(conn, s.archive_dir, beta, "Leistung nicht erbracht",
                                    load_sender(s.sender_file), s.retention_years, issue_date=date(2025, 4, 2))
    archive.set_status(conn, storno, "paid", date(2025, 4, 5), payment_method="bank")
    issue(s, conn, "2025-005", "500,00", "2025-12-01", paid_on="2026-01-10")  # receipt in 2026
    db.add_external_receipt(conn, "2025-05-01", 20000, "Marktplatz")
    expense(s, conn, b"a", "120,00", "2025-02-03", category="Büro")
    expense(s, conn, b"b", "1.200,00", "2025-06-10", category="Hardware", treatment="asset")
    expense(s, conn, b"c", "40,01", "2025-02-20", category="Telefon", business_percent="75",
            notes="Vertrag auch privat genutzt")
    expense(s, conn, b"d", "19,99", "2025-03-01", category="Hosting", reverse_charge="13b")
    expense(s, conn, b"e", "3,80", "2025-07-10", category="Umsatzsteuer")
    expense(s, conn, b"f", "77,00", "2025-08-01", category="Werkzeug")
    voided = expense(s, conn, b"g", "999,00", "2025-08-02", category="Büro")
    expenses.void_expense(conn, voided, "Duplikat", today=date(2025, 8, 3))
    expense(s, conn, b"h", "55,00", "2025-09-01", category="Büro", status="open")
    return s, conn


def test_lines_add_up_to_cash_summary(book):
    s, conn = book
    result = euer.year_lines(conn, "2025")
    cash = expenses.cash_summary(conn, "2025")
    assert result.problems == []
    assert result.total(euer.INCOME) == cash["income"] - cash["refunds"] == 300000
    # Büro 120 + Telefon 75 % of 40,01 (30,01) + Hosting 19,99 + USt 3,80 + Werkzeug 77; not the
    # asset, the voided or the open document.
    assert result.total(euer.EXPENSE) == cash["expenses"] == 12000 + 3001 + 1999 + 380 + 7700
    assert result.total(euer.INCOME) - result.total(euer.EXPENSE) == cash["surplus_before_afa"]


def test_lines_follow_the_2025_form(book):
    s, conn = book
    result = euer.year_lines(conn, "2025")
    got = {line.line.number: (line.cents, line.count) for line in result.lines}
    assert got == {
        12: (300000, 3),   # two receipts, one refund
        43: (3001, 1),     # Telekommunikation, business share only
        50: (1999, 1),     # Hosting: laufende EDV-Kosten, § 13b purchase with its net amount
        51: (12000, 1),    # Büro: Arbeitsmittel
        58: (380, 1),      # § 13b tax paid to the Finanzamt
        60: (7700, 1),     # Werkzeug: not assigned, fallback
    }
    assert [line.line.number for line in result.lines] == [12, 43, 50, 51, 58, 60]
    assert result.line("uebrige").fallback_count == 1
    assert result.unmapped == ["Werkzeug"]
    refund = next(d for d in result.line("kleinunternehmer").documents if d.label.startswith("Storno"))
    assert refund.cents == -100000
    assert result.notes["assets_cents"] == 120000 and result.notes["assets_count"] == 1
    assert result.notes["private_cents"] == 1000  # 40,01 - 30,01
    assert result.notes["external_cents"] == 20000
    assert result.notes["reverse_charge"]["base"] == 1999


def test_2026_uses_its_own_line_numbers(store):
    s, conn = store
    expense(s, conn, b"a", "10,00", "2026-02-03", category="Büro")
    result = euer.year_lines(conn, "2026")
    assert [(line.line.number, line.cents) for line in result.lines] == [(52, 1000)]
    assert result.form["expense_sum_line"] == 76


def test_year_without_form_is_not_mapped_to_another_year(store):
    s, conn = store
    issue(s, conn, "2024-001", "100,00", "2024-02-01", paid_on="2024-02-10")
    expense(s, conn, b"a", "10,00", "2024-02-03", category="Büro")
    result = euer.year_lines(conn, "2024")
    assert result.form is None
    assert all(line.line.number is None for line in result.lines)
    assert result.problems == []


def test_category_lookup_ignores_case_and_spaces():
    assert euer.category_key("  büro ") == ("arbeitsmittel", False)
    assert euer.category_key("UMSATZSTEUER   § 13b") == ("umsatzsteuer", False)
    assert euer.category_key("") == ("uebrige", True)


def test_mapping_data_is_consistent():
    data = euer.load()
    for year, form in data["forms"].items():
        assert form["url"].startswith("https://www.bundesfinanzministerium.de/")
        # Every key a document can land in has a line, so the sums always add up.
        assert set(data["categories"].values()) <= set(form["lines"])


def test_reconcile_reports_a_difference(book):
    s, conn = book
    result = euer.year_lines(conn, "2025")
    result.lines[0].cents += 1
    assert euer.reconcile(result)


def test_year_page_shows_lines_and_drill_down(app, logged_in, env):
    s = load_settings()
    conn = db.connect(s.db_path)
    db.init_db(conn)
    issue(s, conn, "2025-001", "300,00", "2025-02-01", paid_on="2025-02-20")
    expense(s, conn, b"a", "12,00", "2025-02-03", category="Werkzeug")
    conn.close()
    page = logged_in.get("/jahre/2025/euer").get_data(as_text=True)
    assert "Zeile" in page and ">12<" in page and ">60<" in page
    assert "nicht zugeordnet" in page and "Werkzeug" in page
    assert "Stimmt mit der Übersicht überein" in page
    detail = logged_in.get("/jahre/2025/euer/uebrige").get_data(as_text=True)
    assert "Lieferant a" in detail and "/expenses/" in detail
    missing = logged_in.get("/jahre/2024/euer").get_data(as_text=True)
    assert "keine Zuordnung" in missing
    assert logged_in.get("/jahre/2025/euer/unbekannt").status_code == 404
    assert logged_in.get("/jahre/abc/euer").status_code == 404


def test_export_contains_the_lines(store):
    s, conn = store
    issue(s, conn, "2025-001", "300,00", "2025-02-01", paid_on="2025-02-20")
    expense(s, conn, b"a", "12,00", "2025-02-03", category="Werkzeug")
    path = export.create_export(s, "2025")
    with zipfile.ZipFile(path) as zf:
        index = zf.read("index.xml").decode()
        lines = list(csv.DictReader(io.StringIO(zf.read("euer_zeilen.csv").decode()), delimiter=";"))
        docs = list(csv.DictReader(io.StringIO(zf.read("euer_belege.csv").decode()), delimiter=";"))
    assert "euer_zeilen.csv" in index and "euer_belege.csv" in index
    assert [(r["year"], r["line"], r["amount_cents"], r["documents"]) for r in lines] == [
        ("2025", "12", "30000", "1"), ("2025", "60", "1200", "1")]
    assert lines[1]["unassigned_documents"] == "1"
    assert {(r["source"], r["line"], r["amount_cents"], r["unassigned"]) for r in docs} == {
        ("invoices", "12", "30000", "0"), ("expenses", "60", "1200", "1")}

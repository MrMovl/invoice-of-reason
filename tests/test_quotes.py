"""Angebote (quotes), issue #24 part A: own table, own number range, archive, status log, and
proof that no sum or check over invoices sees them."""

import json
import shutil
import sqlite3
import subprocess
import xml.etree.ElementTree as ET
import zipfile
from datetime import date, timedelta

import pytest

from invoices import archive, backup, chain, cli, db, expenses, export, quotes, system, turnover
from invoices.config import load_sender, load_settings
from tests.conftest import csrf_from, invoice_form

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
needs_pdftotext = pytest.mark.skipif(not shutil.which("pdftotext"), reason="pdftotext not installed")


def quote_form(**overrides):
    """The new-quote form: the invoice form's customer and positions, a quote number and a
    validity date instead of the payment terms."""
    form = invoice_form(number="A-2026-001", valid_until="2026-10-16")
    form.pop("payment_days")
    form.update(overrides)
    return form


@pytest.fixture
def store(env):
    s = load_settings()
    conn = db.connect(s.db_path)
    db.init_db(conn)
    yield s, conn
    conn.close()


def issue_quote(s, conn, **kw):
    inp = quotes.parse_quote_form(quote_form(**kw))
    return quotes.issue_quote(conn, s.archive_dir, inp, load_sender(s.sender_file), s.retention_years)


def issue_invoice(s, conn, **kw):
    inp = archive.parse_invoice_form(invoice_form(**kw))
    return archive.issue_invoice(conn, s.archive_dir, inp, load_sender(s.sender_file), s.retention_years)


def quote_events(conn, quote_id):
    return conn.execute("SELECT action, detail FROM quote_events WHERE quote_id = ? ORDER BY id",
                        (quote_id,)).fetchall()


# ── Form ──────────────────────────────────────────────────────────────────


def test_form_takes_positions_and_validity():
    inp = quotes.parse_quote_form(quote_form(item_title=["Beratung", "Hosting"], item_description=["", ""],
                                             item_amount=["700,00", "120,50"], service_to="2026-09-30"))
    assert [i.title for i in inp.items] == ["Beratung", "Hosting"]
    assert str(inp.amount) == "820.50"
    assert inp.valid_until == date(2026, 10, 16)
    assert inp.service_date == "16.09.2026 bis 30.09.2026"


@pytest.mark.parametrize("override, message", [
    ({"valid_until": ""}, "Angebot gültig bis fehlt"),
    ({"valid_until": "2026-09-15"}, "nicht vor dem Angebotsdatum ablaufen"),
    ({"valid_until": "2027-12-31"}, "höchstens 365 Tage"),
    ({"item_title": "", "item_description": "", "item_amount": ""}, "Das Angebot braucht mindestens eine Position"),
])
def test_form_rejects(override, message):
    with pytest.raises(archive.ArchiveError, match=message):
        quotes.parse_quote_form(quote_form(**override))


# ── Numbering ─────────────────────────────────────────────────────────────


def test_own_number_range(store):
    s, conn = store
    assert quotes.next_number(conn, 2026) == "A-2026-001"
    issue_quote(s, conn)
    issue_invoice(s, conn)
    assert quotes.next_number(conn, 2026) == "A-2026-002"
    # Invoices count on as if quotes did not exist, and the other way round.
    assert archive.next_number(conn, 2026) == "2026-002"
    issue_quote(s, conn, number="A-2026-002")
    assert archive.next_number(conn, 2026) == "2026-002"


def test_number_problems_need_a_reason(store):
    s, conn = store
    with pytest.raises(archive.ArchiveError, match="Lücke im Nummernkreis A-2026"):
        issue_quote(s, conn, number="A-2026-003")
    with pytest.raises(archive.ArchiveError, match="Nummernschema A-JJJJ-NNN"):
        issue_quote(s, conn, number="2026-001")
    quote_id = issue_quote(s, conn, number="A-2026-003", number_override="1", number_reason="Testlücke")
    assert "Grund: „Testlücke“" in quote_events(conn, quote_id)[0]["detail"]
    assert quotes.number_findings(conn) == ["Nummernkreis A-2026: Lücke bei A-2026-001 bis A-2026-002"]
    # The invoice gap analysis does not see the quote range.
    assert archive.number_gaps(conn) == {}
    assert archive.number_findings(conn) == []


def test_number_of_an_invoice_is_refused(store):
    s, conn = store
    issue_invoice(s, conn)
    with pytest.raises(archive.ArchiveError, match="bereits eine Rechnungsnummer"):
        issue_quote(s, conn, number="2026-001", number_override="1", number_reason="x")


def test_wrong_year_is_a_finding(store):
    s, conn = store
    issue_quote(s, conn, number="A-2025-001", number_override="1", number_reason="Vorjahr")
    assert quotes.number_findings(conn) == ["Angebot A-2025-001 passt nicht zum Angebotsdatum 16.09.2026"]


# ── Archive ───────────────────────────────────────────────────────────────


def test_issued_quote_is_archived_write_once(store):
    s, conn = store
    quote_id = issue_quote(s, conn, item_title=["Beratung", "Hosting"], item_description=["Text", ""],
                           item_amount=["700,00", "120,50"])
    row = conn.execute("SELECT * FROM quotes WHERE id = ?", (quote_id,)).fetchone()
    path = s.archive_dir / row["pdf_path"]
    assert row["pdf_path"] == "angebote/2026/Angebot_A-2026-001_Nordlicht-Werkstatt-GmbH.pdf"
    assert path.stat().st_mode & 0o777 == 0o444
    assert archive.sha256_file(path) == row["pdf_sha256"] and path.stat().st_size == row["pdf_size"]
    assert row["amount_cents"] == 82050 and row["status"] == "open"
    assert row["valid_until"] == "2026-10-16"
    # Uniform retention, like everything else: ten years from the end of the quote year.
    assert row["retain_until"] == "2036-12-31"
    payload = json.loads(row["payload_json"])
    assert [i["amount"] for i in payload["quote"]["items"]] == ["700.00", "120.50"]
    assert payload["quote"]["valid_until"] == "2026-10-16"
    assert "due_date" not in payload["quote"] and "payment_days" not in payload["quote"]
    assert payload["texts"]["closing"] == "Dieses Angebot gilt bis zum 16.10.2026."
    assert payload["sender"]["iban"]
    assert quote_events(conn, quote_id)[0]["action"] == "created"
    assert quotes.verify_all(conn, s.archive_dir) == []
    assert chain.verify_chains(conn) == []


def test_identity_fields_are_immutable_and_rows_undeletable(store):
    s, conn = store
    quote_id = issue_quote(s, conn)
    for sql in ("UPDATE quotes SET amount_cents = 1", "UPDATE quotes SET valid_until = '2030-01-01'",
                "UPDATE quotes SET number = 'A-2026-009'", "UPDATE quotes SET payload_json = '{}'"):
        with pytest.raises(sqlite3.IntegrityError, match="immutable"):
            conn.execute(sql)
    with pytest.raises(sqlite3.IntegrityError, match="cannot be deleted"):
        conn.execute("DELETE FROM quotes")
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        conn.execute("UPDATE quote_events SET detail = 'x'")
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        conn.execute("DELETE FROM quote_events WHERE quote_id = ?", (quote_id,))
    conn.rollback()


def test_a_failed_insert_leaves_no_file(store):
    s, conn = store
    issue_quote(s, conn)
    with pytest.raises(archive.ArchiveError, match="bereits vergeben"):
        issue_quote(s, conn)
    assert len(list((s.archive_dir / "angebote" / "2026").iterdir())) == 1


def test_changed_pdf_is_detected_by_verify(store):
    s, conn = store
    quote_id = issue_quote(s, conn)
    row = conn.execute("SELECT pdf_path FROM quotes WHERE id = ?", (quote_id,)).fetchone()
    path = s.archive_dir / row["pdf_path"]
    path.chmod(0o644)
    path.write_bytes(b"%PDF-changed")
    assert quotes.verify_all(conn, s.archive_dir) == [("Angebot A-2026-001", "Prüfsumme stimmt nicht")]
    assert cli.main(["verify"]) == 1


@needs_pdftotext
def test_pdf_is_an_angebot_without_payment_terms(store):
    s, conn = store
    quote_id = issue_quote(s, conn)
    row = conn.execute("SELECT pdf_path FROM quotes WHERE id = ?", (quote_id,)).fetchone()
    text = " ".join(subprocess.run(["pdftotext", str(s.archive_dir / row["pdf_path"]), "-"],
                                   capture_output=True, text=True, check=True).stdout.split())
    assert "Angebot" in text and "Angebotsnummer A-2026-001" in text
    assert "Angebot gültig bis 16.10.2026" in text
    assert "Dieses Angebot gilt bis zum 16.10.2026." in text
    assert "Steuerbefreiung für Kleinunternehmer (§ 19 UStG)" in text
    for absent in ("Rechnung", "Zahlungsziel", "fällig", "Bankverbindung", "IBAN"):
        assert absent not in text


# ── Status ────────────────────────────────────────────────────────────────


def test_status_changes_are_logged_old_to_new(store):
    s, conn = store
    quote_id = issue_quote(s, conn)
    quotes.set_status(conn, quote_id, "accepted")
    assert quote_events(conn, quote_id)[-1]["detail"] == "Status: Offen → Angenommen"
    with pytest.raises(archive.ArchiveError, match="Grund"):
        quotes.set_status(conn, quote_id, "rejected")
    quotes.set_status(conn, quote_id, "rejected", "Kunde hat doch abgesagt")
    last = quote_events(conn, quote_id)[-1]
    assert last["action"] == "status:rejected"
    assert last["detail"] == "Status: Angenommen → Abgelehnt; Grund: „Kunde hat doch abgesagt“"
    with pytest.raises(archive.ArchiveError, match="bereits „Abgelehnt“"):
        quotes.set_status(conn, quote_id, "rejected", "nochmal")
    with pytest.raises(archive.ArchiveError, match="Unbekannter Status"):
        quotes.set_status(conn, quote_id, "paid")
    quotes.set_notes(conn, quote_id, "Rückruf am Montag")
    assert quote_events(conn, quote_id)[-1]["detail"] == "Notiz: – → „Rückruf am Montag“"
    assert chain.verify_chains(conn) == []


def test_reject_with_a_reason_from_open(store):
    s, conn = store
    quote_id = issue_quote(s, conn)
    quotes.set_status(conn, quote_id, "rejected", "Zu teuer")
    assert quote_events(conn, quote_id)[-1]["detail"] == "Status: Offen → Abgelehnt; Grund: „Zu teuer“"


def test_silent_status_change_breaks_verification(store):
    s, conn = store
    quote_id = issue_quote(s, conn)
    conn.execute("UPDATE quotes SET status = 'accepted' WHERE id = ?", (quote_id,))
    conn.commit()
    assert ("Angebot A-2026-001", "Datensatz ohne protokollierte Änderung verändert") in chain.verify_chains(conn)


def test_expired_is_only_displayed(store, logged_in):
    s, conn = store
    issued = date.today() - timedelta(days=40)
    quote_id = issue_quote(s, conn, number=f"A-{issued.year}-001", issue_date=issued.isoformat(),
                           service_from=issued.isoformat(),
                           valid_until=(issued + timedelta(days=30)).isoformat())
    row = conn.execute("SELECT * FROM quotes WHERE id = ?", (quote_id,)).fetchone()
    assert quotes.is_expired(row)
    html = logged_in.get(f"/quotes/{quote_id}").get_data(as_text=True)
    assert "Gültigkeit ist am" in html and "Abgelaufen" in html
    assert "Abgelaufen" in logged_in.get("/quotes").get_data(as_text=True)
    assert "A-" in logged_in.get("/quotes?status=overdue").get_data(as_text=True)
    # Viewing changed nothing: still open, no event besides the creation.
    assert conn.execute("SELECT status FROM quotes WHERE id = ?", (quote_id,)).fetchone()[0] == "open"
    assert [e["action"] for e in quote_events(conn, quote_id)] == ["created"]


# ── Sums and checks over invoices stay untouched ─────────────────────────


def test_quotes_never_touch_invoice_sums_or_checks(store, logged_in):
    s, conn = store
    year = date.today().year
    inv = issue_invoice(s, conn, number=f"{year}-001", issue_date=date.today().isoformat(),
                        service_from=date.today().isoformat())
    archive.set_status(conn, inv, "paid", date.today(), payment_method="bank")
    exp = expenses.store_upload(conn, s.expenses_dir, PNG, "a.png", s.retention_years)
    expenses.update_expense(conn, exp, expenses.parse_expense_form(
        {"vendor": "Bauhaus", "amount": "49,99", "expense_date": date.today().isoformat(), "status": "paid",
         "category": "Werkzeug", "paid_date": "", "invoice_number": "", "notes": "", "payment_method": "bank"}))

    def snapshot():
        return (expenses.cash_summary(conn, str(year)), expenses.cash_summary(conn),
                turnover.status(conn, None), turnover.status(conn, year),
                turnover.issue_problem(conn, None, date.today(), 100),
                archive.next_number(conn, year), archive.number_gaps(conn), archive.number_findings(conn),
                archive.lost_receipt_findings(conn), conn.execute("SELECT COUNT(*) FROM invoices").fetchone()[0])

    before = snapshot()
    # Big amounts in every status, with a gap in the quote range.
    for n, status in enumerate(("open", "accepted", "rejected", "expired"), start=1):
        quote_id = issue_quote(s, conn, number=f"A-{year}-{n * 2:03d}", number_override="1", number_reason="Test",
                               issue_date=date.today().isoformat(), service_from=date.today().isoformat(),
                               valid_until=date.today().isoformat(), item_amount="90.000,00")
        if status != "open":
            quotes.set_status(conn, quote_id, status)
    assert snapshot() == before
    after = logged_in.get("/invoices").get_data(as_text=True)
    assert "90.000,00" not in after and "Nummernkreis A-" not in after


# ── Migration ─────────────────────────────────────────────────────────────


def test_verify_passes_on_a_database_from_before_the_migration(env, monkeypatch):
    """`invoices verify` on the production database as it is before this migration: populated
    through today's write paths at the schema version just before, then migrated."""
    s = load_settings()
    conn = db.connect(s.db_path)
    number = next(i for i, (d, _) in enumerate(db.MIGRATIONS, start=1) if d == "quotes (Angebote) and their history")
    with monkeypatch.context() as m:
        m.setattr(db, "MIGRATIONS", db.MIGRATIONS[:number - 1])
        db.init_db(conn)
        inv = issue_invoice(s, conn)
        archive.set_status(conn, inv, "paid", date(2026, 9, 20), payment_method="bank")
        expenses.store_upload(conn, s.expenses_dir, PNG, "a.png", s.retention_years)
        system.control_run(conn, "verify", True, "ok")
        assert not quotes.table_exists(conn)
        # Checks that run on old databases (restore tests of old backups) must cope without the table.
        assert quotes.verify_all(conn, s.archive_dir) == [] and quotes.number_findings(conn) == []
        assert chain.verify_chains(conn) == []

    assert cli.main(["verify"]) == 0  # runs init_db, so this migrates
    assert db.schema_version(conn) == len(db.MIGRATIONS) >= number
    assert f"{number}: quotes (Angebote) and their history" in [r[0] for r in conn.execute(
        "SELECT detail FROM system_events WHERE action = 'schema_migration'")]
    assert chain.verify_chains(conn) == []
    issue_quote(s, conn)
    assert cli.main(["verify"]) == 0
    conn.close()


def test_backup_and_restore_test_cover_quotes(store):
    s, conn = store
    issue_quote(s, conn)
    path = backup.create_backup(s)
    assert "archive/angebote/2026/Angebot_A-2026-001_Nordlicht-Werkstatt-GmbH.pdf" in backup.verify_backup(path)["files"]
    assert "quote_events" in backup.verify_backup(path)["chain_heads"]
    assert "1 Angebote" in backup.restore_test(s, path)


# ── Web ───────────────────────────────────────────────────────────────────


def test_web_create_list_detail_status(logged_in, csrf, app):
    page = logged_in.get("/quotes/new").get_data(as_text=True)
    assert "Angebot gültig bis" in page and "payment_days" not in page
    assert 'href="/quotes"' in page  # navigation entry
    year = date.today().year
    form = quote_form(number=f"A-{year}-001", issue_date=date.today().isoformat(),
                      service_from=date.today().isoformat(),
                      valid_until=(date.today() + timedelta(days=30)).isoformat(), csrf_token=csrf)
    preview = logged_in.post("/quotes/preview", data=form)
    assert preview.status_code == 200 and preview.mimetype == "application/pdf"
    resp = logged_in.post("/quotes", data=form)
    assert resp.status_code == 302
    detail = logged_in.get(resp.headers["Location"]).get_data(as_text=True)
    assert f"Angebot A-{year}-001" in detail and "Offen" in detail
    assert "Entwicklung &amp; Beratung &lt;intern&gt;" in detail
    quote_id = int(resp.headers["Location"].rsplit("/", 1)[1])
    logged_in.post(f"/quotes/{quote_id}/status", data={"status": "accepted", "note": "", "csrf_token": csrf})
    detail = logged_in.get(f"/quotes/{quote_id}").get_data(as_text=True)
    assert "Status: Offen → Angenommen" in detail and "Status korrigieren" in detail
    listing = logged_in.get("/quotes").get_data(as_text=True)
    assert f"A-{year}-001" in listing and "Angenommen" in listing
    pdf = logged_in.get(f"/quotes/{quote_id}/pdf")
    assert pdf.data.startswith(b"%PDF-")
    # The invoice archive does not list it.
    assert f"A-{year}-001" not in logged_in.get("/invoices").get_data(as_text=True)


def test_web_form_errors_come_back_filled_in(logged_in, csrf):
    resp = logged_in.post("/quotes", data=quote_form(valid_until="2026-01-01", csrf_token=csrf))
    assert resp.status_code == 400
    html = resp.get_data(as_text=True)
    assert "nicht vor dem Angebotsdatum" in html and "Nordlicht Werkstatt GmbH" in html


def test_customer_autofill_offers_invoice_customers(store, logged_in):
    s, conn = store
    issue_invoice(s, conn)
    assert 'data-street="Hafenstraße 7"' in logged_in.get("/quotes/new").get_data(as_text=True)


def test_unknown_quote_is_404(logged_in):
    assert logged_in.get("/quotes/99").status_code == 404


def test_invoice_cannot_take_a_quote_number(store):
    s, conn = store
    issue_quote(s, conn, number="A-2026-001")
    with pytest.raises(archive.ArchiveError, match="bereits eine Angebotsnummer"):
        issue_invoice(s, conn, number="A-2026-001", number_override="1", number_reason="x")
    assert conn.execute("SELECT COUNT(*) FROM invoices").fetchone()[0] == 0


def test_dropped_quote_trigger_is_reported(store):
    s, conn = store
    issue_quote(s, conn)
    with conn:
        conn.execute("DROP TRIGGER quotes_immutable")
    assert chain.verify_chains(conn) == [("Datenbank", "Schutz-Trigger fehlt: quotes_immutable")]
    db.init_db(conn)
    assert chain.verify_chains(conn) == []
    assert db.last_system_event(conn, "trigger_missing")["detail"] == "quotes_immutable"


def test_quote_post_without_csrf_is_refused(logged_in):
    assert logged_in.post("/quotes", data=quote_form()).status_code == 400
    assert logged_in.post("/quotes/1/status", data={"status": "accepted"}).status_code == 400


# ── Export (Z3) ───────────────────────────────────────────────────────────


def test_year_export_carries_only_that_years_quotes_and_their_pdfs(store):
    s, conn = store
    old = issue_quote(s, conn, number="A-2025-001", issue_date="2025-12-30", service_from="2025-12-30",
                      valid_until="2026-01-30")
    new = issue_quote(s, conn)
    quotes.set_status(conn, old, "accepted")
    quotes.set_status(conn, new, "rejected")
    with zipfile.ZipFile(export.create_export(s, "2026")) as zf:
        rows = list(csv_rows(zf, "quotes"))
        assert [r["number"] for r in rows] == ["A-2026-001"]
        assert rows[0]["valid_until"] == "2026-10-16" and rows[0]["amount_eur"] == "700,00"
        assert {r["quote_id"] for r in csv_rows(zf, "quote_events")} == {str(new)}
        assert [n for n in zf.namelist() if n.startswith("archive/angebote/")] == [
            "archive/angebote/2026/Angebot_A-2026-001_Nordlicht-Werkstatt-GmbH.pdf"]
    with zipfile.ZipFile(export.create_export(s)) as zf:
        assert len(list(csv_rows(zf, "quotes"))) == 2
        assert len([n for n in zf.namelist() if n.startswith("archive/angebote/")]) == 2


def test_export_describes_quote_columns(store):
    s, conn = store
    issue_quote(s, conn)
    with zipfile.ZipFile(export.create_export(s)) as zf:
        root = ET.fromstring(zf.read("index.xml").split(b"\n", 2)[2])
    tables = {t.findtext("Name"): t for t in root.iter("Table")}
    assert tables["quotes"].findtext("Description").startswith("Angebote")
    columns = {c.findtext("Name"): c for c in tables["quotes"].iter()
               if c.tag in ("VariableColumn", "VariablePrimaryKey")}
    assert columns["number"].findtext("Description").startswith("Angebotsnummer")
    assert columns["issue_date"].findtext("Description") == "Angebotsdatum"
    assert "accepted = angenommen" in columns["status"].findtext("Description")
    assert columns["valid_until"].find("Date") is not None
    # Invoices keep their own wording.
    invoice_columns = {c.findtext("Name"): c.findtext("Description") for c in tables["invoices"].iter()
                       if c.tag in ("VariableColumn", "VariablePrimaryKey")}
    assert invoice_columns["number"] == "Rechnungsnummer"
    fk = tables["quote_events"].find(".//ForeignKey")
    assert fk.findtext("Name") == "quote_id" and fk.findtext("References") == "quotes"


@pytest.mark.skipif(not shutil.which("xmllint"), reason="xmllint not installed")
def test_export_with_quotes_stays_valid_against_the_dtd(store, tmp_path):
    from tests.test_export import test_index_xml_is_valid_against_the_official_dtd

    s, conn = store
    issue_quote(s, conn)
    test_index_xml_is_valid_against_the_official_dtd(store, tmp_path)


def csv_rows(zf, name):
    import csv
    import io

    return csv.DictReader(io.StringIO(zf.read(f"{name}.csv").decode("utf-8"), newline=""), delimiter=";")

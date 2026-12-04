"""Angebote part B, issue #24: an accepted quote becomes an invoice through the normal invoice
form, linked both ways (invoices.from_quote_id) and logged in both histories."""

import shutil
import sqlite3
import xml.etree.ElementTree as ET
import zipfile
from datetime import date, timedelta

import pytest

from invoices import archive, chain, cli, db, export, quotes, turnover
from invoices.config import load_sender, load_settings
from tests.conftest import invoice_form
from tests.test_quotes import PNG, csv_rows, issue_invoice, issue_quote, quote_events, store  # noqa: F401


def invoice_from(s, conn, quote_id, **kw):
    return issue_invoice(s, conn, from_quote=str(quote_id), **kw)


def accepted_quote(s, conn, **kw):
    quote_id = issue_quote(s, conn, **kw)
    quotes.set_status(conn, quote_id, "accepted")
    return quote_id


def invoice_events(conn, invoice_id):
    return conn.execute("SELECT action, detail FROM events WHERE invoice_id = ? ORDER BY id",
                        (invoice_id,)).fetchall()


# ── Link and histories ────────────────────────────────────────────────────


def test_invoice_from_accepted_quote_is_linked_and_logged_both_ways(store):
    s, conn = store
    quote_id = accepted_quote(s, conn)
    invoice_id = invoice_from(s, conn, quote_id)
    inv = conn.execute("SELECT * FROM invoices WHERE id = ?", (invoice_id,)).fetchone()
    # Own number from the invoice range, the normal invoice in every other respect.
    assert inv["number"] == "2026-001" and inv["from_quote_id"] == quote_id and inv["kind"] == ""
    created = invoice_events(conn, invoice_id)[0]
    assert created["action"] == "created" and "Aus Angebot A-2026-001" in created["detail"]
    assert "Angebotssumme" not in created["detail"]  # same total
    assert quote_events(conn, quote_id)[-1]["action"] == "invoiced"
    assert quote_events(conn, quote_id)[-1]["detail"] == "Rechnung 2026-001"
    assert quotes.invoices_of(conn, quote_id)[0]["number"] == "2026-001"
    assert chain.verify_chains(conn) == []


def test_different_total_is_recorded_without_a_reason(store):
    s, conn = store
    quote_id = accepted_quote(s, conn)
    invoice_id = invoice_from(s, conn, quote_id, amount="820,50")
    detail = invoice_events(conn, invoice_id)[0]["detail"]
    assert "Angebotssumme 700,00 €, Rechnungssumme 820,50 €" in detail


@pytest.mark.parametrize("status", ["open", "rejected", "expired"])
def test_only_an_accepted_quote_can_be_invoiced(store, status):
    s, conn = store
    quote_id = issue_quote(s, conn)
    if status != "open":
        quotes.set_status(conn, quote_id, status)
    with pytest.raises(archive.ArchiveError, match="nur ein angenommenes Angebot"):
        invoice_from(s, conn, quote_id)
    assert conn.execute("SELECT COUNT(*) FROM invoices").fetchone()[0] == 0
    assert [e["action"] for e in quote_events(conn, quote_id)][-1] != "invoiced"


def test_unknown_quote_is_refused(store):
    s, conn = store
    with pytest.raises(archive.ArchiveError, match="Angebot nicht gefunden"):
        invoice_from(s, conn, 99)
    with pytest.raises(archive.ArchiveError, match="Unbekanntes Angebot"):
        invoice_from(s, conn, "x")


def test_second_invoice_only_after_the_first_is_cancelled(store):
    s, conn = store
    sender = load_sender(s.sender_file)
    quote_id = accepted_quote(s, conn)
    first = invoice_from(s, conn, quote_id)
    with pytest.raises(archive.ArchiveError, match="bereits die Rechnung 2026-001"):
        invoice_from(s, conn, quote_id, number="2026-002")
    # A Stornorechnung (2026-002) cancels the first; then the quote can be invoiced again.
    archive.cancel_invoice(conn, s.archive_dir, first, "Falscher Leistungszeitraum", sender, s.retention_years,
                           issue_date=date(2026, 9, 17))
    second = invoice_from(s, conn, quote_id, number="2026-003")
    assert [r["number"] for r in quotes.invoices_of(conn, quote_id)] == ["2026-001", "2026-003"]
    assert [e["detail"] for e in quote_events(conn, quote_id) if e["action"] == "invoiced"] == [
        "Rechnung 2026-001", "Rechnung 2026-003"]
    # The Stornorechnung itself is not linked to the quote.
    assert conn.execute("SELECT from_quote_id FROM invoices WHERE number = '2026-002'").fetchone()[0] is None
    assert second and chain.verify_chains(conn) == []


def test_unsent_cancelled_invoice_cannot_be_reopened_next_to_its_successor(store):
    s, conn = store
    quote_id = accepted_quote(s, conn)
    first = invoice_from(s, conn, quote_id)
    archive.cancel_unsent(conn, first, "Tippfehler")
    invoice_from(s, conn, quote_id, number="2026-002")
    with pytest.raises(archive.ArchiveError, match="bereits die Rechnung 2026-002"):
        archive.set_status(conn, first, "open")
    assert conn.execute("SELECT status FROM invoices WHERE id = ?", (first,)).fetchone()[0] == "cancelled"


def test_turnover_check_applies(store):
    """A quote never counts toward the limit, but the invoice made from it is checked like any other."""
    s, conn = store
    quote_id = accepted_quote(s, conn, amount="30000,00")
    assert turnover.issue_problem(conn, 2026, date(2026, 9, 16), 0) is None
    inp = archive.parse_invoice_form(invoice_form(amount="30000,00", from_quote=str(quote_id)))
    with pytest.raises(archive.ArchiveError, match="Trotz Umsatzgrenze"):
        archive.issue_invoice(conn, s.archive_dir, inp, load_sender(s.sender_file), s.retention_years,
                              founding_year=2026)
    assert quotes.invoices_of(conn, quote_id) == []
    assert [e["action"] for e in quote_events(conn, quote_id)] == ["created", "status:accepted"]


def test_link_is_immutable_and_checked_by_the_database(store):
    s, conn = store
    quote_id = accepted_quote(s, conn)
    other = issue_quote(s, conn, number="A-2026-002")
    invoice_id = invoice_from(s, conn, quote_id)
    plain = issue_invoice(s, conn, number="2026-002")
    with pytest.raises(sqlite3.IntegrityError, match="immutable"):
        with conn:
            conn.execute("UPDATE invoices SET from_quote_id = NULL WHERE id = ?", (invoice_id,))
    with pytest.raises(sqlite3.IntegrityError, match="immutable"):
        with conn:
            conn.execute("UPDATE invoices SET from_quote_id = ? WHERE id = ?", (quote_id, plain))
    # Bypassing the Python check: the trigger refuses a link to a quote that is not accepted.
    row = dict(conn.execute("SELECT * FROM invoices WHERE id = ?", (plain,)).fetchone())
    row.update(id=None, number="2026-099", pdf_path="x.pdf", from_quote_id=other)
    with pytest.raises(sqlite3.IntegrityError, match="accepted one"):
        with conn:
            conn.execute(f"INSERT INTO invoices ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})",
                         tuple(row.values()))


# ── Migration ─────────────────────────────────────────────────────────────

MIGRATION = "invoices: link to the quote they were created from"


def test_verify_passes_on_a_database_from_before_the_migration(env, monkeypatch):
    """`invoices verify` on a database as it is before this migration, with invoices (paid and
    cancelled), a Stornorechnung and quotes in all their histories, then migrated."""
    s = load_settings()
    conn = db.connect(s.db_path)
    number = next(i for i, (d, _) in enumerate(db.MIGRATIONS, start=1) if d == MIGRATION)
    sender = load_sender(s.sender_file)
    with monkeypatch.context() as m:
        m.setattr(db, "MIGRATIONS", db.MIGRATIONS[:number - 1])
        db.init_db(conn)
        assert "from_quote_id" not in db._columns(conn, "invoices")
        inv = issue_invoice(s, conn)
        archive.set_status(conn, inv, "paid", date(2026, 9, 20), payment_method="bank")
        other = issue_invoice(s, conn, number="2026-002")
        archive.cancel_invoice(conn, s.archive_dir, other, "Testgrund", sender, s.retention_years,
                               issue_date=date(2026, 9, 18))
        quote_id = accepted_quote(s, conn)
        assert quotes.invoices_of(conn, quote_id) == []
        assert chain.verify_chains(conn) == []
        states = {r["id"]: db.record_state_hash(conn, "invoices", r["id"]) for r in conn.execute(
            "SELECT id FROM invoices")}

    assert cli.main(["verify"]) == 0  # runs init_db, so this migrates
    assert db.schema_version(conn) == len(db.MIGRATIONS) >= number
    assert f"{number}: {MIGRATION}" in [r[0] for r in conn.execute(
        "SELECT detail FROM system_events WHERE action = 'schema_migration'")]
    # The NULL column leaves every record hash as it was.
    assert {i: db.record_state_hash(conn, "invoices", i) for i in states} == states
    assert chain.verify_chains(conn) == []
    invoice_from(s, conn, quote_id, number="2026-004")
    assert cli.main(["verify"]) == 0
    conn.close()


# ── Web ───────────────────────────────────────────────────────────────────


def _accepted_via_web(logged_in, csrf, **kw):
    today = date.today()
    form = {
        "number": f"A-{today.year}-001", "issue_date": today.isoformat(), "service_from": today.isoformat(),
        "service_to": (today + timedelta(days=10)).isoformat(),
        "valid_until": (today + timedelta(days=30)).isoformat(),
        "customer_name": "Nordlicht Werkstatt GmbH", "customer_street": "Hafenstraße 7",
        "customer_city": "24103 Kiel", "item_title": ["Beratung", "Hosting"], "item_description": ["Workshop", ""],
        "item_amount": ["1.200,00", "80,50"], "csrf_token": csrf, **kw,
    }
    resp = logged_in.post("/quotes", data=form)
    assert resp.status_code == 302, resp.get_data(as_text=True)
    quote_id = int(resp.headers["Location"].rsplit("/", 1)[1])
    return quote_id


def test_web_prefills_the_invoice_form_and_links_both_pages(logged_in, csrf):
    today = date.today()
    quote_id = _accepted_via_web(logged_in, csrf)
    page = logged_in.get(f"/quotes/{quote_id}").get_data(as_text=True)
    assert "In Rechnung übernehmen" not in page  # still open
    assert logged_in.get(f"/invoices/new?quote={quote_id}").status_code == 302
    logged_in.post(f"/quotes/{quote_id}/status", data={"status": "accepted", "csrf_token": csrf})
    page = logged_in.get(f"/quotes/{quote_id}").get_data(as_text=True)
    assert f'href="/invoices/new?quote={quote_id}"' in page

    form_page = logged_in.get(f"/invoices/new?quote={quote_id}").get_data(as_text=True)
    assert f'name="from_quote" value="{quote_id}"' in form_page
    assert f"Aus Angebot <a href=\"/quotes/{quote_id}\">A-{today.year}-001</a>" in form_page
    assert 'value="1.200,00"' in form_page and 'value="80,50"' in form_page and ">Workshop</textarea>" in form_page
    assert f'name="service_to" type="date" value="{(today + timedelta(days=10)).isoformat()}"' in form_page
    assert f'name="number" value="{today.year}-001"' in form_page  # invoice range, not the quote's
    assert 'data-quote-cents="128050"' in form_page
    # Nothing is issued before the form is submitted.
    assert "aus diesem Angebot erstellt" not in logged_in.get(f"/quotes/{quote_id}").get_data(as_text=True)
    assert f"{today.year}-001" not in logged_in.get("/invoices").get_data(as_text=True)

    data = {"number": f"{today.year}-001", "issue_date": today.isoformat(), "service_from": today.isoformat(),
            "service_to": "", "payment_days": "14", "customer_name": "Nordlicht Werkstatt GmbH",
            "customer_street": "Hafenstraße 7", "customer_city": "24103 Kiel", "item_title": ["Beratung"],
            "item_description": [""], "item_amount": ["1.000,00"], "from_quote": str(quote_id), "csrf_token": csrf}
    resp = logged_in.post("/invoices", data=data, follow_redirects=True)
    html = resp.get_data(as_text=True)
    assert f"Rechnung {today.year}-001" in html and f"Aus Angebot <a href=\"/quotes/{quote_id}\">" in html
    assert "weicht vom Angebot ab" in html  # non-blocking hint after creation
    quote_page = logged_in.get(f"/quotes/{quote_id}").get_data(as_text=True)
    assert f"{today.year}-001</a>" in quote_page and "In Rechnung übernommen" in quote_page
    assert f'href="/invoices/new?quote={quote_id}"' not in quote_page
    # A second attempt is sent back to the quote with the reason.
    resp = logged_in.get(f"/invoices/new?quote={quote_id}", follow_redirects=True)
    assert "bereits die Rechnung" in resp.get_data(as_text=True)


def test_web_form_error_keeps_the_quote(logged_in, csrf):
    quote_id = _accepted_via_web(logged_in, csrf)
    logged_in.post(f"/quotes/{quote_id}/status", data={"status": "accepted", "csrf_token": csrf})
    resp = logged_in.post("/invoices", data={"from_quote": str(quote_id), "csrf_token": csrf,
                                             "customer_name": "Nordlicht Werkstatt GmbH"})
    assert resp.status_code == 400
    html = resp.get_data(as_text=True)
    assert f'name="from_quote" value="{quote_id}"' in html and "Aus Angebot" in html


def test_unknown_quote_in_the_form_url(logged_in):
    resp = logged_in.get("/invoices/new?quote=99")
    assert resp.status_code == 302 and resp.headers["Location"].endswith("/quotes")


# ── Export ────────────────────────────────────────────────────────────────


def test_export_describes_and_links_from_quote_id(store):
    s, conn = store
    quote_id = accepted_quote(s, conn)
    invoice_from(s, conn, quote_id)
    with zipfile.ZipFile(export.create_export(s)) as zf:
        root = ET.fromstring(zf.read("index.xml").split(b"\n", 2)[2])
        rows = list(csv_rows(zf, "invoices"))
        assert "invoices.from_quote_id     -> quotes.id" in zf.read("README.txt").decode()
    assert rows[0]["from_quote_id"] == str(quote_id)
    tables = {t.findtext("Name"): t for t in root.iter("Table")}
    keys = [(fk.findtext("Name"), fk.findtext("References")) for fk in tables["invoices"].iter("ForeignKey")]
    assert keys == [("cancels_invoice_id", "invoices"), ("from_quote_id", "quotes")]
    column = next(c for c in tables["invoices"].iter("VariableColumn") if c.findtext("Name") == "from_quote_id")
    assert "Verweis auf quotes.id" in column.findtext("Description") and column.find("Numeric") is not None


def test_year_export_carries_the_older_quote_of_an_invoice(store):
    s, conn = store
    quote_id = accepted_quote(s, conn, number="A-2025-001", issue_date="2025-12-20", service_from="2026-01-05",
                              valid_until="2026-01-31")
    issue_quote(s, conn, number="A-2025-002", issue_date="2025-12-21", service_from="2025-12-21",
                valid_until="2026-01-31")
    invoice_from(s, conn, quote_id, number="2027-001", issue_date="2027-01-10", service_from="2027-01-05")
    with zipfile.ZipFile(export.create_export(s, "2027")) as zf:
        assert [r["number"] for r in csv_rows(zf, "quotes")] == ["A-2025-001"]
        assert {r["quote_id"] for r in csv_rows(zf, "quote_events")} == {str(quote_id)}
        assert "archive/angebote/2025/Angebot_A-2025-001_Nordlicht-Werkstatt-GmbH.pdf" in zf.namelist()


@pytest.mark.skipif(not shutil.which("xmllint"), reason="xmllint not installed")
def test_export_with_linked_invoice_stays_valid_against_the_dtd(store, tmp_path):
    from tests.test_export import test_index_xml_is_valid_against_the_official_dtd

    s, conn = store
    # The reused test issues 2026-001 itself.
    invoice_from(s, conn, accepted_quote(s, conn), number="2026-002", number_override="1", number_reason="Test")
    test_index_xml_is_valid_against_the_official_dtd(store, tmp_path)


# ── Review fixes: customer, quote status, database rules ─────────────────


def test_invoice_for_another_customer_is_refused(store):
    s, conn = store
    quote_id = accepted_quote(s, conn)
    with pytest.raises(archive.ArchiveError, match="nicht an „Möwe & Söhne KG“"):
        invoice_from(s, conn, quote_id, customer_name="Möwe & Söhne KG")
    assert quotes.invoices_of(conn, quote_id) == []
    # Surrounding whitespace is not a different customer.
    invoice_id = invoice_from(s, conn, quote_id, customer_name="  Nordlicht Werkstatt GmbH ")
    assert "Anschrift" not in invoice_events(conn, invoice_id)[0]["detail"]


def test_different_address_is_allowed_and_recorded(store):
    s, conn = store
    quote_id = accepted_quote(s, conn)
    invoice_id = invoice_from(s, conn, quote_id, customer_street="Kaistraße 1", customer_city="24103 Kiel")
    detail = invoice_events(conn, invoice_id)[0]["detail"]
    assert ("Anschrift im Angebot „Hafenstraße 7, 24103 Kiel“, Anschrift der Rechnung „Kaistraße 1, 24103 Kiel“"
            in detail)


@pytest.mark.parametrize("status", ["open", "rejected", "expired"])
def test_invoiced_quote_stays_accepted(store, status):
    s, conn = store
    quote_id = accepted_quote(s, conn)
    invoice_id = invoice_from(s, conn, quote_id)
    with pytest.raises(archive.ArchiveError, match="bleibt „Angenommen“"):
        quotes.set_status(conn, quote_id, status, "Kunde zieht zurück")
    # The database refuses it too, should the program check be bypassed.
    with pytest.raises(sqlite3.IntegrityError, match="stays accepted"):
        with conn:
            conn.execute("UPDATE quotes SET status = ? WHERE id = ?", (status, quote_id))
    # Once the invoice is cancelled, the quote status can be corrected again.
    archive.cancel_unsent(conn, invoice_id, "Auftrag storniert")
    quotes.set_status(conn, quote_id, status, "Kunde zieht zurück")
    assert chain.verify_chains(conn) == []


def test_database_refuses_a_second_counting_invoice_and_a_reopening(store):
    s, conn = store
    quote_id = accepted_quote(s, conn)
    first = invoice_from(s, conn, quote_id)
    row = dict(conn.execute("SELECT * FROM invoices WHERE id = ?", (first,)).fetchone())
    row.update(id=None, number="2026-099", pdf_path="x.pdf")
    insert = f"INSERT INTO invoices ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})"
    with pytest.raises(sqlite3.IntegrityError, match="already has an invoice"):
        with conn:
            conn.execute(insert, tuple(row.values()))
    archive.cancel_unsent(conn, first, "Tippfehler")
    invoice_from(s, conn, quote_id, number="2026-002")
    with pytest.raises(sqlite3.IntegrityError, match="already has an invoice"):
        with conn:
            conn.execute("UPDATE invoices SET status = 'open' WHERE id = ?", (first,))


def test_storno_of_a_linked_invoice_frees_the_quote(store):
    s, conn = store
    sender = load_sender(s.sender_file)
    quote_id = accepted_quote(s, conn)
    first = invoice_from(s, conn, quote_id)
    archive.set_status(conn, first, "paid", date(2026, 9, 20), payment_method="bank")
    storno = archive.cancel_invoice(conn, s.archive_dir, first, "Falscher Betrag", sender, s.retention_years,
                                    issue_date=date(2026, 9, 21))
    assert conn.execute("SELECT kind, from_quote_id FROM invoices WHERE id = ?", (storno,)).fetchone()[:] == (
        "cancellation", None)
    assert quotes.invoice_problem(conn, quote_id) is None
    invoice_from(s, conn, quote_id, number="2026-003", issue_date="2026-09-21")
    assert chain.verify_chains(conn) == []


@pytest.mark.parametrize("column, value", [
    ("number", "'2026-900'"), ("amount_cents", "1"), ("kind", "'cancellation'"), ("cancels_invoice_id", "1"),
    ("payload_json", "'{}'"), ("created_at", "'2000-01-01'"), ("issue_date", "'2026-01-01'"),
    ("customer_name", "'X'"), ("pdf_sha256", "'0'"), ("retain_until", "'2099-12-31'"), ("from_quote_id", "NULL"),
])
def test_recreated_immutability_trigger_keeps_the_old_columns(store, column, value):
    s, conn = store
    invoice_id = invoice_from(s, conn, accepted_quote(s, conn))
    with pytest.raises(sqlite3.IntegrityError, match="immutable"):
        with conn:
            conn.execute(f"UPDATE invoices SET {column} = {value} WHERE id = ?", (invoice_id,))


@pytest.mark.parametrize("name", ["invoices_quote_reference", "invoices_quote_single",
                                  "invoices_quote_single_reopen", "quotes_invoiced_stay_accepted"])
def test_dropped_link_trigger_is_reported_and_restored(store, name):
    s, conn = store
    with conn:
        conn.execute(f"DROP TRIGGER {name}")
    assert chain.verify_chains(conn) == [("Datenbank", f"Schutz-Trigger fehlt: {name}")]
    db.init_db(conn)
    assert chain.verify_chains(conn) == []

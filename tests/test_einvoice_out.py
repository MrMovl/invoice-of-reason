"""Outgoing e-invoices, build step 1 (docs/EINVOICE-ISSUE.md): the CII XML builder, the form and
sender data it needs, and the `einvoice` column."""

import json
import os
import sqlite3
from dataclasses import replace
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

from invoices import archive, chain, cli, db, einvoice, einvoice_out
from invoices.config import ConfigError, load_sender, load_settings
from invoices.pdf import SMALL_BUSINESS_NOTE, InvoiceData, LineItem, Sender
from tests.conftest import csrf_from, invoice_form

GOLDEN = Path(__file__).parent / "fixtures" / "einvoice_out"
LEITWEG = "04011000-12345-03"  # valid check digits (ISO 7064 MOD 97-10)


@pytest.fixture
def enabled(monkeypatch):
    monkeypatch.setattr(einvoice_out, "ISSUING_ENABLED", True)


@pytest.fixture
def store(env):
    s = load_settings()
    conn = db.connect(s.db_path)
    db.init_db(conn)
    yield s, conn
    conn.close()


def issue(s, conn, sender=None, **kw):
    return archive.issue_invoice(conn, s.archive_dir, archive.parse_invoice_form(invoice_form(**kw)),
                                 sender or load_sender(s.sender_file), s.retention_years)


def payload(conn, invoice_id):
    return json.loads(conn.execute("SELECT payload_json FROM invoices WHERE id = ?", (invoice_id,)).fetchone()[0])


def einvoice_form(**kw):
    return {"einvoice": "1", "buyer_country": "DE", **kw}


def two_positions(**kw):
    return {"item_title": ["Workshop Datenbankdesign", "Nacharbeit"],
            "item_description": ["2 Tage vor Ort\ninkl. Unterlagen", ""],
            "item_amount": ["1.800,00", "240,50"], **kw}


def check_golden(name: str, xml: bytes) -> None:
    """Compare with tests/fixtures/einvoice_out/NAME; INVOICES_UPDATE_GOLDEN=1 rewrites it."""
    path = GOLDEN / name
    if os.environ.get("INVOICES_UPDATE_GOLDEN"):
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(xml)
    assert xml == path.read_bytes(), f"{name} differs from the golden file"


# ── Golden XML from the real code path ──────────────────────────────────────

def test_invoice_en16931_with_a_service_period(store, enabled):
    s, conn = store
    inv = issue(s, conn, **einvoice_form(), **two_positions(service_from="2026-09-01", service_to="2026-09-15"))
    xml = einvoice_out.from_payload(payload(conn, inv))
    check_golden("invoice-en16931.xml", xml)
    assert conn.execute("SELECT einvoice FROM invoices WHERE id = ?", (inv,)).fetchone()[0] == "en16931"

    parsed = einvoice.parse(xml)
    assert (parsed.syntax, parsed.type_code, parsed.number) == ("CII", "380", "2026-001")
    assert parsed.payable == parsed.net_total == Decimal("2040.50") and parsed.tax_total == Decimal("0.00")
    assert parsed.vat_categories == ("E",) and parsed.seller_country == "DE"
    text = xml.decode()
    assert "urn:cen.eu:en16931:2017</ram:ID>" in text and "xrechnung" not in text
    assert "<ram:BillingSpecifiedPeriod>" in text and "ActualDeliverySupplyChainEvent" not in text
    assert "<ram:ExemptionReasonCode>" not in text  # no VATEX code for § 19
    assert f"<ram:Content>{SMALL_BUSINESS_NOTE}</ram:Content>" in text and "<ram:SubjectCode>REG</ram:SubjectCode>" in text
    # BT-29 repeats the Steuernummer (BR-CO-26), BT-32 carries it with scheme FC.
    assert "<ram:ID>12/345/67890</ram:ID>" in text and '<ram:ID schemeID="FC">12/345/67890</ram:ID>' in text


def test_invoice_xrechnung_with_buyer_reference(store, enabled):
    s, conn = store
    inv = issue(s, conn, **einvoice_form(buyer_reference=LEITWEG, buyer_email="rechnung@kiel.example"))
    xml = einvoice_out.from_payload(payload(conn, inv))
    check_golden("invoice-xrechnung.xml", xml)
    assert conn.execute("SELECT einvoice FROM invoices WHERE id = ?", (inv,)).fetchone()[0] == "xrechnung"
    text = xml.decode()
    assert einvoice_out.GUIDELINES["xrechnung"] in text
    assert f"<ram:BuyerReference>{LEITWEG}</ram:BuyerReference>" in text
    assert '<ram:URIID schemeID="EM">rechnung@kiel.example</ram:URIID>' in text
    assert "<ram:CompleteNumber>+49 30 1234567</ram:CompleteNumber>" in text
    assert "<ram:PostcodeCode>24103</ram:PostcodeCode>" in text and "<ram:CityName>Kiel</ram:CityName>" in text
    assert "<ram:ActualDeliverySupplyChainEvent>" in text  # a single service date is BT-72


def test_stornorechnung_is_type_384_with_reference_and_negative_quantity(store, enabled):
    s, conn = store
    inv = issue(s, conn, **einvoice_form(buyer_reference=LEITWEG, buyer_email="rechnung@kiel.example"))
    archive.set_status(conn, inv, "paid", date(2026, 9, 20), payment_method="bank")
    doc = archive.cancel_invoice(conn, s.archive_dir, inv, "Leistung storniert", load_sender(s.sender_file),
                                 s.retention_years, issue_date=date(2026, 9, 25))
    row = conn.execute("SELECT * FROM invoices WHERE id = ?", (doc,)).fetchone()
    assert (row["kind"], row["einvoice"]) == ("cancellation", "xrechnung")
    xml = einvoice_out.from_payload(payload(conn, doc))
    check_golden("storno-xrechnung.xml", xml)
    parsed = einvoice.parse(xml)
    assert parsed.type_code == "384" and parsed.payable == Decimal("-700.00")
    assert parsed.lines[0].quantity == Decimal("-1") and parsed.lines[0].net == Decimal("-700.00")  # line total
    text = xml.decode()
    assert "<ram:ChargeAmount>700.00</ram:ChargeAmount>" in text  # BR-27: the price stays positive
    assert "<ram:IssuerAssignedID>2026-001</ram:IssuerAssignedID>" in text
    assert '<qdt:DateTimeString format="102">20260916</qdt:DateTimeString>' in text
    assert "Storno der Rechnung Nr. 2026-001 vom 16.09.2026" in text
    assert "Erstattung des bezahlten Betrags." in text and "<ram:TypeCode>1</ram:TypeCode>" in text
    assert "IBANID" not in text
    assert chain.verify_chains(conn) == []


def test_stornorechnung_of_a_plain_invoice_stays_plain(store):
    s, conn = store
    inv = issue(s, conn)
    doc = archive.cancel_invoice(conn, s.archive_dir, inv, "Grund", load_sender(s.sender_file),
                                 s.retention_years, issue_date=date(2026, 9, 25))
    assert conn.execute("SELECT einvoice FROM invoices WHERE id = ?", (doc,)).fetchone()[0] == ""
    assert "einvoice" not in payload(conn, doc) and einvoice_out.from_payload(payload(conn, doc)) is None


def test_plain_invoice_payload_is_unchanged(store):
    s, conn = store
    inv = issue(s, conn)
    p = payload(conn, inv)
    assert "einvoice" not in p and einvoice_out.from_payload(p) is None
    assert conn.execute("SELECT einvoice FROM invoices WHERE id = ?", (inv,)).fetchone()[0] == ""


def test_output_is_deterministic_and_rebuilt_from_the_snapshot(store, enabled):
    s, conn = store
    sender = load_sender(s.sender_file)
    inp = archive.parse_invoice_form(invoice_form(**einvoice_form()))
    direct = einvoice_out.build(inp.to_invoice_data(), sender, inp.einvoice)
    assert direct == einvoice_out.build(inp.to_invoice_data(), sender, inp.einvoice)
    inv = archive.issue_invoice(conn, s.archive_dir, inp, sender, s.retention_years)
    # A later change of sender.toml does not change the XML of an issued invoice.
    assert einvoice_out.from_payload(payload(conn, inv)) == direct


def test_vat_id_is_seller_identifier_and_registration():
    sender = Sender(name="E", tagline="", street="Musterweg 1", city="12345 Musterstadt", email="a@b.de",
                    website="", tax_number="12/345/67890", iban="DE02 1203 0000 0000 2020 51", bic="BYLADEM1001",
                    account_holder="E", vat_id="DE123456789")
    data = InvoiceData(number="2026-001", issue_date=date(2026, 9, 16), service_date="16.09.2026",
                       due_date=date(2026, 9, 30), payment_days=14, customer_name="K", customer_street="Ring 1",
                       customer_city="1010 Wien", items=(LineItem("T", "", Decimal("10.00")),))
    options = einvoice_out.Options(profile="en16931", service_from=date(2026, 9, 16), buyer_country="AT")
    text = einvoice_out.build(data, sender, options).decode()
    assert "<ram:ID>DE123456789</ram:ID>" in text and '<ram:ID schemeID="VA">DE123456789</ram:ID>' in text
    assert '<ram:ID schemeID="FC">12/345/67890</ram:ID>' in text
    assert "<ram:PostcodeCode>1010</ram:PostcodeCode>" in text and "<ram:CountryID>AT</ram:CountryID>" in text
    assert "TelephoneUniversalCommunication" not in text  # no phone configured


def test_split_city():
    assert einvoice_out.split_city("24103 Kiel") == ("24103", "Kiel")
    assert einvoice_out.split_city("Kiel") == ("", "Kiel")
    assert einvoice_out.split_city("1010 Wien", "AT") == ("1010", "Wien")
    assert einvoice_out.split_city("1010 Wien") == ("", "1010 Wien")


def test_leitweg_check_digits():
    assert einvoice_out.leitweg_check_digits("04011000", "1234512345") == 6
    assert einvoice_out.leitweg_check_digits("04011000", "12345") == 3


# ── Form validation ───────────────────────────────────────────────────────

def test_issuing_is_off_until_the_hybrid_pdf_is_archived():
    assert einvoice_out.ISSUING_ENABLED is False
    with pytest.raises(archive.ArchiveError, match="noch nicht erzeugt"):
        archive.parse_invoice_form(invoice_form(**einvoice_form()))
    # Without the checkbox the e-invoice fields are ignored.
    assert archive.parse_invoice_form(invoice_form(buyer_reference="x")).einvoice is None


@pytest.mark.parametrize("fields, message", [
    ({"buyer_country": "XX"}, "Land des Kunden: „XX“ ist kein Ländercode"),
    ({"buyer_reference": "04011000-12345-34"}, "Prüfziffer stimmt nicht"),
    ({"buyer_reference": "x" * 101}, "zu lang"),
    ({"buyer_reference": LEITWEG}, "XRechnung ist die E-Mail-Adresse des Kunden nötig"),
    ({"buyer_reference": LEITWEG, "buyer_email": "keine-adresse"}, "keine gültige E-Mail-Adresse"),
    ({"customer_city": "Kiel"}, "mit Postleitzahl angegeben"),
    ({"buyer_country": "AT", "customer_city": "Wien"}, "mit Postleitzahl angegeben"),
])
def test_form_errors(enabled, fields, message):
    with pytest.raises(archive.ArchiveError, match=message):
        archive.parse_invoice_form(invoice_form(**einvoice_form(**fields)))


def test_form_values_are_normalized(enabled):
    opts = archive.parse_invoice_form(invoice_form(**einvoice_form(
        buyer_country=" at ", customer_city="1010 Wien", buyer_reference=" Bestellung  4711 ",
        buyer_email=" rechnung@firma.example ", service_from="2026-09-16", service_to="2026-09-16"))).einvoice
    assert (opts.profile, opts.buyer_country, opts.buyer_reference, opts.buyer_email) == (
        "xrechnung", "AT", "Bestellung 4711", "rechnung@firma.example")
    assert opts.service_to is None  # one day is a date, not a period
    assert archive.parse_invoice_form(invoice_form(**einvoice_form(buyer_country=""))).einvoice.buyer_country == "DE"


def test_sender_data_is_checked_when_issuing(store, enabled):
    s, conn = store
    no_phone = replace(load_sender(s.sender_file), phone="")
    with pytest.raises(archive.ArchiveError, match="Telefonnummer nötig"):
        issue(s, conn, sender=no_phone, **einvoice_form(buyer_reference=LEITWEG, buyer_email="a@b.de"))
    # A ZUGFeRD invoice without XRechnung needs no phone.
    issue(s, conn, sender=no_phone, **einvoice_form())
    bad_city = replace(load_sender(s.sender_file), city="Musterstadt")
    with pytest.raises(archive.ArchiveError, match="PLZ und Ort müssen"):
        issue(s, conn, sender=bad_city, number="2026-002", **einvoice_form())
    assert conn.execute("SELECT COUNT(*) FROM invoices").fetchone()[0] == 1


def test_web_form_hides_the_fields_while_issuing_is_off(logged_in):
    assert 'name="einvoice"' not in logged_in.get("/invoices/new").get_data(as_text=True)


def test_web_form_shows_german_errors_and_keeps_input(logged_in, enabled):
    page = logged_in.get("/invoices/new").get_data(as_text=True)
    assert 'name="einvoice"' in page and 'name="buyer_reference"' in page
    resp = logged_in.post("/invoices", data={**invoice_form(**einvoice_form(buyer_reference=LEITWEG)),
                                             "csrf_token": csrf_from(page)})
    body = resp.get_data(as_text=True)
    assert resp.status_code == 400
    assert "Für eine XRechnung ist die E-Mail-Adresse des Kunden nötig." in body
    assert f'value="{LEITWEG}"' in body and "checked" in body


def test_web_creates_an_e_invoice_shows_it_and_copies_it(logged_in, enabled, app):
    page = logged_in.get("/invoices/new").get_data(as_text=True)
    resp = logged_in.post("/invoices", data={**invoice_form(**einvoice_form(
        buyer_reference=LEITWEG, buyer_email="rechnung@kiel.example")), "csrf_token": csrf_from(page)})
    assert resp.status_code == 302
    detail = logged_in.get(resp.headers["Location"]).get_data(as_text=True)
    assert "E-Rechnung" in detail and "XRechnung" in detail and LEITWEG in detail
    invoice_id = int(resp.headers["Location"].rstrip("/").rsplit("/", 1)[1])
    copy = logged_in.get(f"/invoices/new?from={invoice_id}").get_data(as_text=True)
    assert f'value="{LEITWEG}"' in copy and 'value="rechnung@kiel.example"' in copy


# ── Sender configuration ──────────────────────────────────────────────────

SENDER_TOML = """[sender]
name = "E"
tagline = "T"
street = "Musterweg 1"
city = "12345 Musterstadt"
email = "a@b.de"
website = "b.de"
tax_number = "12/345/67890"
iban = "DE02 1203 0000 0000 2020 51"
bic = "BYLADEM1001"
account_holder = "E"
"""


def test_sender_without_the_new_fields_still_loads(tmp_path):
    path = tmp_path / "sender.toml"
    path.write_text(SENDER_TOML)
    sender = load_sender(path)
    assert (sender.country, sender.phone, sender.vat_id) == ("DE", "", "")


@pytest.mark.parametrize("line, message", [
    ('country = "Deutschland"', "kein Ländercode"),
    ('phone = "ruf an"', "keine gültige Telefonnummer"),
    ('vat_id = "DE12345"', "keine gültige USt-IdNr"),
])
def test_sender_field_errors(tmp_path, line, message):
    path = tmp_path / "sender.toml"
    path.write_text(SENDER_TOML + line + "\n")
    with pytest.raises(ConfigError, match=message):
        load_sender(path)


def test_sender_fields_are_normalized(tmp_path):
    path = tmp_path / "sender.toml"
    path.write_text(SENDER_TOML + 'country = "at"\nphone = " +43 1  234 "\nvat_id = "de 123 456 789"\n')
    sender = load_sender(path)
    assert (sender.country, sender.phone, sender.vat_id) == ("AT", "+43 1 234", "DE123456789")


# ── Migration ─────────────────────────────────────────────────────────────

MIGRATION = "invoices: mark e-invoices"


def test_verify_passes_on_a_database_from_before_the_migration(env, monkeypatch):
    """`invoices verify` on a database as it was before the `einvoice` column, with a paid invoice
    and a Stornorechnung, then migrated: every record hash stays as it was."""
    s = load_settings()
    conn = db.connect(s.db_path)
    number = next(i for i, (d, _) in enumerate(db.MIGRATIONS, start=1) if d == MIGRATION)
    sender = load_sender(s.sender_file)
    with monkeypatch.context() as m:
        m.setattr(db, "MIGRATIONS", db.MIGRATIONS[:number - 1])
        db.init_db(conn)
        assert "einvoice" not in db._columns(conn, "invoices")
        # issue_invoice writes only the columns of the old schema for a plain invoice.
        inv = issue(s, conn)
        archive.set_status(conn, inv, "paid", date(2026, 9, 20), payment_method="bank")
        other = issue(s, conn, number="2026-002")
        archive.cancel_invoice(conn, s.archive_dir, other, "Testgrund", sender, s.retention_years,
                               issue_date=date(2026, 9, 18))
        third = issue(s, conn, number="2026-004")
        assert chain.verify_chains(conn) == []
        states = {r["id"]: db.record_state_hash(conn, "invoices", r["id"]) for r in conn.execute(
            "SELECT id FROM invoices")}

    assert cli.main(["verify"]) == 0  # runs init_db, so this migrates
    assert db.schema_version(conn) == len(db.MIGRATIONS) >= number
    assert f"{number}: {MIGRATION}" in [r[0] for r in conn.execute(
        "SELECT detail FROM system_events WHERE action = 'schema_migration'")]
    assert {r["id"]: db.record_state_hash(conn, "invoices", r["id"]) for r in conn.execute(
        "SELECT id FROM invoices")} == states
    assert {r[0] for r in conn.execute("SELECT einvoice FROM invoices")} == {""}
    with pytest.raises(sqlite3.DatabaseError, match="immutable"):
        conn.execute("UPDATE invoices SET einvoice = 'en16931' WHERE id = ?", (inv,))
    with pytest.raises(sqlite3.DatabaseError, match="CHECK"):
        conn.execute("""INSERT INTO invoices (number, issue_date, service_date, customer_name, title,
                        amount_cents, source, pdf_path, pdf_sha256, pdf_size, payload_json, retain_until,
                        created_at, updated_at, einvoice)
                        VALUES ('2026-900', '2026-09-16', '16.09.2026', 'K', 'T', 100, 'generated', 'y.pdf',
                        'x', 1, '{}', '2036-12-31', 'now', 'now', 'ubl')""")
    # A Stornorechnung after the migration works on the migrated rows.
    archive.cancel_invoice(conn, s.archive_dir, third, "Testgrund", sender, s.retention_years,
                           issue_date=date(2026, 9, 18))
    assert cli.main(["verify"]) == 0
    conn.close()

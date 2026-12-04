"""Locking a year after its EÜR is filed (docs/GOBD.md item 12): what a lock refuses, in Python and
in the database, what it leaves alone, unlocking with a reason, and the migration."""

import shutil
import sqlite3
import zipfile
from datetime import date
from decimal import Decimal

import pytest

from invoices import archive, chain, cli, db, expenses, export, extract, yearlock
from invoices.config import load_sender, load_settings
from tests.conftest import csrf_from, invoice_form

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
TODAY = date(2026, 12, 4)


@pytest.fixture
def store(env):
    s = load_settings()
    conn = db.connect(s.db_path)
    db.init_db(conn)
    yield s, conn
    conn.close()


def issue(s, conn, number="2025-001", issue_date="2025-11-10", **kw):
    inp = archive.parse_invoice_form(invoice_form(number=number, issue_date=issue_date, service_from=issue_date, **kw))
    return archive.issue_invoice(conn, s.archive_dir, inp, load_sender(s.sender_file), s.retention_years)


def cancel(s, conn, invoice_id, issue_date):
    return archive.cancel_invoice(conn, s.archive_dir, invoice_id, "Leistung entfiel", load_sender(s.sender_file),
                                  s.retention_years, issue_date=issue_date)


_uploads = iter(range(1, 1000))


def upload(s, conn):
    return expenses.store_upload(conn, s.expenses_dir, PNG + bytes([next(_uploads)]), "beleg.png", s.retention_years)


def review(conn, exp_id, **kw):
    form = {"vendor": "Hetzner Online GmbH", "amount": "11,90", "expense_date": "2025-06-03",
            "status": "paid", "category": "Hosting", "paid_date": "2025-06-05", "invoice_number": "R001",
            "notes": "", "payment_method": "bank", **kw}
    expenses.update_expense(conn, exp_id, expenses.parse_expense_form(form))


def row(conn, table, record_id):
    return conn.execute(f"SELECT * FROM {table} WHERE id = ?", (record_id,)).fetchone()


def lock(conn, year=2025, **kw):
    return yearlock.lock_year(conn, year, kw.pop("reason", "EÜR 2025 abgegeben"), today=TODAY, **kw)


# ── Locking and unlocking ─────────────────────────────────────────────────


def test_lock_is_logged_in_its_table_and_the_system_log(store):
    s, conn = store
    lock(conn, filed_on=date(2026, 5, 20))
    assert yearlock.locked(conn) == {"2025"}
    entry = conn.execute("SELECT * FROM locked_years").fetchone()
    assert (entry["year"], entry["action"], entry["reason"], entry["filed_on"]) == \
        ("2025", "lock", "EÜR 2025 abgegeben", "2026-05-20")
    detail = db.last_system_event(conn, "year_locked")["detail"]
    assert detail == "2025 abgeschlossen; Grund: „EÜR 2025 abgegeben“; EÜR abgegeben am 20.05.2026"
    assert chain.verify_chains(conn) == []


@pytest.mark.parametrize("year, kw, message", [
    (2026, {}, "Nur ein abgelaufenes Jahr"),
    (2027, {}, "Nur ein abgelaufenes Jahr"),
    (2025, {"reason": " "}, "Grund fehlt"),
    (2025, {"filed_on": date(2025, 12, 31)}, "erst nach dem Jahresende"),
    (2025, {"filed_on": date(2026, 12, 5)}, "in der Zukunft"),
    ("20x5", {}, "Jahr als JJJJ"),
])
def test_lock_refuses(store, year, kw, message):
    s, conn = store
    with pytest.raises(archive.ArchiveError, match=message):
        lock(conn, year, **kw)
    assert yearlock.locked(conn) == set()


def test_unlock_needs_a_reason_and_is_flagged_until_locked_again(store):
    s, conn = store
    with pytest.raises(archive.ArchiveError, match="nicht abgeschlossen"):
        yearlock.unlock_year(conn, 2025, "Fehler")
    lock(conn)
    with pytest.raises(archive.ArchiveError, match="bereits abgeschlossen"):
        lock(conn)
    with pytest.raises(archive.ArchiveError, match="Grund für das Wiederöffnen fehlt"):
        yearlock.unlock_year(conn, 2025, "")
    yearlock.unlock_year(conn, 2025, "Beleg falsch gebucht")
    assert yearlock.locked(conn) == set()
    assert [r["year"] for r in yearlock.reopened(conn)] == ["2025"]
    assert db.last_system_event(conn, "year_unlocked")["detail"] == \
        "2025 wieder geöffnet; Grund: „Beleg falsch gebucht“"
    lock(conn, reason="Korrektur erledigt")
    assert yearlock.reopened(conn) == []
    assert db.last_system_event(conn, "year_locked")["detail"].startswith("2025 erneut abgeschlossen")
    assert [r["action"] for r in yearlock.history(conn)] == ["lock", "unlock", "lock"]
    assert chain.verify_chains(conn) == []


def unreviewed_2025(s, conn, monkeypatch):
    """An upload of a 2025 document, never reviewed: it counts as paid with the recognised values."""
    monkeypatch.setattr(extract, "suggest", lambda text: extract.Suggestion(
        vendor="Hetzner Online GmbH", expense_date=date(2025, 3, 1), amount=Decimal("11.90")))
    exp = upload(s, conn)
    monkeypatch.undo()
    return exp


def test_lock_is_refused_while_unreviewed_documents_count_in_the_year(store, monkeypatch):
    s, conn = store
    exp = unreviewed_2025(s, conn, monkeypatch)
    with pytest.raises(yearlock.UnreviewedError, match="1 Beleg\\(e\\) aus 2025 sind noch nicht geprüft"):
        lock(conn)
    assert yearlock.locked(conn) == set()
    review(conn, exp, expense_date="2025-03-01", paid_date="2025-03-02")
    lock(conn)
    assert yearlock.locked(conn) == {"2025"}


def test_web_lock_refusal_links_to_the_unreviewed_documents(logged_in, csrf, monkeypatch):
    s = load_settings()
    conn = db.connect(s.db_path)
    last = date.today().year - 1
    monkeypatch.setattr(extract, "suggest", lambda text: extract.Suggestion(expense_date=date(last, 3, 1)))
    upload(s, conn)
    monkeypatch.undo()
    logged_in.post("/jahre/abschliessen", data={"year": str(last), "reason": "EÜR abgegeben", "csrf_token": csrf})
    page = logged_in.get("/jahre").get_data(as_text=True)
    assert "noch nicht geprüft" in page and f"/expenses?year={last}&amp;review=1" in page
    assert yearlock.locked(conn) == set()
    conn.close()


def test_upload_after_the_lock_can_be_reviewed(store, monkeypatch):
    s, conn = store
    lock(conn)
    exp = unreviewed_2025(s, conn, monkeypatch)
    assert row(conn, "expenses", exp)["status"] == "open"
    # Reviewed and left open: vendor, category, amount; nothing counts in 2025.
    review(conn, exp, status="open", paid_date="", payment_method="", category="Hosting", expense_date="2025-03-01")
    assert row(conn, "expenses", exp)["reviewed"] == 1 and row(conn, "expenses", exp)["category"] == "Hosting"
    review(conn, exp, status="open", paid_date="", payment_method="", category="Software", vendor="Andere GmbH",
           expense_date="2025-03-01")
    # Paid in an open year, with payment method.
    review(conn, exp, expense_date="2025-03-01", paid_date="2026-01-10", payment_method="cash")
    assert expenses.cash_summary(conn, "2025")["expenses"] == 0
    assert expenses.cash_summary(conn, "2026")["expenses"] == 1190


def test_lock_table_is_append_only_and_alternates(store):
    s, conn = store
    lock(conn)
    for sql in ("UPDATE locked_years SET reason = 'x'", "DELETE FROM locked_years"):
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            conn.execute(sql)
    conn.rollback()
    with pytest.raises(sqlite3.IntegrityError, match="in turn"):
        conn.execute("INSERT INTO locked_years (year, action, reason, at) VALUES ('2025', 'lock', 'x', 'now')")
    with pytest.raises(sqlite3.IntegrityError, match="in turn"):
        conn.execute("INSERT INTO locked_years (year, action, reason, at) VALUES ('2024', 'unlock', 'x', 'now')")
    with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
        conn.execute("INSERT INTO locked_years (year, action, reason, at) VALUES ('2024', 'lock', ' ', 'now')")
    conn.rollback()


# ── Invoices ──────────────────────────────────────────────────────────────


def test_no_new_invoice_dated_in_a_locked_year(store):
    s, conn = store
    lock(conn)
    with pytest.raises(yearlock.YearLockedError, match="Das Jahr 2025 ist abgeschlossen. Eine Rechnung mit Datum"):
        issue(s, conn)
    issue(s, conn, number="2026-001", issue_date="2026-01-05")


def test_payment_in_a_locked_year_cannot_change(store):
    s, conn = store
    inv = issue(s, conn)
    archive.set_status(conn, inv, "paid", date(2025, 12, 1), payment_method="bank")
    lock(conn, filed_on=date(2026, 5, 20))
    for kw in ({"status": "open"}, {"status": "paid", "paid_date": date(2026, 1, 2), "payment_method": "bank"},
               {"status": "paid", "paid_date": date(2025, 12, 1), "payment_method": "cash"}):
        with pytest.raises(yearlock.YearLockedError, match="EÜR abgegeben am 20.05.2026. Die Zahlung zählt in 2025"):
            archive.set_status(conn, inv, **kw)
    for sql in ("UPDATE invoices SET paid_date = '2026-01-02' WHERE id = ?",
                "UPDATE invoices SET payment_method = 'cash' WHERE id = ?"):
        with pytest.raises(sqlite3.IntegrityError, match="the year is locked"):
            conn.execute(sql, (inv,))
        conn.rollback()
    assert row(conn, "invoices", inv)["paid_date"] == "2025-12-01"
    archive.set_notes(conn, inv, "Kunde hat Skonto gefragt")  # a note changes no figure
    assert chain.verify_chains(conn) == []


def test_open_invoice_of_a_locked_year_is_paid_in_an_open_year(store):
    s, conn = store
    inv = issue(s, conn)
    lock(conn)
    with pytest.raises(yearlock.YearLockedError, match="Die Zahlung zählt in 2025"):
        archive.set_status(conn, inv, "paid", date(2025, 12, 20), payment_method="bank")
    archive.set_status(conn, inv, "paid", date(2026, 2, 3), payment_method="bank")
    assert expenses.cash_summary(conn, "2026")["income"] == 70000
    assert expenses.cash_summary(conn, "2025")["income"] == 0


def test_unsent_open_invoice_of_a_locked_year_can_be_cancelled(store):
    s, conn = store
    inv = issue(s, conn)
    lock(conn)
    archive.cancel_unsent(conn, inv, "Nie versandt")
    assert row(conn, "invoices", inv)["status"] == "cancelled"


def test_stornorechnung_today_for_a_paid_invoice_of_a_locked_year(store):
    s, conn = store
    inv = issue(s, conn)
    archive.set_status(conn, inv, "paid", date(2025, 12, 1), payment_method="bank")
    lock(conn)
    before = expenses.cash_summary(conn, "2025")
    with pytest.raises(yearlock.YearLockedError, match="Eine Stornorechnung mit Datum in 2025"):
        cancel(s, conn, inv, date(2025, 12, 30))
    storno = cancel(s, conn, inv, date(2026, 3, 1))
    assert row(conn, "invoices", inv)["status"] == "cancelled"
    assert row(conn, "invoices", inv)["paid_date"] == "2025-12-01"  # the receipt stays in 2025
    # The refund is paid out in an open year; paying it into the locked year is refused.
    with pytest.raises(yearlock.YearLockedError):
        archive.set_status(conn, storno, "paid", date(2025, 12, 31), payment_method="bank")
    archive.set_status(conn, storno, "paid", date(2026, 3, 5), payment_method="bank")
    assert expenses.cash_summary(conn, "2025") == before
    assert expenses.cash_summary(conn, "2026")["refunds"] == 70000
    assert chain.verify_chains(conn) == []


def test_no_import_of_an_invoice_dated_in_a_locked_year(store):
    from invoices import invoice_import
    from tests.test_import import ORIGINAL, VALUES

    s, conn = store
    lock(conn)
    inp = invoice_import.parse_import({**VALUES, "number": "2025-001", "issue_date": "2025-09-02",
                                       "due_date": "2025-09-16"})
    with pytest.raises(yearlock.YearLockedError, match="Eine Rechnung mit Datum in 2025"):
        invoice_import.import_invoice(conn, s.archive_dir, ORIGINAL, inp, s.retention_years, [])


def test_triggers_refuse_invoices_dated_in_a_locked_year(store):
    s, conn = store
    inv = issue(s, conn)
    lock(conn)
    columns = [c for c in db._columns(conn, "invoices") if c != "id"]
    values = dict(row(conn, "invoices", inv))
    values.update(number="2025-099", pdf_path="2025/x.pdf")
    with pytest.raises(sqlite3.IntegrityError, match="the year is locked"):
        conn.execute(f"INSERT INTO invoices ({', '.join(columns)}) VALUES ({', '.join('?' * len(columns))})",
                     [values[c] for c in columns])
    conn.rollback()


# ── Expenses ──────────────────────────────────────────────────────────────


def paid_2025(s, conn, **kw):
    exp = upload(s, conn)
    review(conn, exp, **kw)
    return exp


def test_booking_data_of_a_locked_year_cannot_change_but_the_note_can(store):
    s, conn = store
    exp = paid_2025(s, conn)
    lock(conn)
    for kw in ({"amount": "12,90"}, {"vendor": "Andere GmbH"}, {"paid_date": "2026-01-02"},
               {"category": "Software"}, {"treatment": "asset"},
               {"business_percent": "50", "notes": "Hälfte privat"}, {"status": "open", "paid_date": ""}):
        with pytest.raises(yearlock.YearLockedError, match="Der Beleg zählt in 2025; seine Buchungsdaten bleiben"):
            review(conn, exp, **kw)
    review(conn, exp, notes="Rechnung liegt auch auf Papier vor")
    assert row(conn, "expenses", exp)["notes"] == "Rechnung liegt auch auf Papier vor"
    with pytest.raises(yearlock.YearLockedError):
        expenses.void_expense(conn, exp, "Privat")
    with pytest.raises(sqlite3.IntegrityError, match="the year is locked"):
        conn.execute("UPDATE expenses SET amount_cents = 1 WHERE id = ?", (exp,))
    conn.rollback()
    conn.execute("UPDATE expenses SET amount_cents = amount_cents WHERE id = ?", (exp,))  # no change, no refusal
    conn.rollback()
    assert chain.verify_chains(conn) == []


def test_a_void_expense_of_a_locked_year_stays_void(store):
    s, conn = store
    exp = paid_2025(s, conn)
    expenses.void_expense(conn, exp, "Doppelt hochgeladen")
    lock(conn)
    with pytest.raises(yearlock.YearLockedError):
        expenses.unvoid_expense(conn, exp, "Doch nicht doppelt")
    assert row(conn, "expenses", exp)["status"] == "void"


def test_open_expense_of_a_locked_year_is_paid_in_an_open_year(store):
    s, conn = store
    exp = paid_2025(s, conn, status="open", paid_date="", payment_method="")
    lock(conn)
    with pytest.raises(yearlock.YearLockedError, match="das Zahlungsdatum angeben"):
        review(conn, exp, paid_date="")  # paid without a date would count on the document date
    with pytest.raises(yearlock.YearLockedError):
        review(conn, exp, paid_date="2025-12-30")
    review(conn, exp, paid_date="2026-01-10")
    assert expenses.cash_summary(conn, "2026")["expenses"] == 1190
    assert expenses.cash_summary(conn, "2025")["expenses"] == 0


def test_reverse_charge_sums_of_a_locked_year_stay(store):
    s, conn = store
    exp = paid_2025(s, conn, status="open", paid_date="", payment_method="", reverse_charge="13b")
    lock(conn)
    with pytest.raises(yearlock.YearLockedError, match="§ 13b-Summen"):
        review(conn, exp, status="open", paid_date="", payment_method="", reverse_charge="13b", amount="20,00")
    # Paying it later changes no § 13b figure (they go by the document date) and books it in 2026.
    review(conn, exp, paid_date="2026-01-10", reverse_charge="13b")
    assert expenses.reverse_charge_summary(conn, 2025)["base"] == 1190


def test_reverse_charge_quarter_of_a_locked_year_stays(store):
    s, conn = store
    exp = paid_2025(s, conn, expense_date="2025-02-10", paid_date="2026-01-10", reverse_charge="13b")
    lock(conn)
    with pytest.raises(yearlock.YearLockedError, match="Quartal"):
        review(conn, exp, expense_date="2025-11-10", paid_date="2026-01-10", reverse_charge="13b")
    with pytest.raises(sqlite3.IntegrityError, match="the year is locked"):
        conn.execute("UPDATE expenses SET expense_date = '2025-11-10' WHERE id = ?", (exp,))
    conn.rollback()
    # Within the quarter the sums stay the same; the booking (paid 2026) is in an open year.
    review(conn, exp, expense_date="2025-03-10", paid_date="2026-01-10", reverse_charge="13b")
    assert expenses.reverse_charge_summary(conn, 2025)["quarters"][0]["base"] == 1190


def test_trigger_refuses_an_open_reverse_charge_expense_inserted_into_a_locked_year(store):
    s, conn = store
    exp = paid_2025(s, conn)
    lock(conn)
    values = dict(row(conn, "expenses", exp))
    values.update(doc_path="2025/y.png", doc_sha256="1" * 64, status="open", paid_date=None,
                  payment_method="", reverse_charge="13b")
    del values["id"]
    with pytest.raises(sqlite3.IntegrityError, match="the year is locked"):
        conn.execute(f"INSERT INTO expenses ({', '.join(values)}) VALUES ({', '.join('?' * len(values))})",
                     list(values.values()))
    conn.rollback()


def test_upload_dated_in_a_locked_year_is_archived_as_open(store, monkeypatch):
    s, conn = store
    lock(conn)
    monkeypatch.setattr(extract, "suggest", lambda text: extract.Suggestion(
        vendor="Hetzner Online GmbH", expense_date=date(2025, 7, 1), amount=Decimal("11.90")))
    exp = upload(s, conn)
    assert row(conn, "expenses", exp)["status"] == "open"
    detail = conn.execute("SELECT detail FROM expense_events WHERE expense_id = ?", (exp,)).fetchone()[0]
    assert "Belegdatum im abgeschlossenen Jahr 2025: als offen erfasst" in detail
    assert expenses.cash_summary(conn, "2025")["expenses"] == 0
    review(conn, exp, paid_date="2026-01-10")  # paid late, booked in the year of payment


def test_trigger_refuses_a_paid_expense_inserted_into_a_locked_year(store):
    s, conn = store
    exp = paid_2025(s, conn)
    lock(conn)
    values = dict(row(conn, "expenses", exp))
    values.update(doc_path="2025/x.png", doc_sha256="0" * 64)
    del values["id"]
    with pytest.raises(sqlite3.IntegrityError, match="the year is locked"):
        conn.execute(f"INSERT INTO expenses ({', '.join(values)}) VALUES ({', '.join('?' * len(values))})",
                     list(values.values()))
    conn.rollback()


# ── External receipts ─────────────────────────────────────────────────────


def test_external_receipt_dated_in_a_locked_year_is_refused(store):
    s, conn = store
    lock(conn)
    with pytest.raises(yearlock.YearLockedError, match="Ein Umsatz mit Datum in 2025"):
        db.add_external_receipt(conn, "2025-08-01", 5000, "PV-Einspeisung")
    with pytest.raises(sqlite3.IntegrityError, match="the year is locked"):
        db._append(conn, "external_receipts", {"received_on": "2025-08-01", "amount_cents": 5000,
                                               "source": "PV", "created_at": db.now_iso()})
    conn.rollback()
    db.add_external_receipt(conn, "2026-01-08", -5000, "PV-Einspeisung", "Korrektur für 2025")
    assert chain.verify_chains(conn) == []


# ── Migration, trigger check, export ──────────────────────────────────────

MIGRATION = "locked years: an EÜR once filed is not changed by accident"
LOCK_TRIGGERS = {"locked_years_append_only_update", "locked_years_append_only_delete", "locked_years_alternate",
                 "invoices_locked_year_insert", "invoices_locked_year_update", "expenses_locked_year_insert",
                 "expenses_locked_year_booking", "expenses_locked_year_reverse_charge",
                 "external_receipts_locked_year"}


def test_verify_passes_on_a_database_from_before_the_migration(env, monkeypatch):
    s = load_settings()
    conn = db.connect(s.db_path)
    number = next(i for i, (d, _) in enumerate(db.MIGRATIONS, start=1) if d == MIGRATION)
    assert number <= len(db.MIGRATIONS)
    with monkeypatch.context() as m:
        m.setattr(db, "MIGRATIONS", db.MIGRATIONS[:number - 1])
        db.init_db(conn)
        inv = issue(s, conn)
        archive.set_status(conn, inv, "paid", date(2025, 12, 1), payment_method="bank")
        other = issue(s, conn, number="2025-002")
        cancel(s, conn, other, date(2025, 12, 2))
        exp = paid_2025(s, conn)
        db.add_external_receipt(conn, "2025-08-01", 5000, "PV-Einspeisung")
        assert chain.verify_chains(conn) == []
        states = {(t, r["id"]): db.record_state_hash(conn, t, r["id"])
                  for t in ("invoices", "expenses") for r in conn.execute(f"SELECT id FROM {t}")}
        heads = chain.chain_heads(conn)

    assert cli.main(["verify"]) == 0  # runs init_db, so this migrates
    assert db.schema_version(conn) == len(db.MIGRATIONS)
    assert f"{number}: {MIGRATION}" in [r[0] for r in conn.execute(
        "SELECT detail FROM system_events WHERE action = 'schema_migration'")]
    assert {k: db.record_state_hash(conn, *k) for k in states} == states
    assert chain.compare_heads(conn, heads) == []
    assert LOCK_TRIGGERS <= db.expected_triggers(number)
    lock(conn)
    with pytest.raises(yearlock.YearLockedError):
        review(conn, exp, amount="1,00")
    assert cli.main(["verify"]) == 0
    conn.close()


def test_dropped_lock_trigger_is_reported_and_restored(store):
    s, conn = store
    with conn:
        conn.execute("DROP TRIGGER expenses_locked_year_booking")
    assert chain.verify_chains(conn) == [("Datenbank", "Schutz-Trigger fehlt: expenses_locked_year_booking")]
    db.init_db(conn)
    assert chain.verify_chains(conn) == []
    assert db.last_system_event(conn, "trigger_missing")["detail"] == "expenses_locked_year_booking"
    exp = paid_2025(s, conn)
    lock(conn)
    with pytest.raises(sqlite3.IntegrityError, match="the year is locked"):
        conn.execute("UPDATE expenses SET vendor = 'x' WHERE id = ?", (exp,))
    conn.rollback()


def test_edited_lock_entry_breaks_the_chain(store):
    s, conn = store
    lock(conn)
    with conn:
        conn.execute("DROP TRIGGER locked_years_append_only_update")
        conn.execute("UPDATE locked_years SET reason = 'anders'")
    assert ("Jahressperre (EÜR abgegeben) #1", "Hash-Kette unterbrochen (Eintrag verändert)") in chain.verify_chains(conn)


def test_export_describes_the_lock_table(store, tmp_path):
    s, conn = store
    issue(s, conn)
    lock(conn, filed_on=date(2026, 5, 20))
    with zipfile.ZipFile(export.create_export(s, "2025")) as zf:
        index = zf.read("index.xml").decode()
        rows = zf.read("locked_years.csv").decode()
    assert "Jahressperre (EÜR abgegeben): Sperren eines Jahres" in index
    assert "Tag der Abgabe der EÜR" in index and "lock = Jahr abgeschlossen" in index
    assert "EÜR 2025 abgegeben" in rows and "2026-05-20" in rows


@pytest.mark.skipif(not shutil.which("xmllint"), reason="xmllint not installed")
def test_export_with_a_lock_stays_valid_against_the_dtd(store, tmp_path):
    from tests.test_export import test_index_xml_is_valid_against_the_official_dtd

    s, conn = store
    lock(conn, filed_on=date(2026, 5, 20))
    test_index_xml_is_valid_against_the_official_dtd(store, tmp_path)


# ── Web and CLI ───────────────────────────────────────────────────────────


def test_web_lock_banner_and_unlock(logged_in, csrf, app):
    page = logged_in.get("/jahre").get_data(as_text=True)
    last = str(date.today().year - 1)
    assert f"Jahr {last} abschließen" in page
    resp = logged_in.post("/jahre/abschliessen", data={"year": last, "reason": "", "csrf_token": csrf})
    assert resp.status_code == 302
    assert "Grund fehlt" in logged_in.get("/jahre").get_data(as_text=True)
    logged_in.post("/jahre/abschliessen", data={"year": last, "reason": f"EÜR {last} abgegeben",
                                                 "filed_on": f"{last}-12-31", "csrf_token": csrf})
    assert "erst nach dem Jahresende" in logged_in.get("/jahre").get_data(as_text=True)
    logged_in.post("/jahre/abschliessen", data={"year": last, "reason": f"EÜR {last} abgegeben", "csrf_token": csrf})
    page = logged_in.get(f"/invoices?year={last}").get_data(as_text=True)
    assert "badge-locked" in page and "wieder geöffnet" not in page
    assert f"Das Jahr {last} ist abgeschlossen" in logged_in.get(f"/expenses?year={last}").get_data(as_text=True)
    logged_in.post("/jahre/oeffnen", data={"year": last, "reason": "", "csrf_token": csrf})
    assert yearlock.locked(db.connect(load_settings().db_path)) == {last}
    logged_in.post("/jahre/oeffnen", data={"year": last, "reason": "Beleg vergessen", "csrf_token": csrf})
    # Flagged on every page while reopened.
    for url in ("/invoices", "/expenses", "/quotes", "/jahre"):
        assert f"Das Jahr {last} wurde nach dem Abschluss" in logged_in.get(url).get_data(as_text=True)
    page = logged_in.get("/jahre").get_data(as_text=True)
    assert "Wieder geöffnet" in page and "Beleg vergessen" in page and "Wieder abschließen" in page


def test_web_lock_needs_csrf(logged_in):
    assert logged_in.post("/jahre/abschliessen", data={"year": "2025", "reason": "x"}).status_code == 400
    assert logged_in.post("/jahre/oeffnen", data={"year": "2025", "reason": "x"}).status_code == 400


def test_cli_lock_unlock_and_list(env, capsys):
    last = str(date.today().year - 1)
    assert cli.main(["years"]) == 0
    assert "Kein Jahr abgeschlossen" in capsys.readouterr().out
    assert cli.main(["lock-year", last, "--reason", "EÜR abgegeben", "--filed-on", "2099-01-01"]) == 1
    assert "in der Zukunft" in capsys.readouterr().err
    assert cli.main(["lock-year", last, "--reason", "EÜR abgegeben", "--filed-on", "kein Datum"]) == 1
    assert cli.main(["lock-year", last, "--reason", "EÜR abgegeben"]) == 0
    assert cli.main(["years"]) == 0
    assert f"{last}: abgeschlossen" in capsys.readouterr().out
    assert cli.main(["unlock-year", last, "--reason", "Korrektur"]) == 0
    assert cli.main(["years"]) == 0
    assert f"{last}: WIEDER GEÖFFNET" in capsys.readouterr().out
    assert cli.main(["verify"]) == 0


def test_report_carries_the_lock_state_without_the_reason(store):
    from invoices import report

    s, conn = store
    assert report.build(conn, 2025)["year_lock"] == {"state": "open", "filed_on": None}
    lock(conn, filed_on=date(2026, 5, 20))
    assert report.build(conn, 2025)["year_lock"] == {"state": "locked", "filed_on": "2026-05-20"}
    yearlock.unlock_year(conn, 2025, "Korrektur")
    assert report.build(conn, 2025)["year_lock"] == {"state": "reopened", "filed_on": "2026-05-20"}

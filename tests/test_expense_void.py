"""Wrong uploads on the expense side (#23): own invoices, near-duplicates, voiding with a reason."""

import io
import shutil
from datetime import date, datetime

import pytest

from invoices import archive, chain, db, expenses, export
from invoices.config import load_sender, load_settings
from tests.conftest import SAMPLE_EXPENSE, invoice_form, make_pdf

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
needs_pdftotext = pytest.mark.skipif(not shutil.which("pdftotext"), reason="pdftotext not installed")


@pytest.fixture
def store(env):
    s = load_settings()
    conn = db.connect(s.db_path)
    db.init_db(conn)
    yield s, conn
    conn.close()


def issue(s, conn, **kw):
    inp = archive.parse_invoice_form(invoice_form(**kw))
    return archive.issue_invoice(conn, s.archive_dir, inp, load_sender(s.sender_file), s.retention_years)


def upload(s, conn, data=PNG, name="beleg.png"):
    return expenses.store_upload(conn, s.expenses_dir, data, name, s.retention_years)


def last_event(conn):
    return conn.execute("SELECT action, detail FROM expense_events ORDER BY id DESC LIMIT 1").fetchone()


# ── 1. An own invoice is not an expense ───────────────────────────────────


def test_own_invoice_is_refused_as_an_expense(store):
    s, conn = store
    invoice_id = issue(s, conn)
    row = conn.execute("SELECT number, pdf_path FROM invoices WHERE id = ?", (invoice_id,)).fetchone()
    pdf = (s.archive_dir / row["pdf_path"]).read_bytes()
    with pytest.raises(expenses.OwnInvoiceError, match="eigene Ausgangsrechnung") as e:
        upload(s, conn, pdf, "rechnung.pdf")
    assert (e.value.invoice_id, e.value.number) == (invoice_id, row["number"])
    assert conn.execute("SELECT COUNT(*) FROM expenses").fetchone()[0] == 0


def test_own_invoice_upload_links_to_the_invoice(logged_in, csrf, app):
    resp = logged_in.post("/invoices", data={**invoice_form(), "csrf_token": csrf})
    detail = resp.headers["Location"]
    pdf = logged_in.get(detail + "/pdf").data
    resp = logged_in.post("/expenses/upload", content_type="multipart/form-data", data={
        "csrf_token": csrf, "files": [(io.BytesIO(pdf), "<b>rechnung</b>.pdf")]})
    page = logged_in.get(resp.headers["Location"]).get_data(as_text=True)
    assert "eigene Ausgangsrechnung 2026-001" in page
    assert f'<a href="{detail}">Rechnung 2026-001 öffnen</a>' in page
    assert "<b>rechnung</b>" not in page and "&lt;b&gt;rechnung&lt;/b&gt;" in page


# ── 2. Near-duplicates are pointed out, not refused ───────────────────────


def review(conn, exp_id, **kw):
    form = {"vendor": "Hetzner Online GmbH", "amount": "11,90", "expense_date": "2026-09-03",
            "status": "paid", "category": "Hosting", "paid_date": "", "invoice_number": "R001",
            "notes": "", "payment_method": "bank", **kw}
    expenses.update_expense(conn, exp_id, expenses.parse_expense_form(form))


def row_of(conn, exp_id):
    return conn.execute("SELECT * FROM expenses WHERE id = ?", (exp_id,)).fetchone()


def test_same_vendor_and_number_is_a_near_duplicate(store):
    s, conn = store
    first, second = upload(s, conn, PNG + b"1"), upload(s, conn, PNG + b"2")
    review(conn, first)
    review(conn, second, vendor=" hetzner online gmbh", invoice_number="r001", amount="12,00",
           expense_date="2026-09-04")
    found = expenses.near_duplicates(conn, row_of(conn, second))
    assert [(d["id"], d["reason"]) for d in found] == [(first, "gleicher Lieferant und gleiche Rechnungsnummer")]


def test_same_amount_and_date_is_a_near_duplicate(store):
    s, conn = store
    first, second, other = (upload(s, conn, PNG + bytes([i])) for i in range(3))
    review(conn, first)
    review(conn, second, vendor="Hetzner", invoice_number="")
    review(conn, other, amount="11,91", invoice_number="R002")
    assert [d["id"] for d in expenses.near_duplicates(conn, row_of(conn, second))] == [first]
    assert expenses.near_duplicates(conn, row_of(conn, other)) == []


def test_voided_and_empty_expenses_are_no_near_duplicates(store):
    s, conn = store
    first, second, fresh = (upload(s, conn, PNG + bytes([i])) for i in range(3))
    review(conn, first)
    review(conn, second)
    assert [d["id"] for d in expenses.near_duplicates(conn, row_of(conn, first))] == [second]
    expenses.void_expense(conn, second, "Doppelt hochgeladen")
    assert expenses.near_duplicates(conn, row_of(conn, first)) == []
    assert expenses.near_duplicates(conn, row_of(conn, second)) == []
    assert expenses.near_duplicates(conn, row_of(conn, fresh)) == []  # nothing read yet


def test_near_duplicate_warning_on_the_page(logged_in, app):
    s = app.config["SETTINGS"]
    conn = db.connect(s.db_path)
    first, second = upload(s, conn, PNG + b"1"), upload(s, conn, PNG + b"2")
    review(conn, first)
    review(conn, second)
    conn.close()
    page = logged_in.get(f"/expenses/{second}").get_data(as_text=True)
    assert "Möglicherweise schon erfasst" in page and f'href="/expenses/{first}">Beleg {first}</a>' in page
    assert "Möglicherweise schon erfasst" in logged_in.get(f"/expenses/{first}").get_data(as_text=True)


@needs_pdftotext
def test_near_duplicate_upload_is_stored_with_a_warning(logged_in, csrf, app):
    """A re-downloaded PDF has different bytes: it is archived, but flagged."""
    s = app.config["SETTINGS"]
    conn = db.connect(s.db_path)
    first = upload(s, conn, make_pdf(SAMPLE_EXPENSE), "original.pdf")
    conn.close()
    again = make_pdf(SAMPLE_EXPENSE + ["Kopie"])
    resp = logged_in.post("/expenses/upload", content_type="multipart/form-data", data={
        "csrf_token": csrf, "files": [(io.BytesIO(again), "again.pdf"), (io.BytesIO(PNG), "x.png")]})
    page = logged_in.get(resp.headers["Location"]).get_data(as_text=True)
    assert "2 Belege hochgeladen" in page
    assert page.count("möglicherweise schon erfasst") == 1 and "Hetzner Online GmbH</a>" in page
    conn = db.connect(s.db_path)
    assert conn.execute("SELECT COUNT(*) FROM expenses").fetchone()[0] == 3
    assert [d["id"] for d in expenses.near_duplicates(conn, row_of(conn, 2))] == [first]
    conn.close()


# ── 3. Voiding and its reversal each need their own reason ────────────────


def test_an_old_note_is_no_reason_for_voiding(store):
    s, conn = store
    exp_id = upload(s, conn)
    review(conn, exp_id, notes="Bestellt für Kunde X")
    with pytest.raises(archive.ArchiveError, match="Grund für das Verwerfen fehlt"):
        expenses.void_expense(conn, exp_id, "")
    # The review form cannot void at all, so the existing note can never stand in for a reason.
    with pytest.raises(archive.ArchiveError, match="Abschnitt „Verwerfen“"):
        expenses.update_expense(conn, exp_id, expenses.parse_expense_form(
            {"status": "void", "notes": "Bestellt für Kunde X"}))
    assert row_of(conn, exp_id)["status"] == "paid"


def test_void_reason_is_appended_to_the_note_and_logged(store):
    s, conn = store
    exp_id = upload(s, conn)
    review(conn, exp_id, notes="alt")
    expenses.void_expense(conn, exp_id, "Eigene Rechnung\nhochgeladen", today=date(2026, 9, 20))
    row = row_of(conn, exp_id)
    assert row["status"] == "void"
    assert row["notes"] == "alt\nVerworfen am 20.09.2026: Eigene Rechnung hochgeladen"
    event = last_event(conn)
    assert event["action"] == "voided"
    assert event["detail"] == "Status: Bezahlt → Verworfen; Grund: „Eigene Rechnung hochgeladen“"
    with pytest.raises(archive.ArchiveError, match="bereits verworfen"):
        expenses.void_expense(conn, exp_id, "nochmal")
    assert chain.verify_chains(conn) == []


def test_unvoiding_needs_its_own_reason(store):
    s, conn = store
    exp_id = upload(s, conn)
    review(conn, exp_id)
    expenses.void_expense(conn, exp_id, "Versehen", today=date(2026, 9, 20))
    with pytest.raises(archive.ArchiveError, match="Grund für das Zurückholen fehlt"):
        expenses.unvoid_expense(conn, exp_id, "")
    with pytest.raises(archive.ArchiveError, match="Abschnitt „Verwerfen“"):
        review(conn, exp_id)
    assert expenses.unvoid_expense(conn, exp_id, "Doch betrieblich", today=date(2026, 9, 21)) == "paid"
    row = row_of(conn, exp_id)
    assert (row["status"], row["reviewed"]) == ("paid", 1)
    assert row["notes"].endswith("Verwerfen aufgehoben am 21.09.2026: Doch betrieblich")
    event = last_event(conn)
    assert event["action"] == "unvoided"
    assert event["detail"] == "Status: Verworfen → Bezahlt; Grund: „Doch betrieblich“"
    with pytest.raises(archive.ArchiveError, match="nicht verworfen"):
        expenses.unvoid_expense(conn, exp_id, "nochmal")
    assert chain.verify_chains(conn) == []


def test_a_fresh_upload_comes_back_unreviewed_with_its_status(store):
    """Default status 'paid', no payment method, never reviewed: void and unvoid restore exactly
    that, even if the form was saved (which sets reviewed) while the expense was void."""
    s, conn = store
    exp_id = upload(s, conn)
    assert (row_of(conn, exp_id)["status"], row_of(conn, exp_id)["payment_method"]) == ("paid", "")
    expenses.void_expense(conn, exp_id, "Falsche Datei")
    expenses.update_expense(conn, exp_id, expenses.parse_expense_form(
        {"status": "void", "vendor": "Hetzner", "amount": "11,90", "expense_date": "2026-09-03",
         "category": "Hosting", "notes": row_of(conn, exp_id)["notes"]}))
    assert row_of(conn, exp_id)["reviewed"] == 1
    assert expenses.unvoid_expense(conn, exp_id, "Doch die richtige") == "paid"
    row = row_of(conn, exp_id)
    assert (row["status"], row["reviewed"], row["payment_method"]) == ("paid", 0, "")
    assert last_event(conn)["detail"].endswith("; erneut prüfen")
    assert chain.verify_chains(conn) == []


def test_unvoid_restores_open(store):
    s, conn = store
    exp_id = upload(s, conn)
    review(conn, exp_id, status="open", payment_method="")
    expenses.void_expense(conn, exp_id, "Privat")
    assert expenses.unvoid_expense(conn, exp_id, "Doch betrieblich") == "open"
    assert (row_of(conn, exp_id)["status"], row_of(conn, exp_id)["reviewed"]) == ("open", 1)


def test_unvoid_of_a_void_from_before_the_voided_action(store):
    """Older voids were logged as `reviewed` with "Status: … → Verworfen"; the status comes from there."""
    s, conn = store
    exp_id = upload(s, conn)
    with conn:
        conn.execute("UPDATE expenses SET status = 'void', notes = 'Fehl-Upload' WHERE id = ?", (exp_id,))
        db.add_expense_event(conn, exp_id, "reviewed", "Status: Offen → Verworfen; Notiz: – → „Fehl-Upload“")
    assert expenses.unvoid_expense(conn, exp_id, "Irrtum") == "open"
    assert row_of(conn, exp_id)["reviewed"] == 0  # the void was its first review


class _Racing:
    """A connection that lets another writer change the expense right after it was read."""

    def __init__(self, conn, other_write):
        self._conn, self._other_write, self._done = conn, other_write, False

    def __getattr__(self, name):
        return getattr(self._conn, name)

    def __enter__(self):
        return self._conn.__enter__()

    def __exit__(self, *exc):
        return self._conn.__exit__(*exc)

    def execute(self, sql, params=()):
        cur = self._conn.execute(sql, params)
        if not self._done and sql.startswith("SELECT * FROM expenses"):
            self._done = True
            self._other_write()
        return cur


def test_a_concurrent_second_void_is_refused(store):
    s, conn = store
    exp_id = upload(s, conn)
    review(conn, exp_id)
    other = db.connect(s.db_path)
    racing = _Racing(conn, lambda: expenses.void_expense(other, exp_id, "Erstes Verwerfen"))
    with pytest.raises(archive.ArchiveError, match="inzwischen geändert"):
        expenses.void_expense(racing, exp_id, "Zweites Verwerfen")
    other.close()
    assert conn.execute("SELECT COUNT(*) FROM expense_events WHERE action = 'voided'").fetchone()[0] == 1
    assert "Zweites" not in row_of(conn, exp_id)["notes"]
    with pytest.raises(archive.ArchiveError, match="bereits verworfen"):
        expenses.void_expense(conn, exp_id, "Drittes Verwerfen")

    other = db.connect(s.db_path)
    racing = _Racing(conn, lambda: expenses.unvoid_expense(other, exp_id, "Erstes Zurückholen"))
    with pytest.raises(archive.ArchiveError, match="inzwischen geändert"):
        expenses.unvoid_expense(racing, exp_id, "Zweites Zurückholen")
    other.close()
    assert conn.execute("SELECT COUNT(*) FROM expense_events WHERE action = 'unvoided'").fetchone()[0] == 1
    assert chain.verify_chains(conn) == []


def test_the_reason_is_limited_to_500_characters(store):
    s, conn = store
    exp_id = upload(s, conn)
    with pytest.raises(archive.ArchiveError, match="zu lang"):
        expenses.void_expense(conn, exp_id, "x" * 501)
    expenses.void_expense(conn, exp_id, "x" * 500)
    with pytest.raises(archive.ArchiveError, match="zu lang"):
        expenses.unvoid_expense(conn, exp_id, "y" * 501)
    assert row_of(conn, exp_id)["status"] == "void"


# ── 7. Own invoices uploaded before the check ─────────────────────────────


class _NoOwnInvoiceCheck(_Racing):
    def __init__(self, conn):
        super().__init__(conn, lambda: None)

    def execute(self, sql, params=()):
        if "FROM invoices WHERE pdf_sha256" in sql:
            return self._conn.execute("SELECT 1 WHERE 0")
        return self._conn.execute(sql, params)


def test_own_invoices_uploaded_earlier_are_reported(store, capsys):
    from invoices import cli

    s, conn = store
    invoice_id = issue(s, conn)
    number, path = conn.execute("SELECT number, pdf_path FROM invoices WHERE id = ?", (invoice_id,)).fetchone()
    pdf = (s.archive_dir / path).read_bytes()
    exp_id = expenses.store_upload(_NoOwnInvoiceCheck(conn), s.expenses_dir, pdf, "r.pdf", s.retention_years)
    assert expenses.own_invoice_findings(conn) == [
        f"Beleg {exp_id} ist die eigene Ausgangsrechnung {number} und zählt als Ausgabe. Bitte verwerfen."]
    # A second upload says what the document is, not only "already uploaded".
    with pytest.raises(expenses.OwnInvoiceError):
        upload(s, conn, pdf, "r.pdf")

    assert cli.main(["verify"]) == 0
    assert f"HINWEIS: Beleg {exp_id} ist die eigene Ausgangsrechnung" in capsys.readouterr().err
    run = conn.execute("SELECT ok, detail FROM control_runs ORDER BY id DESC LIMIT 1").fetchone()
    assert run["ok"] == 1 and "eigene Ausgangsrechnung" in run["detail"]

    expenses.void_expense(conn, exp_id, "Eigene Rechnung")
    assert expenses.own_invoice_findings(conn) == []


def test_own_invoice_finding_on_the_expense_list(logged_in, app):
    s = app.config["SETTINGS"]
    conn = db.connect(s.db_path)
    invoice_id = issue(s, conn)
    pdf = (s.archive_dir / conn.execute("SELECT pdf_path FROM invoices WHERE id = ?",
                                        (invoice_id,)).fetchone()[0]).read_bytes()
    expenses.store_upload(_NoOwnInvoiceCheck(conn), s.expenses_dir, pdf, "r.pdf", s.retention_years)
    conn.close()
    assert "ist die eigene Ausgangsrechnung 2026-001" in logged_in.get("/expenses").get_data(as_text=True)


def test_void_note_cannot_grow_past_the_limit(store):
    s, conn = store
    exp_id = upload(s, conn)
    review(conn, exp_id, notes="n" * 1990)
    with pytest.raises(archive.ArchiveError, match="Notiz wäre zu lang"):
        expenses.void_expense(conn, exp_id, "Fehl-Upload")
    assert row_of(conn, exp_id)["status"] == "paid"


def test_a_voided_expense_keeps_editable_booking_data(store):
    s, conn = store
    exp_id = upload(s, conn)
    review(conn, exp_id)
    expenses.void_expense(conn, exp_id, "Privat")
    expenses.update_expense(conn, exp_id, expenses.parse_expense_form(
        {"status": "void", "vendor": "Hetzner", "notes": row_of(conn, exp_id)["notes"]}))
    row = row_of(conn, exp_id)
    assert (row["status"], row["vendor"]) == ("void", "Hetzner")
    assert last_event(conn)["action"] == "updated"


# ── 5. Payment data survives voiding ──────────────────────────────────────


def test_voiding_keeps_the_payment_data(store):
    s, conn = store
    exp_id = upload(s, conn)
    review(conn, exp_id, paid_date="2026-09-05", payment_method="cash")
    expenses.void_expense(conn, exp_id, "Privat bezahlt")
    row = row_of(conn, exp_id)
    assert (row["status"], row["paid_date"], row["payment_method"]) == ("void", "2026-09-05", "cash")
    # Editing a voided expense through the form leaves the payment data alone too.
    expenses.update_expense(conn, exp_id, expenses.parse_expense_form(
        {"status": "void", "vendor": "Hetzner", "amount": "11,90", "expense_date": "2026-09-03",
         "category": "Hosting", "paid_date": "", "payment_method": "", "notes": row["notes"]}))
    row = row_of(conn, exp_id)
    assert (row["paid_date"], row["payment_method"]) == ("2026-09-05", "cash")
    # It does not count, neither as an expense nor as a private share.
    summary = expenses.cash_summary(conn, "2026")
    assert (summary["expenses"], summary["private"]) == (0, 0)
    assert expenses.unvoid_expense(conn, exp_id, "Doch betrieblich") == "paid"
    assert expenses.cash_summary(conn, "2026")["expenses"] == 1190


def test_a_voided_expense_stays_in_the_export(store):
    import zipfile

    from tests.test_export import read_csv

    s, conn = store
    exp_id = upload(s, conn)
    review(conn, exp_id, paid_date="2026-09-05")
    expenses.void_expense(conn, exp_id, "Privat")
    with zipfile.ZipFile(export.create_export(s)) as zf:
        exp = read_csv(zf, "expenses")[1][0]
        assert (exp["status"], exp["paid_date"], exp["payment_method"]) == ("void", "2026-09-05", "bank")
        assert zf.read(f"expenses/{exp['doc_path']}") == PNG
        assert read_csv(zf, "expense_events")[1][-1]["action"] == "voided"
        readme = zf.read("README.txt").decode("utf-8")
        assert "voided = verworfen" in readme and "unvoided = Verwerfen aufgehoben" in readme


# ── 4. Findable: its own block on the page, a count in the list ───────────


def test_void_block_on_the_page(logged_in, csrf, app):
    s = app.config["SETTINGS"]
    conn = db.connect(s.db_path)
    exp_id = upload(s, conn)
    review(conn, exp_id)
    conn.close()
    url = f"/expenses/{exp_id}"
    page = logged_in.get(url).get_data(as_text=True)
    assert "Beleg verwerfen (Storno eines Fehl-Uploads)" in page
    assert f'action="{url}/void"' in page and "data-confirm=" in page
    assert "Gelöscht wird nichts" in page and "im Datenexport" in page
    status = page.split('name="status"', 1)[1].split("</select>", 1)[0]
    assert 'value="void"' not in status  # only through the block

    resp = logged_in.post(url + "/void", data={"csrf_token": csrf, "reason": ""})
    assert "Grund für das Verwerfen fehlt" in logged_in.get(resp.headers["Location"]).get_data(as_text=True)
    resp = logged_in.post(url + "/void", data={"csrf_token": csrf, "reason": "Doppelt hochgeladen"})
    page = logged_in.get(resp.headers["Location"]).get_data(as_text=True)
    assert "Beleg verworfen" in page and "Verwerfen aufheben" in page
    assert "Grund: „Doppelt hochgeladen“" in page and f'action="{url}/unvoid"' in page
    assert 'name="status" value="void"' in page and "Überweisung/Karte" in page

    listing = logged_in.get("/expenses").get_data(as_text=True)
    stat = listing.split("<dt>Verworfen</dt>", 1)[1].split("</dd>", 1)[0]
    assert "status=void" in stat and ">1</a>" in stat

    resp = logged_in.post(url + "/unvoid", data={"csrf_token": csrf, "reason": "Irrtum"})
    page = logged_in.get(resp.headers["Location"]).get_data(as_text=True)
    assert "Status jetzt „Bezahlt“" in page and "Beleg verwerfen (Storno" in page
    assert "Verwerfen aufgehoben" in page  # event label in the history


def test_the_void_date_on_the_page_is_the_local_date_of_the_note(logged_in, csrf, app, monkeypatch):
    monkeypatch.setenv("TZ", "Pacific/Kiritimati")  # UTC+14: the local date is ahead of UTC
    import time
    time.tzset()
    try:
        s = app.config["SETTINGS"]
        conn = db.connect(s.db_path)
        exp_id = upload(s, conn)
        expenses.void_expense(conn, exp_id, "Privat")
        at = conn.execute("SELECT at FROM expense_events ORDER BY id DESC").fetchone()[0]
        note = row_of(conn, exp_id)["notes"]
        conn.close()
        local = datetime.fromisoformat(at).astimezone().date()
        assert f"Verworfen am {local:%d.%m.%Y}" in note
        page = logged_in.get(f"/expenses/{exp_id}").get_data(as_text=True)
        assert f"Verworfen</span> am {local:%d.%m.%Y}." in page
    finally:
        monkeypatch.undo()
        time.tzset()


def test_voiding_through_the_review_form_is_refused_over_http(logged_in, csrf, app):
    s = app.config["SETTINGS"]
    conn = db.connect(s.db_path)
    exp_id = upload(s, conn)
    conn.close()
    resp = logged_in.post(f"/expenses/{exp_id}", data={"csrf_token": csrf, "status": "void",
                                                       "notes": "Fehl-Upload"})
    assert resp.status_code == 400 and "Abschnitt „Verwerfen“" in resp.get_data(as_text=True)
    conn = db.connect(s.db_path)
    assert row_of(conn, exp_id)["status"] == "paid"
    conn.close()


def test_void_routes_need_login(client, app):
    s = app.config["SETTINGS"]
    conn = db.connect(s.db_path)
    exp_id = upload(s, conn)
    conn.close()
    for action in ("void", "unvoid"):
        resp = client.post(f"/expenses/{exp_id}/{action}", data={"reason": "x"})
        assert resp.status_code in (302, 400, 403)
        assert "/login" in resp.headers.get("Location", "/login")
    conn = db.connect(s.db_path)
    assert row_of(conn, exp_id)["status"] == "paid"
    conn.close()


def test_near_duplicate_hint_points_to_the_later_upload(logged_in, app):
    s = app.config["SETTINGS"]
    conn = db.connect(s.db_path)
    first, second = upload(s, conn, PNG + b"1"), upload(s, conn, PNG + b"2")
    review(conn, first)
    review(conn, second)
    conn.close()
    original = logged_in.get(f"/expenses/{first}").get_data(as_text=True)
    assert f"nicht dieser Beleg, sondern Beleg {second}" in original
    later = logged_in.get(f"/expenses/{second}").get_data(as_text=True)
    assert "also dieser Beleg" in later


def test_list_filters_near_duplicates_and_counts_voids_by_year_only(logged_in, app):
    s = app.config["SETTINGS"]
    conn = db.connect(s.db_path)
    first, second, alone, old = (upload(s, conn, PNG + bytes([i])) for i in range(4))
    review(conn, first)
    review(conn, second)
    review(conn, alone, vendor="Bauhaus", invoice_number="B1", amount="5,00")
    review(conn, old, vendor="Alt", invoice_number="A1", expense_date="2025-03-01", amount="7,00")
    expenses.void_expense(conn, alone, "Privat")
    expenses.void_expense(conn, old, "Privat")
    conn.close()

    listing = logged_in.get("/expenses?dup=1").get_data(as_text=True)
    assert f"/expenses/{first}\"" in listing and f"/expenses/{second}\"" in listing
    assert f"/expenses/{alone}\"" not in listing and f"/expenses/{old}\"" not in listing

    def void_count(query):
        page = logged_in.get("/expenses" + query).get_data(as_text=True)
        stat = page.split("<dt>Verworfen</dt><dd>", 1)[1].split("</dd>", 1)[0]
        return stat.rsplit(">", 2)[-2].split("<")[0] if "<a" in stat else stat

    assert void_count("") == "2"
    assert void_count("?status=paid") == "2"
    assert void_count("?q=Hetzner") == "2"
    assert void_count("?year=2026") == "1"
    assert void_count("?year=2026&status=void") == "1"

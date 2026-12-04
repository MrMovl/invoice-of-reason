"""Wrong uploads on the expense side (#23): own invoices, near-duplicates, voiding with a reason."""

import io

import pytest

from invoices import archive, chain, db, expenses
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

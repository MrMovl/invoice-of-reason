"""Outgoing e-invoices, build step 2 (docs/EINVOICE-ISSUE.md): the hybrid PDF/A-3b, the archived
XML, verification, backup, restore test, export, downloads and the Stornorechnung."""

import csv
import io
import json
import tarfile
import zipfile
from datetime import date
from pathlib import Path

import pikepdf
import pytest

from reportlab.pdfbase import pdfmetrics

from invoices import archive, backup, cli, db, einvoice, einvoice_out, export, extract, pdf, pdfa
from invoices.config import load_sender, load_settings
from invoices.pdf import LayoutOverflowError
from tests.conftest import csrf_from, invoice_form
from tests.test_auditor import AUDITOR, login, make_auditor

LEITWEG = "04011000-12345-03"
XR = {"leitweg_id": LEITWEG, "buyer_email": "rechnung@kiel.example", "order_reference": "PO-2026-17"}


@pytest.fixture(autouse=True)
def enabled(monkeypatch):
    monkeypatch.setattr(einvoice_out, "ISSUING_ENABLED", True)


@pytest.fixture
def store(env):
    s = load_settings()
    conn = db.connect(s.db_path)
    db.init_db(conn)
    yield s, conn
    conn.close()


def issue(s, conn, **kw):
    return archive.issue_invoice(conn, s.archive_dir, archive.parse_invoice_form(invoice_form(**kw)),
                                 load_sender(s.sender_file), s.retention_years)


def einvoice_form(**kw):
    return {"einvoice": "1", "buyer_country": "DE", **kw}


def row(conn, invoice_id):
    return conn.execute("SELECT * FROM invoices WHERE id = ?", (invoice_id,)).fetchone()


def files(s, r) -> tuple[bytes, bytes]:
    return (s.archive_dir / r["pdf_path"]).read_bytes(), (s.archive_dir / r["xml_path"]).read_bytes()


def cancel(s, conn, inv):
    return archive.cancel_invoice(conn, s.archive_dir, inv, "Leistung storniert", load_sender(s.sender_file),
                                  s.retention_years, issue_date=date(2026, 9, 20))


# ── The hybrid ────────────────────────────────────────────────────────────

def test_en16931_invoice_archives_hybrid_pdf_and_xml(store):
    s, conn = store
    inv = issue(s, conn, **einvoice_form())
    r = row(conn, inv)
    pdf, xml = files(s, r)
    assert r["einvoice"] == "en16931" and r["xml_path"] == "2026/Rechnung_2026-001_Nordlicht-Werkstatt-GmbH.xml"
    assert (r["pdf_sha256"], r["pdf_size"]) == (archive.sha256_bytes(pdf), len(pdf))
    assert (r["xml_sha256"], r["xml_size"]) == (archive.sha256_bytes(xml), len(xml))
    # The XML in the PDF, the archived XML and a rebuild from the record are the same bytes.
    assert pdfa.attached_xml(pdf) == ("factur-x.xml", xml)
    assert einvoice_out.from_payload(json.loads(r["payload_json"])) == xml
    # Both files are write-once.
    assert (s.archive_dir / r["xml_path"]).stat().st_mode & 0o777 == 0o444
    # Both hashes are in the creation event.
    detail = conn.execute("SELECT detail FROM events WHERE invoice_id = ?", (inv,)).fetchone()[0]
    assert f"sha256={r['pdf_sha256']}" in detail and f"xml_sha256={r['xml_sha256']}" in detail
    # The app's own receiving side reads it back.
    parsed = einvoice.from_pdf(pdf)
    assert (parsed.number, parsed.type_code, str(parsed.payable)) == ("2026-001", "380", "700.00")


def test_hybrid_structure_is_pdfa3b(store):
    s, conn = store
    pdf, xml = files(s, row(conn, issue(s, conn, **einvoice_form())))
    with pikepdf.open(io.BytesIO(pdf)) as doc:
        xmp = bytes(doc.Root.Metadata.read_bytes()).decode()
        assert "<pdfaid:part>3</pdfaid:part>" in xmp and "<pdfaid:conformance>B</pdfaid:conformance>" in xmp
        assert "<fx:ConformanceLevel>EN 16931</fx:ConformanceLevel>" in xmp
        assert "<fx:DocumentFileName>factur-x.xml</fx:DocumentFileName>" in xmp
        assert f"<dc:title><rdf:Alt><rdf:li xml:lang=\"x-default\">{doc.docinfo['/Title']}</rdf:li>" in xmp
        intent = doc.Root.OutputIntents[0]
        assert intent.S == pikepdf.Name.GTS_PDFA1 and intent.DestOutputProfile.read_bytes() == pdfa.ICC_PATH.read_bytes()
        spec = doc.Root.AF[0]
        assert spec.AFRelationship == pikepdf.Name.Alternative and str(spec.UF) == "factur-x.xml"
        assert spec.EF.F.Subtype == pikepdf.Name("/text/xml")
    # Deterministic: the same input gives the same bytes.
    assert pdfa.make_hybrid(pdf, xml, "en16931") == pdfa.make_hybrid(pdf, xml, "en16931")


def test_plain_invoice_has_no_xml_and_no_attachment(store):
    s, conn = store
    r = row(conn, issue(s, conn))
    assert (r["einvoice"], r["xml_path"], r["xml_sha256"], r["xml_size"]) == ("", None, None, None)
    pdf = (s.archive_dir / r["pdf_path"]).read_bytes()
    assert b"/AF " not in pdf and b"pdfaid" not in pdf and einvoice.from_pdf(pdf) is None


def test_xrechnung_archives_xml_and_prints_the_references(store):
    s, conn = store
    inv = issue(s, conn, **einvoice_form(**XR))
    r = row(conn, inv)
    pdf, xml = files(s, r)
    assert r["einvoice"] == "xrechnung" and pdfa.attached_xml(pdf) == ("xrechnung.xml", xml)
    assert b"<fx:ConformanceLevel>XRECHNUNG</fx:ConformanceLevel>" in pdf
    text = extract.pdf_text(pdf)
    # Both halves carry the same references (BT-10, BT-13).
    assert f"Leitweg-ID {LEITWEG}" in " ".join(text.split())
    assert "Ihre Bestellnummer / Referenz PO-2026-17" in " ".join(text.split())
    assert f"<ram:BuyerReference>{LEITWEG}</ram:BuyerReference>" in xml.decode()


def test_einvoice_without_references_prints_no_reference_rows(store):
    s, conn = store
    pdf, _xml = files(s, row(conn, issue(s, conn, **einvoice_form())))
    assert " ".join(extract.pdf_text(pdf).split()).count("Leitweg-ID") == 0


def test_long_reference_is_set_smaller_and_a_too_long_one_is_refused_in_the_form(store):
    s, conn = store
    inv = issue(s, conn, **einvoice_form(order_reference="Bestellung 4500012345 vom 12.11.2026, Frau Mustermann"))
    assert "Frau Mustermann" in extract.pdf_text(files(s, row(conn, inv))[0])
    # Refused when the form is parsed (also for the preview), not when the invoice is issued.
    with pytest.raises(archive.ArchiveError, match="passt nicht in eine Zeile"):
        archive.parse_invoice_form(invoice_form(**einvoice_form(order_reference="W" * 60)))
    with pytest.raises(archive.ArchiveError, match="max. 70 Zeichen"):
        archive.parse_invoice_form(invoice_form(**einvoice_form(order_reference="1" * 71)))
    # Seventy narrow characters fit; the renderer keeps its own guard.
    archive.parse_invoice_form(invoice_form(**einvoice_form(order_reference="1" * 70)))
    with pytest.raises(LayoutOverflowError):
        pdf.reference_size("Ihre Bestellnummer / Referenz", "W" * 60)


def test_every_valid_leitweg_id_fits_its_row():
    # Longest Leitweg-ID: 12 digits, 30 characters of Feinadressierung, 2 check digits (KoSIT
    # Formatspezifikation 2.0.2), written with the widest allowed character.
    pdf.register_fonts()
    widest = max("0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ",
                 key=lambda ch: pdfmetrics.stringWidth(ch, "Poppins", 6))
    pdf.reference_size("Leitweg-ID", widest * 12 + "-" + widest * 30 + "-" + widest * 2)


@pytest.mark.parametrize("failing_call, name", [(1, "PDF"), (2, "XML")])
def test_a_failed_write_removes_its_partial_file_so_a_retry_works(store, monkeypatch, failing_call, name):
    s, conn = store
    calls = []
    real_fsync = archive.os.fsync

    def fsync(fd):
        calls.append(fd)
        if len(calls) == failing_call:
            raise OSError(f"disk full ({name})")
        real_fsync(fd)

    monkeypatch.setattr(archive.os, "fsync", fsync)
    with pytest.raises(OSError, match="disk full"):
        issue(s, conn, **einvoice_form())
    assert conn.execute("SELECT COUNT(*) FROM invoices").fetchone()[0] == 0
    assert not any(p.is_file() for p in s.archive_dir.rglob("*"))
    monkeypatch.setattr(archive.os, "fsync", real_fsync)
    r = row(conn, issue(s, conn, **einvoice_form()))
    assert archive.verify_invoice(s.archive_dir, r) is None


def test_orphaned_files_of_a_crash_are_moved_aside_and_logged(store):
    s, conn = store
    base = s.archive_dir / "2026" / "Rechnung_2026-001_Nordlicht-Werkstatt-GmbH"
    base.parent.mkdir(parents=True)
    # What a process killed after writing the files and before the commit leaves behind.
    base.with_suffix(".pdf").write_bytes(b"%PDF half")
    base.with_suffix(".xml").write_bytes(b"<half/>")
    r = row(conn, issue(s, conn, **einvoice_form()))
    assert archive.verify_invoice(s.archive_dir, r) is None
    orphans = sorted(p.name for p in (s.archive_dir / archive.ORPHANS_DIR).iterdir())
    assert [n.split("_", 1)[1] for n in orphans] == [
        "2026_Rechnung_2026-001_Nordlicht-Werkstatt-GmbH.pdf", "2026_Rechnung_2026-001_Nordlicht-Werkstatt-GmbH.xml"]
    event = conn.execute("SELECT detail FROM system_events WHERE action = 'archive_orphan'").fetchone()[0]
    assert "2026/Rechnung_2026-001_Nordlicht-Werkstatt-GmbH.pdf -> .orphans/" in event
    assert archive.sha256_bytes(b"<half/>") in event
    # A file an invoice refers to is never moved.
    archive._move_orphans(conn, s.archive_dir, [r["pdf_path"], r["xml_path"]])
    assert archive.verify_invoice(s.archive_dir, r) is None
    assert len(list((s.archive_dir / archive.ORPHANS_DIR).iterdir())) == 2


def test_a_pikepdf_failure_is_a_message_not_a_crash(store, monkeypatch):
    s, conn = store

    def broken(*_a, **_k):
        raise pikepdf.PdfError("qpdf: broken xref")

    monkeypatch.setattr(pikepdf, "open", broken)
    with pytest.raises(archive.ArchiveError, match="PDF/A-3. konnte nicht erzeugt werden.*broken xref"):
        issue(s, conn, **einvoice_form())
    assert conn.execute("SELECT COUNT(*) FROM invoices").fetchone()[0] == 0
    assert not any(p.is_file() for p in s.archive_dir.rglob("*"))


def test_a_pikepdf_failure_is_flashed_in_the_web_form(app, logged_in, monkeypatch):
    def broken(*_a, **_k):
        raise pikepdf.PdfError("qpdf: broken xref")

    monkeypatch.setattr(pikepdf, "open", broken)
    page = logged_in.get("/invoices/new").get_data(as_text=True)
    resp = logged_in.post("/invoices", data={**invoice_form(**einvoice_form()), "csrf_token": csrf_from(page)})
    assert resp.status_code == 400 and "konnte nicht erzeugt werden" in resp.get_data(as_text=True)


# ── Stornorechnung ────────────────────────────────────────────────────────

@pytest.mark.parametrize("extra, name", [({}, "factur-x.xml"), (XR, "xrechnung.xml")])
def test_stornorechnung_of_an_einvoice_is_a_hybrid_too(store, extra, name):
    s, conn = store
    inv = issue(s, conn, **einvoice_form(**extra))
    r = row(conn, cancel(s, conn, inv))
    pdf, xml = files(s, r)
    assert r["xml_path"] == r["pdf_path"].removesuffix(".pdf") + ".xml" and r["xml_path"].startswith("2026/Storno")
    assert pdfa.attached_xml(pdf) == (name, xml)
    parsed = einvoice.from_pdf(pdf)
    assert (parsed.type_code, str(parsed.payable)) == ("384", "-700.00")
    assert "<ram:IssuerAssignedID>2026-001</ram:IssuerAssignedID>" in xml.decode()
    assert einvoice_out.from_payload(json.loads(r["payload_json"])) == xml
    if extra:
        assert LEITWEG in " ".join(extract.pdf_text(pdf).split())


# ── Verification, backup, restore test, export ──────────────────────────────

def test_verify_detects_a_changed_or_missing_xml(store, capsys):
    s, conn = store
    r = row(conn, issue(s, conn, **einvoice_form()))
    assert archive.verify_all(conn, s.archive_dir) == [] and cli.main(["verify"]) == 0
    path = s.archive_dir / r["xml_path"]
    path.chmod(0o644)
    path.write_bytes(path.read_bytes().replace(b"700.00", b"7.00"))
    assert archive.verify_all(conn, s.archive_dir) == [("2026-001", "E-Rechnung (XML): Prüfsumme stimmt nicht")]
    assert cli.main(["verify"]) == 1
    path.unlink()
    assert archive.verify_all(conn, s.archive_dir) == [("2026-001", "E-Rechnung (XML): XML fehlt")]


def test_verify_compares_the_xml_inside_the_pdf_with_the_archived_xml(store):
    s, conn = store
    r = dict(row(conn, issue(s, conn, **einvoice_form())))
    pdf_bytes, xml = files(s, r)
    # A PDF whose attachment is another XML, recorded with a matching PDF hash: only the
    # comparison of the two XMLs can notice.
    swapped = pdfa.make_hybrid(pdf_bytes, xml.replace(b"700.00", b"7.00"), "en16931")
    (s.archive_dir / "swapped.pdf").write_bytes(swapped)
    r.update(pdf_path="swapped.pdf", pdf_sha256=archive.sha256_bytes(swapped))
    assert archive.verify_invoice(s.archive_dir, r) == (
        "E-Rechnung: die in der PDF eingebettete XML stimmt nicht mit der archivierten XML überein")


def test_backup_and_restore_test_include_the_xml(store):
    s, conn = store
    r = row(conn, issue(s, conn, **einvoice_form()))
    target = backup.create_backup(s)
    manifest = backup.verify_backup(target)
    assert manifest["files"][f"archive/{r['xml_path']}"] == r["xml_sha256"]
    assert "1 Rechnungen" in backup.restore_test(s, target)
    restored = s.data_dir.parent / "restored"
    backup.restore_backup(target, restored)
    assert (restored / "archive" / r["xml_path"]).stat().st_mode & 0o777 == 0o444
    # A backup missing the XML fails the restore test.
    with tarfile.open(target) as tar, tarfile.open(s.backup_dir / "broken.tar.gz", "w:gz") as out:
        for m in tar.getmembers():
            if m.name not in (f"archive/{r['xml_path']}", "manifest.json"):
                out.addfile(m, tar.extractfile(m))
        raw = json.dumps({**manifest, "files": {k: v for k, v in manifest["files"].items()
                                                if not k.endswith(".xml")}}).encode()
        info = tarfile.TarInfo("manifest.json")
        info.size = len(raw)
        out.addfile(info, io.BytesIO(raw))
    with pytest.raises(backup.BackupError, match="XML fehlt"):
        backup.restore_test(s, s.backup_dir / "broken.tar.gz")


def test_export_contains_the_archived_xml(store):
    s, conn = store
    r = row(conn, issue(s, conn, **einvoice_form(**XR)))
    with zipfile.ZipFile(export.create_export(s, "2026")) as zf:
        assert zf.read(f"archive/{r['xml_path']}") == files(s, r)[1]
        rows = list(csv.DictReader(io.StringIO(zf.read("invoices.csv").decode()), delimiter=";"))
        assert (rows[0]["xml_path"], rows[0]["xml_sha256"]) == (r["xml_path"], r["xml_sha256"])
        assert "invoices.xml_path" in zf.read("README.txt").decode()
        assert "xml_sha256" in zf.read("index.xml").decode()


def test_export_refuses_a_changed_xml(store):
    s, conn = store
    r = row(conn, issue(s, conn, **einvoice_form()))
    path = s.archive_dir / r["xml_path"]
    path.chmod(0o644)
    path.write_bytes(b"<x/>")
    with pytest.raises(export.ExportError, match=r"2026-001 \(XML\): Prüfsumme"):
        export.create_export(s, "2026")


# ── Web ─────────────────────────────────────────────────────────────────

def _issue_web(client) -> int:
    page = client.get("/invoices/new").get_data(as_text=True)
    resp = client.post("/invoices", data={**invoice_form(**einvoice_form(**XR)), "csrf_token": csrf_from(page)})
    assert resp.status_code == 302, resp.get_data(as_text=True)
    return int(resp.headers["Location"].rstrip("/").split("/")[-1])


def test_owner_downloads_the_archived_xml(app, logged_in, monkeypatch):
    inv = _issue_web(logged_in)
    s = app.config["SETTINGS"]
    conn = db.connect(s.db_path)
    r = row(conn, inv)
    conn.close()
    page = logged_in.get(f"/invoices/{inv}").get_data(as_text=True)
    assert "XML herunterladen" in page and r["xml_sha256"] in page
    # Served from the archive, never rebuilt.
    monkeypatch.setattr(einvoice_out, "build", lambda *a, **k: b"rebuilt")
    resp = logged_in.get(f"/invoices/{inv}/xml")
    assert resp.status_code == 200 and resp.mimetype == "application/xml"
    assert resp.data == (s.archive_dir / r["xml_path"]).read_bytes()
    assert "Rechnung_2026-001_Nordlicht-Werkstatt-GmbH.xml" in resp.headers["Content-Disposition"]


def test_plain_invoice_has_no_xml_download(logged_in):
    page = logged_in.get("/invoices/new").get_data(as_text=True)
    resp = logged_in.post("/invoices", data={**invoice_form(), "csrf_token": csrf_from(page)})
    inv = int(resp.headers["Location"].split("/")[-1])
    assert "XML herunterladen" not in logged_in.get(f"/invoices/{inv}").get_data(as_text=True)
    assert logged_in.get(f"/invoices/{inv}/xml").status_code == 404


def test_auditor_downloads_the_xml_of_an_audited_year_only(app, client):
    s = app.config["SETTINGS"]
    conn = db.connect(s.db_path)
    db.init_db(conn)
    inv = issue(s, conn, **einvoice_form())
    xml = files(s, row(conn, inv))[1]
    conn.close()
    assert login(client, AUDITOR, make_auditor(app, years=("2026",))).status_code == 302
    resp = client.get(f"/invoices/{inv}/xml")
    assert resp.status_code == 200 and resp.data == xml
    assert "XML herunterladen" in client.get(f"/invoices/{inv}").get_data(as_text=True)
    other = app.test_client()
    assert login(other, "pruefer-alt", make_auditor(app, years=("2025",), name="pruefer-alt")).status_code == 302
    assert other.get(f"/invoices/{inv}/xml").status_code == 404  # outside the audited years


# ── Leitweg-ID without Feinadressierung ───────────────────────────────────────

def test_two_part_leitweg_id_with_other_check_digits_needs_confirmation(store):
    s, conn = store
    form = einvoice_form(leitweg_id="04011000‐76", buyer_email="a@b.de")  # U+2010 as on some lists
    with pytest.raises(archive.ArchiveError, match="trotzdem verwenden"):
        issue(s, conn, **form)
    inv = issue(s, conn, leitweg_confirm="1", **form)
    assert row(conn, inv)["einvoice"] == "xrechnung"
    assert json.loads(row(conn, inv)["payload_json"])["einvoice"]["leitweg_id"] == "04011000-76"
    detail = conn.execute("SELECT detail FROM events WHERE invoice_id = ?", (inv,)).fetchone()[0]
    assert "Prüfziffer passt nicht" in detail and "Bewusst so verwendet" in detail
    # A three-part ID with wrong check digits stays refused, confirmed or not.
    with pytest.raises(archive.ArchiveError, match="Prüfziffer stimmt nicht"):
        issue(s, conn, number="2026-002", leitweg_confirm="1",
              **einvoice_form(leitweg_id="04011000-12345-34", buyer_email="a@b.de"))
    # A matching two-part ID needs no confirmation and logs nothing.
    inv = issue(s, conn, number="2026-002", **einvoice_form(leitweg_id="04011000-45", buyer_email="a@b.de"))
    assert "Prüfziffer" not in conn.execute("SELECT detail FROM events WHERE invoice_id = ?", (inv,)).fetchone()[0]


def test_sample_documents_for_the_validators(store, tmp_path):
    """Writes the archived files to $INVOICES_EINVOICE_SAMPLES if set, for the KoSIT, Mustang and
    veraPDF runs (docs/EINVOICE-ISSUE.md, Validation)."""
    import os

    s, conn = store
    out = os.environ.get("INVOICES_EINVOICE_SAMPLES")
    docs = {"en16931": issue(s, conn, **einvoice_form(item_title=["Workshop", "Nacharbeit"],
                                                      item_description=["2 Tage", ""],
                                                      item_amount=["1.800,00", "240,50"],
                                                      service_from="2026-09-01", service_to="2026-09-15")),
            "xrechnung": issue(s, conn, number="2026-002", **einvoice_form(**XR))}
    docs["storno-en16931"] = cancel(s, conn, docs["en16931"])
    docs["storno-xrechnung"] = cancel(s, conn, docs["xrechnung"])
    for name, inv in docs.items():
        pdf, xml = files(s, row(conn, inv))
        assert pdfa.attached_xml(pdf)[1] == xml
        if out:
            Path(out).mkdir(parents=True, exist_ok=True)
            (Path(out) / f"{name}.pdf").write_bytes(pdf)
            (Path(out) / f"{name}.xml").write_bytes(xml)

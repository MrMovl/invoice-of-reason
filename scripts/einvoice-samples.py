#!/usr/bin/env python3
"""Issue a fixed set of sample e-invoices through the app's real code paths and write the
archived PDFs and XMLs to OUT, for the validators in CI (scripts/einvoice-validate.sh,
docs/EINVOICE-ISSUE.md "Validation").

    scripts/einvoice-samples.py OUT

Runs against a fresh database in a temporary data directory with the example sender
(config/sender.example.toml). Needs the Debian packages of the runtime image (reportlab,
pikepdf); in CI it runs in the Dockerfile stage `einvoice-samples`.
"""

from __future__ import annotations

import os
import shutil
import sys
import tempfile
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

# (name, form fields). Several positions, special characters in names, texts and references, a
# service period, a foreign buyer, and an XRechnung with Leitweg-ID and order reference.
BASE = {
    "issue_date": "2026-09-16",
    "service_from": "2026-09-16",
    "service_to": "",
    "payment_days": "14",
    "einvoice": "1",
    "buyer_country": "DE",
}
SAMPLES = [
    ("en16931", {
        "number": "2026-001",
        "customer_name": "Müller & Söhne <Küchen> GmbH",
        "customer_street": "Große Straße 7 „Hinterhaus“",
        "customer_city": "24103 Kiel",
        "service_from": "2026-09-01",
        "service_to": "2026-09-15",
        "order_reference": "Bestellung #42/ä & <b>",
        "item_title": ["Entwicklung & Beratung <intern>", "Workshop „Datenmodell“", "Fahrtkosten"],
        "item_description": ["Konzeption und Umsetzung, 3 Tage à 8 h.", "", "Kiel ↔ Hamburg, 2 × Bahn"],
        "item_amount": ["2.400,00", "1.237,50", "0,99"],
    }),
    ("en16931-at", {
        "number": "2026-002",
        "customer_name": "Café Zöhrer e. U.",
        "customer_street": "Währinger Straße 12/3",
        "customer_city": "1090 Wien",
        "buyer_country": "AT",
        "item_title": ["Beratung"],
        "item_description": ["Remote, September 2026"],
        "item_amount": ["480,00"],
    }),
    ("xrechnung", {
        "number": "2026-003",
        "customer_name": "Landeshauptstadt Kiel, Amt für Digitalisierung",
        "customer_street": "Fleethörn 9",
        "customer_city": "24103 Kiel",
        "service_from": "2026-08-01",
        "service_to": "2026-08-31",
        "leitweg_id": "04011000-12345-03",
        "buyer_email": "rechnung@kiel.example",
        "order_reference": "PO-2026-17",
        "item_title": ["Softwarewartung August", "Schulung"],
        "item_description": ["Pauschale laut Vertrag 2026/07", "½ Tag, 4 Teilnehmende"],
        "item_amount": ["1.500,00", "350,00"],
    }),
]
# Storno for these, so both profiles are covered as document type 384.
CANCEL = {"storno-en16931": "en16931", "storno-xrechnung": "xrechnung"}


def main(out: Path) -> int:
    tmp = Path(tempfile.mkdtemp(prefix="einvoice-samples-"))
    try:
        return issue_samples(out, tmp)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def issue_samples(out: Path, tmp: Path) -> int:
    os.environ.update({
        "INVOICES_DATA_DIR": str(tmp / "data"),
        "INVOICES_BACKUP_DIR": str(tmp / "backups"),
        "INVOICES_SENDER_FILE": str(ROOT / "config" / "sender.example.toml"),
        "INVOICES_RETENTION_YEARS": "10",
    })
    from invoices import archive, db, einvoice_out, pdfa
    from invoices.config import load_sender, load_settings

    if not einvoice_out.ISSUING_ENABLED:
        print("einvoice_out.ISSUING_ENABLED is False", file=sys.stderr)
        return 1
    s = load_settings()
    s.data_dir.mkdir(parents=True, exist_ok=True)
    sender = load_sender(s.sender_file)
    conn = db.connect(s.db_path)
    db.init_db(conn)

    ids = {}
    for name, fields in SAMPLES:
        inp = archive.parse_invoice_form({**BASE, **fields})
        ids[name] = archive.issue_invoice(conn, s.archive_dir, inp, sender, s.retention_years)
    for name, orig in CANCEL.items():
        ids[name] = archive.cancel_invoice(conn, s.archive_dir, ids[orig], "Leistung storniert & neu berechnet",
                                           sender, s.retention_years, issue_date=date(2026, 9, 20))

    out.mkdir(parents=True, exist_ok=True)
    profiles = []
    for name, invoice_id in ids.items():
        row = conn.execute("SELECT * FROM invoices WHERE id = ?", (invoice_id,)).fetchone()
        pdf = (s.archive_dir / row["pdf_path"]).read_bytes()
        xml = (s.archive_dir / row["xml_path"]).read_bytes()
        attached = pdfa.attached_xml(pdf)
        if attached is None or attached[1] != xml:
            print(f"{name}: the XML in the PDF differs from the archived XML", file=sys.stderr)
            return 1
        profiles.append(row["einvoice"])
        (out / f"{name}.pdf").write_bytes(pdf)
        (out / f"{name}.xml").write_bytes(xml)
        print(f"{name}: {row['number']} {row['einvoice']} -> {name}.pdf, {name}.xml")
    conn.close()
    # The workflow expects exactly this set (EINVOICE_EXPECT for scripts/einvoice-validate.sh).
    if len(profiles) != 5 or profiles.count("xrechnung") != 2:
        print(f"expected 5 samples, 2 of them XRechnung, got {profiles}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit(__doc__.strip().split("\n\n")[1].strip())
    sys.exit(main(Path(sys.argv[1]).resolve()))

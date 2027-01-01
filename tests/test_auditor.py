"""Read-only auditor login (docs/GOBD.md item 11, Z1): accounts and their history, the central role
check with its allowlist, the year restriction, login, expiry and revocation, the migration."""

import sqlite3
import zipfile
from datetime import date, timedelta

import pytest
from werkzeug.security import check_password_hash

from invoices import auditors, auth, backup, chain, cli, db, euer, export, web
from invoices.config import load_settings
from tests.conftest import PASSWORD, csrf_from
from tests.test_quotes import issue_quote
from tests.test_year_lock import issue, review, upload

TODAY = date.today()
AUDITOR = "pruefer-2025"
IP = "192.0.2.44"


def conn_of(app):
    return db.connect(app.config["SETTINGS"].db_path)


def make_auditor(app, years=("2025",), name=AUDITOR, until=None):
    conn = conn_of(app)
    try:
        return auditors.create(conn, name, until or TODAY + timedelta(days=30), tuple(years), "testuser")
    finally:
        conn.close()


def login(client, username, password, ip=IP):
    csrf = csrf_from(client.get("/login").get_data(as_text=True))
    return client.post("/login", data={"username": username, "password": password, "csrf_token": csrf},
                       headers={"X-Real-IP": ip})


@pytest.fixture
def data(app):
    """Invoices, expenses and quotes in 2025 and 2026."""
    s = app.config["SETTINGS"]
    conn = conn_of(app)
    ids = {
        "inv25": issue(s, conn),
        "inv26": issue(s, conn, number="2026-001", issue_date="2026-03-02"),
        "exp25": upload(s, conn),
        "exp26": upload(s, conn),
        "q25": issue_quote(s, conn, number="A-2025-001", issue_date="2025-10-01", service_from="2025-10-01",
                           valid_until="2025-11-01"),
        "q26": issue_quote(s, conn, number="A-2026-001", issue_date="2026-02-01", service_from="2026-02-01",
                           valid_until="2026-03-01"),
    }
    review(conn, ids["exp25"])
    review(conn, ids["exp26"], vendor="Werkzeughandel Süd", invoice_number="W-2026-7", expense_date="2026-02-03",
           paid_date="2026-02-05", category="Werkzeug")
    conn.close()
    return ids


@pytest.fixture
def auditor_client(app, client, data):
    password = make_auditor(app)
    assert login(client, AUDITOR, password).status_code == 302
    return client


def state(app):
    """Everything an auditor must not change: every table but the two access logs, and the files."""
    s = app.config["SETTINGS"]
    conn = conn_of(app)
    try:
        tables = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
        rows = {t: conn.execute(f'SELECT * FROM "{t}"').fetchall() for t in tables
                if t not in ("login_events", "auditor_events")}
        rows = {t: [tuple(r) for r in v] for t, v in rows.items()}
    finally:
        conn.close()
    files = sorted(str(p) for root in (s.data_dir, s.backup_dir) if root.exists() for p in root.rglob("*")
                   if p.is_file() and not p.name.startswith("invoices.sqlite3"))
    return rows, files


# ── The central role check ────────────────────────────────────────────────


def test_every_endpoint_is_allowlisted_or_refused(app, auditor_client, data):
    """Walks the URL map: an endpoint not on the allowlist is refused for an auditor with every
    method, an allowlisted one only with GET. A route added later fails here until it is decided."""
    s = app.config["SETTINGS"]
    name = export.create_export(s, "2025").name
    endpoints = {rule.endpoint for rule in app.url_map.iter_rules()}
    # Every endpoint is classified: a new route that is in none of the sets fails here.
    assert web.AUDITOR_ENDPOINTS | web.AUDITOR_POST_ENDPOINTS | web.OWNER_ONLY == endpoints
    assert not web.OWNER_ONLY & (web.AUDITOR_ENDPOINTS | web.AUDITOR_POST_ENDPOINTS)
    values = {"invoice_id": data["inv25"], "quote_id": data["q25"], "expense_id": data["exp25"], "year": "2025",
              "key": next(iter(euer.load()["keys"])), "name": name, "filename": "style.css", "username": AUDITOR}
    csrf = csrf_from(auditor_client.get("/invoices?year=2025").get_data(as_text=True))
    before = state(app)
    checked = 0
    for rule in app.url_map.iter_rules():
        if rule.endpoint in web.AUDITOR_POST_ENDPOINTS:
            continue  # the logout, checked below
        url = rule.build({k: values[k] for k in rule.arguments})[1]
        for method in sorted(rule.methods - {"HEAD", "OPTIONS"}):
            resp = auditor_client.open(url, method=method, data={"csrf_token": csrf, "year": "2025"})
            where = f"{method} {url} ({rule.endpoint})"
            if method == "GET" and rule.endpoint == "web.invoice_xml":
                # Allowlisted on purpose: the archived XML of an e-invoice is part of the invoice.
                # The test invoice is none, so it has no XML (the e-invoice case is tested in
                # test_einvoice_pdf.py).
                assert resp.status_code == 404, where
            elif method == "GET" and rule.endpoint in web.AUDITOR_ENDPOINTS:
                assert resp.status_code in (200, 302), where
            else:
                assert resp.status_code == 403, where
            checked += 1
    for method in ("PUT", "DELETE", "PATCH"):
        assert auditor_client.open("/invoices", method=method).status_code in (403, 405)
    assert checked > 40
    assert state(app) == before  # nothing written, no file created
    assert auditor_client.post("/logout", data={"csrf_token": csrf}).status_code == 302
    assert auditor_client.get("/invoices").headers["Location"].startswith("/login")


def test_refused_page_says_why(auditor_client):
    resp = auditor_client.get("/backups")
    assert resp.status_code == 403 and "nur lesend" in resp.get_data(as_text=True)
    for url in ("/anmeldungen", "/pruefer", "/invoices/new", "/quotes/new"):
        assert auditor_client.get(url).status_code == 403


def test_banner_and_no_write_controls(auditor_client, data):
    for url in (f"/invoices/{data['inv25']}", f"/quotes/{data['q25']}", f"/expenses/{data['exp25']}",
                "/invoices?year=2025", "/quotes?year=2025", "/expenses?year=2025", "/jahre", "/umsaetze-extern",
                "/kontrollprotokoll"):
        page = auditor_client.get(url).get_data(as_text=True)
        assert f"Prüferzugang (nur lesen), gültig bis {(TODAY + timedelta(days=30)).strftime('%d.%m.%Y')}" in page, url
        assert 'method="post"' not in page.replace(
            'method="post" action="/logout"', ""), url  # the logout is the only form that posts
        assert "Neue Rechnung" not in page and 'href="/backups"' not in page, url
    expense = auditor_client.get(f"/expenses/{data['exp25']}").get_data(as_text=True)
    assert "disabled" in expense and "Hetzner Online GmbH" in expense and "Geprüft, speichern" not in expense


def test_owner_sees_no_banner_and_all_controls(logged_in, data):
    page = logged_in.get(f"/invoices/{data['inv25']}").get_data(as_text=True)
    assert "Prüferzugang (nur lesen)" not in page and "Notiz speichern" in page
    assert "Prüferzugänge verwalten" in logged_in.get("/backups").get_data(as_text=True)


# ── Year restriction ──────────────────────────────────────────────────────


def test_lists_show_only_the_audited_years(auditor_client, data):
    for url in ("/invoices", "/invoices?year=2026&status=open", "/quotes", "/expenses?year="):
        resp = auditor_client.get(url)
        assert resp.status_code == 302 and "year=2025" in resp.headers["Location"], url
    page = auditor_client.get("/invoices?year=2025").get_data(as_text=True)
    assert "2025-001" in page and "2026-001" not in page and "Alle Jahre" not in page
    assert '<option value="2026"' not in page
    quotes = auditor_client.get("/quotes?year=2025").get_data(as_text=True)
    assert "A-2025-001" in quotes and "A-2026-001" not in quotes
    expenses = auditor_client.get("/expenses?year=2025").get_data(as_text=True)
    assert "Hetzner Online GmbH" in expenses and "Werkzeughandel" not in expenses
    years = auditor_client.get("/jahre").get_data(as_text=True)
    assert "/jahre/2025/euer" in years and "/jahre/2026/euer" not in years


def test_records_outside_the_audited_years_are_not_found(auditor_client, data):
    inside = [f"/invoices/{data['inv25']}", f"/invoices/{data['inv25']}/pdf", f"/quotes/{data['q25']}",
              f"/quotes/{data['q25']}/pdf", f"/expenses/{data['exp25']}", f"/expenses/{data['exp25']}/file",
              f"/expenses/{data['exp25']}/file?inline=1", "/jahre/2025/euer"]
    outside = [f"/invoices/{data['inv26']}", f"/invoices/{data['inv26']}/pdf", f"/invoices/{data['inv26']}/pdf?inline=1",
               f"/quotes/{data['q26']}", f"/quotes/{data['q26']}/pdf", f"/expenses/{data['exp26']}",
               f"/expenses/{data['exp26']}/file", "/jahre/2026/euer", "/jahre/2026/euer/sonstige", "/jahre/2024/euer"]
    for url in inside:
        assert auditor_client.get(url).status_code == 200, url
    for url in outside:
        assert auditor_client.get(url).status_code == 404, url
    assert auditor_client.get(f"/invoices/{data['inv25']}/pdf").data.startswith(b"%PDF")


def test_an_invoice_paid_in_an_audited_year_is_visible(app, client, data):
    from invoices import archive

    conn = conn_of(app)
    late = issue(app.config["SETTINGS"], conn, number="2024-001", issue_date="2024-12-01")
    archive.set_status(conn, late, "paid", date(2025, 1, 15), payment_method="bank")
    conn.close()
    assert login(client, AUDITOR, make_auditor(app)).status_code == 302
    assert client.get(f"/invoices/{late}").status_code == 200


def test_exports_only_of_the_audited_years(app, auditor_client):
    s = app.config["SETTINGS"]
    mine = export.create_export(s, "2025").name
    other = export.create_export(s, "2026").name
    everything = export.create_export(s).name
    page = auditor_client.get("/kontrollprotokoll").get_data(as_text=True)
    links = [line for line in page.splitlines() if "/kontrollprotokoll/exporte/" in line]
    assert len(links) == 1 and mine in links[0]  # the control log itself names every export run
    resp = auditor_client.get(f"/kontrollprotokoll/exporte/{mine}")
    assert resp.status_code == 200 and resp.data.startswith(b"PK")
    for name in (other, everything, "gobd-export-2025-20200101-000000.zip", "invoices.sqlite3"):
        assert auditor_client.get(f"/kontrollprotokoll/exporte/{name}").status_code == 404
    assert auditor_client.get(f"/backups/exports/{mine}").status_code == 403


def test_auditor_of_all_years_sees_everything_read_only(app, client, data):
    assert login(client, "pruefer-alle", make_auditor(app, years=(), name="pruefer-alle")).status_code == 302
    page = client.get("/invoices").get_data(as_text=True)
    assert "2025-001" in page and "2026-001" in page and "alle Jahre" in page
    assert client.get(f"/invoices/{data['inv26']}/pdf").status_code == 200
    assert client.get(f"/expenses/{data['exp26']}").status_code == 200
    csrf = csrf_from(page)
    assert client.post(f"/invoices/{data['inv26']}/notes", data={"csrf_token": csrf, "notes": "x"}).status_code == 403


def test_related_records_outside_the_audited_years_show_only_their_number(app, client, data):
    from invoices import quotes as quotes_module
    from tests.test_year_lock import cancel

    s = app.config["SETTINGS"]
    conn = conn_of(app)
    quotes_module.set_status(conn, data["q25"], "accepted")
    from_quote = issue(s, conn, number="2026-002", issue_date="2026-04-07", from_quote=str(data["q25"]),
                       amount="1234,56")
    storno = cancel(s, conn, data["inv25"], date(2026, 1, 12))
    storno_number = conn.execute("SELECT number FROM invoices WHERE id = ?", (storno,)).fetchone()[0]
    conn.close()
    assert login(client, AUDITOR, make_auditor(app)).status_code == 302
    quote = client.get(f"/quotes/{data['q25']}").get_data(as_text=True)
    assert "Rechnung 2026-002 aus diesem Angebot erstellt (außerhalb der Prüfungsjahre)" in quote
    assert "1.234,56" not in quote and "07.04.2026" not in quote and f"/invoices/{from_quote}" not in quote
    invoice = client.get(f"/invoices/{data['inv25']}").get_data(as_text=True)
    assert f"Storniert durch die Stornorechnung {storno_number} (außerhalb der Prüfungsjahre)" in invoice
    assert f"/invoices/{storno}" not in invoice
    assert client.get(f"/invoices/{storno}").status_code == 404


def test_counts_and_categories_stay_within_the_audited_years(app, client, data):
    s = app.config["SETTINGS"]
    conn = conn_of(app)
    upload(s, conn)  # unreviewed, uploaded now (2026)
    conn.close()
    assert login(client, AUDITOR, make_auditor(app)).status_code == 302
    assert "Belege zu prüfen" not in client.get("/invoices?year=2025").get_data(as_text=True)
    for url in ("/expenses?year=2025", f"/expenses/{data['exp25']}"):
        assert "Werkzeug" not in client.get(url).get_data(as_text=True), url


def test_a_yearly_export_holds_nothing_of_other_years(app, client, data):
    """The reviewer's probe: a 2025-only auditor downloads the 2025 export; no CSV row belongs to 2026."""
    import csv
    import io

    from invoices import db as dbm

    s = app.config["SETTINGS"]
    conn = conn_of(app)
    dbm.add_external_receipt(conn, "2025-08-01", 5000, "PV-Einspeisung")
    dbm.add_external_receipt(conn, "2026-03-01", 7000, "Marktplatz 2026")
    conn.close()
    name = export.create_export(s, "2025").name
    assert login(client, AUDITOR, make_auditor(app)).status_code == 302
    resp = client.get(f"/kontrollprotokoll/exporte/{name}")
    assert resp.status_code == 200
    with zipfile.ZipFile(io.BytesIO(resp.data)) as zf:
        tables = {n[:-4]: list(csv.DictReader(io.StringIO(zf.read(n).decode()), delimiter=";"))
                  for n in zf.namelist() if n.endswith(".csv")}
    assert [r["source"] for r in tables["external_receipts"]] == ["PV-Einspeisung"]
    # Everything here was logged now, in 2026: none of it belongs into the 2025 export, nor the sender
    # configuration with its bank data in system_events.
    for table in ("system_events", "control_runs", "locked_years"):
        assert tables[table] == [], table
    assert [r["number"] for r in tables["invoices"]] == ["2025-001"]
    assert [r["number"] for r in tables["quotes"]] == ["A-2025-001"]
    assert {r["vendor"] for r in tables["expenses"]} == {"Hetzner Online GmbH"}
    dated = {"invoices": "issue_date", "quotes": "issue_date", "external_receipts": "received_on",
             "expenses": "paid_date"}
    for table, column in dated.items():
        assert all(r[column].startswith("2025") for r in tables[table]), table


# ── Login, expiry, revocation ─────────────────────────────────────────────


def login_rows(app):
    conn = conn_of(app)
    try:
        return [dict(r) for r in conn.execute("SELECT * FROM login_events ORDER BY id")]
    finally:
        conn.close()


def auditor_events(app):
    conn = conn_of(app)
    try:
        return [(r["action"], r["detail"]) for r in conn.execute("SELECT * FROM auditor_events ORDER BY id")]
    finally:
        conn.close()


def test_login_log_records_the_auditor_account_and_role(app, auditor_client):
    auditor_client.post("/logout", data={"csrf_token": csrf_from(auditor_client.get("/jahre").get_data(as_text=True))})
    rows = login_rows(app)
    assert [(r["event"], r["account"], r["role"]) for r in rows] == [
        ("login_ok", AUDITOR, "auditor"), ("logout", AUDITOR, "auditor")]


def test_wrong_auditor_password_counts_like_any_failure(app, client, capsys):
    make_auditor(app)
    for _ in range(auth.MAX_FAILURES):
        assert login(client, AUDITOR, "falsch").status_code == 401
    assert login(client, AUDITOR, "falsch").status_code == 429
    out = capsys.readouterr().out
    assert out == f"login failed ip={IP}\n" * auth.MAX_FAILURES  # the fail2ban line, unchanged
    assert {(r["event"], r["account"], r["role"]) for r in login_rows(app)} == {
        ("login_failed", AUDITOR, "auditor"), ("login_locked", AUDITOR, "auditor")}


def test_revoked_account_ends_its_session_and_cannot_log_in(app, client, data, capsys):
    password = make_auditor(app)
    assert login(client, AUDITOR, password).status_code == 302
    assert client.get("/invoices?year=2025").status_code == 200
    conn = conn_of(app)
    auditors.revoke(conn, AUDITOR, "Prüfung beendet")
    conn.close()
    resp = client.get("/invoices?year=2025")
    assert resp.status_code == 302 and resp.headers["Location"].startswith("/login")
    assert "widerrufen" in client.get("/login").get_data(as_text=True)
    assert client.get("/invoices?year=2025").headers["Location"].startswith("/login")  # the session is gone
    capsys.readouterr()
    resp = login(client, AUDITOR, password)
    assert resp.status_code == 403 and "Prüferzugang widerrufen" in resp.get_data(as_text=True)
    assert capsys.readouterr().out == ""  # the right password is no guess: no fail2ban line
    for _ in range(auth.MAX_FAILURES - 1):
        assert login(client, AUDITOR, password).status_code == 403
    # It still counts toward the lockout, so it cannot drive unlimited password checks.
    assert login(client, AUDITOR, password).status_code == 429
    assert capsys.readouterr().out == ""
    events = [(r["event"], r["detail"]) for r in login_rows(app)]
    assert ("session_ended", "Prüferzugang widerrufen") in events
    assert ("login_failed", "Prüferzugang widerrufen") in events
    assert auditor_events(app)[-1] == ("revoked", "Prüfung beendet")


class Tomorrow(date):
    @classmethod
    def today(cls):
        return TODAY + timedelta(days=1)


def test_expired_account_ends_its_session_and_the_expiry_is_logged_once(app, client, data, monkeypatch):
    password = make_auditor(app, until=TODAY)
    assert login(client, AUDITOR, password).status_code == 302
    assert client.get("/invoices?year=2025").status_code == 200
    monkeypatch.setattr(auditors, "date", Tomorrow)
    assert client.get("/invoices?year=2025").headers["Location"].startswith("/login")
    assert login(client, AUDITOR, password).status_code == 403
    assert auditor_events(app) == [("created", f"gültig bis {TODAY.isoformat()}, Jahre: 2025"),
                                   ("expired", f"abgelaufen, gültig bis {TODAY.isoformat()}")]
    conn = conn_of(app)
    with pytest.raises(auditors.ArchiveError, match="bereits abgelaufen"):
        auditors.revoke(conn, AUDITOR)
    assert chain.verify_chains(conn) == []
    conn.close()


def test_an_old_session_without_role_and_a_forged_role_are_handled(app, client, data):
    with client.session_transaction() as sess:
        sess["user"] = "testuser"  # a session from before roles were stored
    assert client.get("/backups").status_code == 200
    with client.session_transaction() as sess:
        sess["user"], sess["role"] = "niemand", "auditor"
    assert client.get("/invoices").headers["Location"].startswith("/login")
    with client.session_transaction() as sess:
        sess["user"], sess["role"] = "niemand", "owner"
    assert client.get("/invoices").headers["Location"].startswith("/login")


# ── Accounts ──────────────────────────────────────────────────────────────


@pytest.fixture
def store(env):
    s = load_settings()
    conn = db.connect(s.db_path)
    db.init_db(conn)
    yield s, conn
    conn.close()


def test_account_is_stored_with_a_hash_and_logged(store):
    _s, conn = store
    password = auditors.create(conn, AUDITOR, TODAY + timedelta(days=90), ("2024", "2025"), "testuser")
    row = conn.execute("SELECT * FROM auditor_accounts").fetchone()
    assert len(password) >= 24 and password not in row["password_hash"]
    assert row["password_hash"].startswith("scrypt:") and check_password_hash(row["password_hash"], password)
    assert row["years"] == "2024,2025"
    assert auditors.find(conn, AUDITOR).active
    assert [r["action"] for r in conn.execute("SELECT action FROM auditor_events")] == ["created"]
    assert chain.verify_chains(conn) == []


@pytest.mark.parametrize("name, until, owner, message", [
    ("pruefer", TODAY + timedelta(days=91), "testuser", "höchstens 90 Tage"),
    ("pruefer", TODAY - timedelta(days=1), "testuser", "höchstens 90 Tage"),
    ("testuser", TODAY, "testuser", "des Inhabers"),
    ("Prüfer", TODAY, "testuser", "Benutzername"),
    ("ab", TODAY, "testuser", "Benutzername"),
])
def test_create_refuses(store, name, until, owner, message):
    _s, conn = store
    with pytest.raises(auditors.ArchiveError, match=message):
        auditors.create(conn, name, until, (), owner)


def test_names_are_never_reused_and_input_is_checked(store):
    _s, conn = store
    auditors.create(conn, AUDITOR, TODAY, (), "testuser")
    auditors.revoke(conn, AUDITOR)
    with pytest.raises(auditors.ArchiveError, match="gab es schon"):
        auditors.create(conn, AUDITOR, TODAY, (), "testuser")
    with pytest.raises(auditors.ArchiveError, match="bereits widerrufen"):
        auditors.revoke(conn, AUDITOR)
    with pytest.raises(auditors.ArchiveError, match="Keinen Prüferzugang"):
        auditors.revoke(conn, "unbekannt")
    assert auditors.parse_years(" 2025,2024 2025") == ("2024", "2025")
    for bad in ("25", "1980", str(TODAY.year + 1), "2025; DROP"):
        with pytest.raises(auditors.ArchiveError, match="Prüfungsjahr"):
            auditors.parse_years(bad)
    with pytest.raises(auditors.ArchiveError, match="höchstens 90 Tage"):
        auditors.parse_valid_until((TODAY + timedelta(days=91)).isoformat())
    with pytest.raises(auditors.ArchiveError, match="JJJJ-MM-TT"):
        auditors.parse_valid_until("morgen")


def test_tables_are_protected_and_a_silent_change_is_detected(store):
    _s, conn = store
    auditors.create(conn, AUDITOR, TODAY + timedelta(days=10), ("2025",), "testuser")
    for sql in ("UPDATE auditor_accounts SET years = ''", "DELETE FROM auditor_accounts",
                "UPDATE auditor_events SET detail = ''", "DELETE FROM auditor_events"):
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(sql)
    auditors.revoke(conn, AUDITOR)
    with pytest.raises(sqlite3.IntegrityError, match="created once and ends once"):
        db._append(conn, "auditor_events", {"account_id": 1, "at": db.now_iso(), "action": "expired"})
    conn.rollback()
    with conn:
        conn.execute("DROP TRIGGER auditor_accounts_no_update")
        conn.execute("UPDATE auditor_accounts SET valid_until = '2099-12-31'")
    problems = chain.verify_chains(conn)
    assert (f"Prüferzugang {AUDITOR}", "Datensatz ohne protokollierte Änderung verändert") in problems
    assert ("Datenbank", "Schutz-Trigger fehlt: auditor_accounts_no_update") in problems
    db.init_db(conn)
    assert db.last_system_event(conn, "trigger_missing")["detail"] == "auditor_accounts_no_update"


def test_not_in_the_export_but_in_the_backup(store):
    s, conn = store
    auditors.create(conn, AUDITOR, TODAY, (), "testuser")
    with zipfile.ZipFile(export.create_export(s)) as zf:
        names = zf.namelist()
        index = zf.read("index.xml").decode()
    assert not any(n.startswith("auditor_") for n in names) and "auditor_" not in index
    path = backup.create_backup(s)
    assert backup.verify_backup(path)["chain_heads"]["auditor_events"]["id"] == 1
    backup.restore_test(s, path)  # raises on a broken chain or a head that differs from the manifest


MIGRATION = "auditor accounts: read-only access for an Außenprüfung (Z1)"


def test_verify_passes_on_a_database_from_before_the_migration(env, monkeypatch):
    from tests.test_year_lock import cancel, lock, paid_2025

    s = load_settings()
    conn = db.connect(s.db_path)
    number = next(i for i, (d, _) in enumerate(db.MIGRATIONS, start=1) if d == MIGRATION)
    assert number == 14
    with monkeypatch.context() as m:
        m.setattr(db, "MIGRATIONS", db.MIGRATIONS[:number - 1])
        m.setattr(db, "CHAINED_TABLES", tuple(t for t in db.CHAINED_TABLES if t != "auditor_events"))
        db.init_db(conn)
        issue(s, conn)
        cancel(s, conn, issue(s, conn, number="2025-002"), date(2025, 12, 2))
        paid_2025(s, conn)
        db.add_external_receipt(conn, "2025-08-01", 5000, "PV-Einspeisung")
        lock(conn)
        assert chain.verify_chains(conn) == []
        states = {(t, r["id"]): db.record_state_hash(conn, t, r["id"])
                  for t in ("invoices", "expenses") for r in conn.execute(f"SELECT id FROM {t}")}
        heads = chain.chain_heads(conn)
        hashes = {t: [r[0] for r in conn.execute(f"SELECT hash FROM {t} ORDER BY id")] for t in heads}

    assert cli.main(["verify"]) == 0  # runs init_db, so this migrates
    assert db.schema_version(conn) == len(db.MIGRATIONS)
    assert f"{number}: {MIGRATION}" in [r[0] for r in conn.execute(
        "SELECT detail FROM system_events WHERE action = 'schema_migration'")]
    assert {k: db.record_state_hash(conn, *k) for k in states} == states
    assert chain.compare_heads(conn, heads) == []
    for table, before in hashes.items():
        assert [r[0] for r in conn.execute(f"SELECT hash FROM {table} ORDER BY id")][:len(before)] == before
    assert {"auditor_accounts_no_update", "auditor_accounts_no_delete", "auditor_events_append_only_update",
            "auditor_events_append_only_delete", "auditor_events_final"} <= db.expected_triggers(number)
    auditors.create(conn, AUDITOR, TODAY, ("2025",), "testuser")
    assert cli.main(["verify"]) == 0
    conn.close()


# ── Account management: CLI and page ─────────────────────────────────────


def test_cli_creates_lists_and_revokes(env, capsys):
    until = (TODAY + timedelta(days=14)).isoformat()
    assert cli.main(["auditor-create", AUDITOR, "--until", until, "--years", "2025"]) == 0
    out = capsys.readouterr().out
    password = out.split("Passwort (wird nur jetzt angezeigt): ")[1].strip()
    conn = db.connect(load_settings().db_path)
    assert check_password_hash(auditors.find(conn, AUDITOR).password_hash, password)
    conn.close()
    assert cli.main(["auditor-create", "pruefer-2", "--until", (TODAY + timedelta(days=100)).isoformat()]) == 1
    assert "höchstens 90 Tage" in capsys.readouterr().err
    assert cli.main(["auditors"]) == 0
    assert f"{AUDITOR}: aktiv, gültig bis {until}, Jahre: 2025" in capsys.readouterr().out
    assert cli.main(["auditor-revoke", AUDITOR, "--reason", "Prüfung beendet"]) == 0
    assert cli.main(["auditor-revoke", AUDITOR]) == 1
    capsys.readouterr()
    assert cli.main(["auditors"]) == 0
    assert f"{AUDITOR}: widerrufen seit" in capsys.readouterr().out


def test_cli_refuses_without_the_owner_name(env, monkeypatch, capsys):
    monkeypatch.delenv("INVOICES_USERNAME")
    assert cli.main(["auditor-create", AUDITOR, "--until", TODAY.isoformat()]) == 1
    assert "INVOICES_USERNAME" in capsys.readouterr().err
    monkeypatch.setenv("INVOICES_USERNAME", " ")
    assert cli.main(["auditor-create", AUDITOR, "--until", TODAY.isoformat()]) == 1


def test_owner_page_creates_shows_the_password_once_and_revokes(app, logged_in):
    page = logged_in.get("/pruefer").get_data(as_text=True)
    assert "Neuen Zugang anlegen" in page
    until = (TODAY + timedelta(days=20)).isoformat()
    resp = logged_in.post("/pruefer", data={"csrf_token": csrf_from(page), "username": AUDITOR,
                                            "valid_until": until, "years": "2025"})
    html = resp.get_data(as_text=True)
    assert resp.status_code == 200 and "Passwort:" in html
    password = html.split('<code class="hash">')[1].split("</code>")[0]
    assert password not in (resp.headers.get("Set-Cookie") or "")
    assert password not in logged_in.get("/pruefer").get_data(as_text=True)  # shown once
    conn = conn_of(app)
    assert check_password_hash(auditors.find(conn, AUDITOR).password_hash, password)
    conn.close()
    bad = logged_in.post("/pruefer", data={"csrf_token": csrf_from(page), "username": "x2",
                                           "valid_until": until, "years": ""})
    assert bad.status_code == 400 and "Benutzername" in bad.get_data(as_text=True)
    resp = logged_in.post(f"/pruefer/{AUDITOR}/widerrufen", data={"csrf_token": csrf_from(page), "reason": ""})
    assert resp.status_code == 302
    page = logged_in.get("/pruefer").get_data(as_text=True)
    assert "widerrufen" in page and "Angelegt" in page

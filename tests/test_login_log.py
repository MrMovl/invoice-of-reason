"""Persistent login log (docs/GOBD.md item 14): what is logged, what never is, the flood cap, the
hash chain and triggers, the migration, the page and the export."""

import sqlite3
import zipfile
from datetime import datetime, timedelta, timezone

import pytest

from invoices import auth, chain, cli, db, export, loginlog
from invoices.config import load_settings
from tests.conftest import PASSWORD, csrf_from

IP = "192.0.2.17"
OTHER_IP = "198.51.100.4"
UA = "Mozilla/5.0 (X11; Linux x86_64) Testbrowser/1.0 " + "x" * 300


def rows(app):
    conn = db.connect(app.config["SETTINGS"].db_path)
    try:
        return [dict(r) for r in conn.execute("SELECT * FROM login_events ORDER BY id")]
    finally:
        conn.close()


def post_login(client, username="testuser", password=PASSWORD, ip=IP, ua=UA):
    csrf = csrf_from(client.get("/login").get_data(as_text=True))
    return client.post("/login", data={"username": username, "password": password, "csrf_token": csrf},
                       headers={"X-Real-IP": ip, "User-Agent": ua})


class Clock:
    def __init__(self):
        self.now = datetime(2026, 12, 4, 9, 0, tzinfo=timezone.utc)

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += timedelta(seconds=seconds)


@pytest.fixture
def store(env):
    s = load_settings()
    conn = db.connect(s.db_path)
    db.init_db(conn)
    yield s, conn
    conn.close()


@pytest.fixture
def log(store):
    s, conn = store
    clock = Clock()
    return loginlog.LoginLog(s.db_path, clock), clock, conn


def events(conn):
    return [(r["event"], r["count"]) for r in conn.execute("SELECT event, count FROM login_events ORDER BY id")]


# ── What is logged ────────────────────────────────────────────────────────


def test_login_and_logout_are_logged_with_account_role_network_and_short_agent(client, app):
    assert post_login(client).status_code == 302
    csrf = csrf_from(client.get("/invoices/new").get_data(as_text=True))
    client.post("/logout", data={"csrf_token": csrf}, headers={"X-Real-IP": IP, "User-Agent": UA})
    ok, out = rows(app)
    assert ok["event"] == "login_ok" and out["event"] == "logout"
    for r in (ok, out):
        assert (r["account"], r["role"], r["ip"], r["count"]) == ("testuser", "owner", "192.0.2.0/24", 1)
        assert r["user_agent"] == UA[:loginlog.USER_AGENT_MAX]
        assert r["at"].endswith("+00:00")


def test_failures_never_store_a_password_or_an_unknown_name(client, app, capsys):
    post_login(client, password="Geheim-Falsch-1")
    post_login(client, username="Geheim-Falsch-2", password="egal", ip=OTHER_IP)
    known, unknown = rows(app)
    assert (known["event"], known["account"], known["role"]) == ("login_failed", "testuser", "owner")
    assert (unknown["event"], unknown["account"], unknown["detail"]) == ("login_failed", "", loginlog.UNKNOWN_ACCOUNT)
    dump = "\n".join(db.connect(app.config["SETTINGS"].db_path).iterdump())
    assert "Geheim-Falsch" not in dump and PASSWORD not in dump
    # The fail2ban line on stdout stays exactly as it was.
    assert capsys.readouterr().out == f"login failed ip={IP}\nlogin failed ip={OTHER_IP}\n"


def test_locked_attempts_are_logged_without_reading_the_password(client, app):
    for _ in range(auth.MAX_FAILURES):
        post_login(client, password="nope")
    assert post_login(client).status_code == 429
    # The first failure and the first refusal at once; the other failures wait in the open window.
    assert [(r["event"], r["count"]) for r in rows(app)] == [("login_failed", 1), ("login_locked", 1)]
    app.extensions["login_log"].flush()
    assert [(r["event"], r["count"]) for r in rows(app)][2:] == [("login_failed", auth.MAX_FAILURES - 1)]
    assert rows(app)[1]["account"] == "testuser"


def test_rejected_and_expired_sessions_are_logged_once(client, app):
    client.set_cookie("invoices_session", "forged.cookie.value")
    assert client.get("/invoices", headers={"X-Real-IP": IP}).status_code == 302
    assert client.get("/invoices", headers={"X-Real-IP": IP}).status_code == 302  # cookie was dropped
    assert [r["event"] for r in rows(app)] == ["session_rejected"]

    post_login(client)
    app.config["PERMANENT_SESSION_LIFETIME"] = timedelta(seconds=-1)  # every session is now expired
    assert client.get("/invoices", headers={"X-Real-IP": IP}).status_code == 302
    expired = rows(app)[-1]
    assert (expired["event"], expired["account"], expired["role"]) == ("session_expired", "testuser", "owner")


def test_a_visitor_of_the_login_page_is_no_rejected_session(client, app):
    client.get("/login")  # sets a session cookie holding only the CSRF token
    client.get("/invoices")
    assert rows(app) == []


def test_a_failing_log_write_never_breaks_the_login(client, app, monkeypatch, capsys):
    def broken(*_args, **_kwargs):
        raise sqlite3.OperationalError("database is locked")

    with monkeypatch.context() as m:
        m.setattr(loginlog.LoginLog, "_insert", broken)
        assert post_login(client, password="nope").status_code == 401
        assert post_login(client).status_code == 302
        captured = capsys.readouterr()
        assert captured.out == f"login failed ip={IP}\n"
        assert "login log write failed: OperationalError: database is locked" in captured.err
        assert client.get("/invoices").status_code == 200
        assert rows(app) == []
    # Nothing was lost: the kept rows go out with the next write.
    app.extensions["login_log"].flush()
    assert [r["event"] for r in rows(app)] == ["login_failed", "login_ok"]


def failing_once(monkeypatch, times=1):
    real = loginlog.LoginLog._insert
    left = [times]

    def insert(self, rows):
        if left[0]:
            left[0] -= 1
            raise sqlite3.OperationalError("database is locked")
        return real(self, rows)

    monkeypatch.setattr(loginlog.LoginLog, "_insert", insert)


def test_a_failed_first_row_of_a_window_is_written_later(log, monkeypatch):
    lg, clock, conn = log
    failing_once(monkeypatch)
    lg.record("login_failed", ip=IP, account="testuser", role="owner")
    assert events(conn) == []
    lg.record("login_failed", ip=IP, account="testuser", role="owner")  # collapsed, nothing to write
    clock.advance(61)
    lg.record("login_failed", ip=IP, account="testuser", role="owner")
    assert events(conn) == [("login_failed", 1), ("login_failed", 1), ("login_failed", 1)]
    assert conn.execute("SELECT at FROM login_events WHERE id = 1").fetchone()[0] == "2026-12-04T09:00:00+00:00"
    assert chain.verify_chains(conn) == []


def test_a_failed_summary_write_never_drops_the_login(log, monkeypatch):
    lg, clock, conn = log
    for _ in range(5):
        lg.record("login_failed", ip=IP)
    failing_once(monkeypatch)
    lg.record("login_ok", ip=IP, account="testuser", role="owner")  # summary and login fail together
    assert events(conn) == [("login_failed", 1)]
    lg.record("logout", ip=IP, account="testuser", role="owner")
    assert events(conn) == [("login_failed", 1), ("login_failed", 4), ("login_ok", 1), ("logout", 1)]


def test_writes_wait_at_most_the_busy_timeout_and_do_not_queue(log):
    import threading
    import time

    lg, _clock, conn = log
    blocker = sqlite3.connect(lg.db_path)
    blocker.execute("BEGIN IMMEDIATE")  # e.g. a backup or another write holding the lock
    durations = []

    def login(i):
        start = time.monotonic()
        lg.record("login_ok", ip=f"203.0.113.{i}", account="testuser", role="owner")
        durations.append(time.monotonic() - start)

    threads = [threading.Thread(target=login, args=(i,)) for i in range(4)]
    start = time.monotonic()
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    elapsed = time.monotonic() - start
    blocker.rollback()
    blocker.close()
    bound = loginlog.BUSY_TIMEOUT_SECONDS + 1
    assert len(durations) == 4 and max(durations) < bound and elapsed < bound
    assert events(conn) == []
    lg.flush()
    assert events(conn) == [("login_ok", 1)] * 4
    assert chain.verify_chains(conn) == []


def test_kept_rows_are_capped(log, monkeypatch, capsys):
    lg, _clock, conn = log
    monkeypatch.setattr(loginlog, "MAX_RETRY", 3)
    failing_once(monkeypatch, times=5)
    for _ in range(5):
        lg.record("logout", ip=IP)
    assert "login log dropped" in capsys.readouterr().err
    lg.flush()
    assert events(conn) == [("logout", 1)] * 3


def test_unknown_events_are_refused(log):
    lg, _clock, _conn = log
    with pytest.raises(ValueError):
        lg.record("password_changed", ip=IP)


def test_short_ip():
    assert loginlog.short_ip("192.0.2.17") == "192.0.2.0/24"
    assert loginlog.short_ip("2001:db8:1:2::5") == "2001:db8:1::/48"
    assert loginlog.short_ip("unknown") == ""
    assert loginlog.short_user_agent("a\x00b\nc") == "abc"
    assert loginlog.short_user_agent("Firefox\u202egnp.exe\u2066x\u2069\x1b[31m\u200f") == "Firefoxgnp.exex[31m"


def test_control_and_bidi_characters_in_the_user_agent_are_not_stored(client, app):
    post_login(client, ua="Evil\u202eBrowser\x07\u2067/1.0\u200e")
    assert rows(app)[0]["user_agent"] == "EvilBrowser/1.0"


# ── Flood cap ─────────────────────────────────────────────────────────────


def test_failures_from_one_client_within_a_minute_become_one_summary_row(log):
    lg, clock, conn = log
    for _ in range(50):
        lg.record("login_failed", ip=IP, account="testuser", role="owner")
        clock.advance(1)
    assert events(conn) == [("login_failed", 1)]
    clock.advance(30)  # window over; the next event writes the summary first
    lg.record("login_failed", ip=IP, account="testuser", role="owner")
    assert events(conn) == [("login_failed", 1), ("login_failed", 49), ("login_failed", 1)]
    summary = conn.execute("SELECT * FROM login_events WHERE id = 2").fetchone()
    assert (summary["first_at"], summary["at"]) == ("2026-12-04T09:00:01+00:00", "2026-12-04T09:00:49+00:00")
    assert summary["account"] == "testuser" and summary["detail"] == loginlog.SUMMARY
    assert chain.verify_chains(conn) == []


def test_other_clients_and_events_have_their_own_window(log):
    lg, _clock, conn = log
    lg.record("login_failed", ip=IP)
    lg.record("login_failed", ip=OTHER_IP)
    lg.record("login_locked", ip=IP)
    lg.record("login_failed", ip=IP)
    assert events(conn) == [("login_failed", 1), ("login_failed", 1), ("login_locked", 1)]
    lg.record("login_ok", ip=IP, account="testuser", role="owner")  # a login writes what is open
    assert events(conn)[3:] == [("login_failed", 1), ("login_ok", 1)]
    pending = conn.execute("SELECT * FROM login_events WHERE id = 4").fetchone()
    assert pending["detail"] == f"{loginlog.SUMMARY}, darunter {loginlog.UNKNOWN_ACCOUNT}"


def test_above_the_hourly_cap_all_clients_share_one_row(log, monkeypatch):
    lg, clock, conn = log
    monkeypatch.setattr(loginlog, "HOURLY_ROW_CAP", 5)
    for i in range(1000):  # a botnet: every attempt from another address
        lg.record("login_failed", ip=f"203.0.113.{i % 250}" if i < 500 else f"2001:db8:{i}::1")
        clock.advance(2)
    assert conn.execute("SELECT COUNT(*) FROM login_events").fetchone()[0] <= 2 * 5 + 2
    lg.flush()
    total = conn.execute("SELECT SUM(count) FROM login_events").fetchone()[0]
    assert total == 1000  # nothing is lost, only collapsed
    overflow = conn.execute("SELECT * FROM login_events WHERE detail = ?", (loginlog.OVERFLOW + ", darunter "
                                                                          + loginlog.UNKNOWN_ACCOUNT,)).fetchall()
    assert overflow and all(r["ip"] == "" for r in overflow)
    assert chain.verify_chains(conn) == []


def test_rows_stay_bounded_under_a_long_attack_from_one_client(log):
    lg, clock, conn = log
    for _ in range(24 * 60 * 6):  # one attempt every 10 seconds for a day
        lg.record("login_failed", ip=IP)
        clock.advance(10)
    count, attempts = conn.execute("SELECT COUNT(*), SUM(count) FROM login_events").fetchone()
    assert count <= 24 * (loginlog.HOURLY_ROW_CAP + 3)
    lg.flush()
    assert conn.execute("SELECT SUM(count) FROM login_events").fetchone()[0] == 24 * 60 * 6 > attempts


# ── Chain, triggers, migration ────────────────────────────────────────────


def test_login_log_is_append_only_and_chained(log):
    lg, _clock, conn = log
    lg.record("login_ok", ip=IP, account="testuser", role="owner")
    for sql in ("UPDATE login_events SET ip = ''", "DELETE FROM login_events"):
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            conn.execute(sql)
    assert "login_events" in chain.chain_heads(conn)
    with conn:
        conn.execute("DROP TRIGGER login_events_append_only_update")
        conn.execute("UPDATE login_events SET ip = '198.51.100.0/24'")
    problems = chain.verify_chains(conn)
    assert ("Anmeldeprotokoll #1", "Hash-Kette unterbrochen (Eintrag verändert)") in problems
    assert ("Datenbank", "Schutz-Trigger fehlt: login_events_append_only_update") in problems
    db.init_db(conn)
    assert db.last_system_event(conn, "trigger_missing")["detail"] == "login_events_append_only_update"


MIGRATION = "login log: authentication events"


def test_verify_passes_on_a_database_from_before_the_migration(env, monkeypatch):
    from tests.test_year_lock import cancel, issue, lock, paid_2025

    s = load_settings()
    conn = db.connect(s.db_path)
    number = next(i for i, (d, _) in enumerate(db.MIGRATIONS, start=1) if d == MIGRATION)
    assert number == 13
    with monkeypatch.context() as m:
        m.setattr(db, "MIGRATIONS", db.MIGRATIONS[:number - 1])
        m.setattr(db, "CHAINED_TABLES", tuple(t for t in db.CHAINED_TABLES if t != "login_events"))
        db.init_db(conn)
        issue(s, conn)
        cancel(s, conn, issue(s, conn, number="2025-002"), datetime(2025, 12, 2).date())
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
    assert {"login_events_append_only_update", "login_events_append_only_delete"} <= db.expected_triggers(number)
    loginlog.LoginLog(s.db_path).record("login_ok", ip=IP, account="testuser", role="owner")
    assert cli.main(["verify"]) == 0
    conn.close()


# ── Page, hint, export ────────────────────────────────────────────────────


def test_page_requires_login_and_filters(client, app):
    assert client.get("/anmeldungen").headers["Location"].startswith("/login")
    post_login(client, password="nope", ip=OTHER_IP)
    post_login(client)
    page = client.get("/anmeldungen").get_data(as_text=True)
    assert "Anmeldeprotokoll" in page and "198.51.100.0/24" in page and "192.0.2.0/24" in page
    assert "Fehlversuch" in page and "Testbrowser/1.0" in page
    only_ok = client.get("/anmeldungen?event=login_ok").get_data(as_text=True)
    assert "198.51.100.0/24" not in only_ok and "192.0.2.0/24" in only_ok
    today = datetime.now(timezone.utc).date()
    assert "192.0.2.0/24" in client.get(f"/anmeldungen?von={today}&bis={today}").get_data(as_text=True)
    none = client.get(f"/anmeldungen?bis={today - timedelta(days=1)}&von=kaputt").get_data(as_text=True)
    assert "Keine Einträge für diese Filter" in none
    assert "Anmeldeprotokoll" in client.get("/backups").get_data(as_text=True)


def test_many_failures_since_the_previous_login_show_a_hint(client, app):
    post_login(client)
    for i in range(loginlog.FAILURE_HINT_THRESHOLD):
        post_login(client, password="nope", ip=f"203.0.113.{i}")
    resp = post_login(client)
    assert resp.status_code == 302
    page = client.get(resp.headers["Location"]).get_data(as_text=True)
    assert f"{loginlog.FAILURE_HINT_THRESHOLD} fehlgeschlagene Anmeldeversuche seit der vorherigen Anmeldung" in page
    assert '<a href="/anmeldungen">Anmeldeprotokoll ansehen</a>' in page  # a link, not escaped text
    assert "fehlgeschlagene Anmeldeversuche" in client.get("/anmeldungen").get_data(as_text=True)
    post_login(client)  # a further login without failures in between: no hint
    assert "fehlgeschlagene Anmeldeversuche" not in client.get("/anmeldungen").get_data(as_text=True)


def test_the_login_log_is_not_in_the_z3_export(store):
    s, conn = store
    loginlog.LoginLog(s.db_path).record("login_ok", ip=IP, account="testuser", role="owner")
    with zipfile.ZipFile(export.create_export(s)) as zf:
        names = zf.namelist()
        readme = zf.read("README.txt").decode()
        index = zf.read("index.xml").decode()
    assert "login_events.csv" not in names and "login_events" not in index
    assert "Nicht enthalten sind nur das Anmeldeprotokoll (login_events)" in readme


def test_the_login_log_is_in_the_backup_and_checked_by_the_restore_test(store):
    from invoices import backup

    s, conn = store
    loginlog.LoginLog(s.db_path).record("login_ok", ip=IP, account="testuser", role="owner")
    path = backup.create_backup(s)
    assert backup.verify_backup(path)["chain_heads"]["login_events"]["id"] == 1
    backup.restore_test(s, path)
    assert conn.execute("SELECT kind, ok FROM control_runs ORDER BY id DESC").fetchone()[:] == ("restore_test", 1)

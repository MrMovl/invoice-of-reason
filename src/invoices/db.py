"""SQLite storage. The schema enforces that issued invoices keep their identity:
number, amounts, dates and the archived PDF hash can never be changed or deleted.
Uploaded expense documents are equally fixed; only their booking data can be corrected."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS invoices (
    id              INTEGER PRIMARY KEY,
    number          TEXT NOT NULL UNIQUE,
    issue_date      TEXT NOT NULL,             -- ISO yyyy-mm-dd
    service_date    TEXT NOT NULL,             -- as printed
    due_date        TEXT,                      -- ISO, NULL for imports without one
    customer_name   TEXT NOT NULL,
    customer_street TEXT NOT NULL DEFAULT '',
    customer_city   TEXT NOT NULL DEFAULT '',
    title           TEXT NOT NULL,
    description     TEXT NOT NULL DEFAULT '',
    amount_cents    INTEGER NOT NULL,
    status          TEXT NOT NULL DEFAULT 'open'
                    CHECK (status IN ('open', 'paid', 'cancelled')),
    paid_date       TEXT,
    notes           TEXT NOT NULL DEFAULT '',
    source          TEXT NOT NULL CHECK (source IN ('generated', 'imported')),
    pdf_path        TEXT NOT NULL UNIQUE,      -- relative to the archive dir
    pdf_sha256      TEXT NOT NULL,
    pdf_size        INTEGER NOT NULL,
    payload_json    TEXT NOT NULL,             -- full input incl. sender snapshot
    retain_until    TEXT NOT NULL,             -- ISO date
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS events (
    id          INTEGER PRIMARY KEY,
    invoice_id  INTEGER NOT NULL REFERENCES invoices(id),
    at          TEXT NOT NULL,
    action      TEXT NOT NULL,
    detail      TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_invoices_issue_date ON invoices(issue_date);
CREATE INDEX IF NOT EXISTS idx_events_invoice ON events(invoice_id);

CREATE TRIGGER IF NOT EXISTS invoices_no_delete
BEFORE DELETE ON invoices
BEGIN
    SELECT RAISE(ABORT, 'archived invoices cannot be deleted');
END;

CREATE TRIGGER IF NOT EXISTS invoices_immutable
BEFORE UPDATE OF number, issue_date, service_date, due_date, customer_name,
    customer_street, customer_city, title, description, amount_cents, source,
    pdf_path, pdf_sha256, pdf_size, payload_json, retain_until, created_at
ON invoices
BEGIN
    SELECT RAISE(ABORT, 'archived invoice fields are immutable');
END;

CREATE TRIGGER IF NOT EXISTS events_append_only_update
BEFORE UPDATE ON events
BEGIN
    SELECT RAISE(ABORT, 'events are append-only');
END;

CREATE TRIGGER IF NOT EXISTS events_append_only_delete
BEFORE DELETE ON events
BEGIN
    SELECT RAISE(ABORT, 'events are append-only');
END;

CREATE TABLE IF NOT EXISTS expenses (
    id                INTEGER PRIMARY KEY,
    vendor            TEXT NOT NULL DEFAULT '',
    invoice_number    TEXT NOT NULL DEFAULT '',
    expense_date      TEXT,                      -- ISO, date on the document
    amount_cents      INTEGER CHECK (amount_cents IS NULL OR amount_cents > 0),
    category          TEXT NOT NULL DEFAULT '',
    status            TEXT NOT NULL DEFAULT 'paid'
                      CHECK (status IN ('paid', 'open', 'void')),
    paid_date         TEXT,                      -- ISO, NULL = same as expense_date
    notes             TEXT NOT NULL DEFAULT '',
    reviewed          INTEGER NOT NULL DEFAULT 0 CHECK (reviewed IN (0, 1)),
    doc_path          TEXT NOT NULL UNIQUE,      -- relative to the expenses dir
    doc_sha256        TEXT NOT NULL UNIQUE,
    doc_size          INTEGER NOT NULL,
    doc_type          TEXT NOT NULL CHECK (doc_type IN ('pdf', 'jpg', 'png')),
    original_filename TEXT NOT NULL DEFAULT '',
    doc_text          TEXT NOT NULL DEFAULT '',  -- PDF text layer, for search
    suggestion_json   TEXT NOT NULL,             -- values read from the document at upload
    retain_until      TEXT NOT NULL,             -- ISO date
    created_at        TEXT NOT NULL,
    updated_at        TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS expense_events (
    id          INTEGER PRIMARY KEY,
    expense_id  INTEGER NOT NULL REFERENCES expenses(id),
    at          TEXT NOT NULL,
    action      TEXT NOT NULL,
    detail      TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_expenses_expense_date ON expenses(expense_date);
CREATE INDEX IF NOT EXISTS idx_expense_events_expense ON expense_events(expense_id);

CREATE TRIGGER IF NOT EXISTS expenses_no_delete
BEFORE DELETE ON expenses
BEGIN
    SELECT RAISE(ABORT, 'archived expenses cannot be deleted');
END;

CREATE TRIGGER IF NOT EXISTS expenses_immutable
BEFORE UPDATE OF doc_path, doc_sha256, doc_size, doc_type, original_filename, doc_text,
    suggestion_json, retain_until, created_at
ON expenses
BEGIN
    SELECT RAISE(ABORT, 'archived expense documents are immutable');
END;

CREATE TRIGGER IF NOT EXISTS expense_events_append_only_update
BEFORE UPDATE ON expense_events
BEGIN
    SELECT RAISE(ABORT, 'events are append-only');
END;

CREATE TRIGGER IF NOT EXISTS expense_events_append_only_delete
BEFORE DELETE ON expense_events
BEGIN
    SELECT RAISE(ABORT, 'events are append-only');
END;
"""


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def connect(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA synchronous = FULL")
    return conn


# Schema changes after the initial schema. Each entry runs once, in order, inside one
# transaction with foreign keys off (checked before commit), and is recorded in system_events
# (GoBD Rz. 142: migrations are documented).
# PRAGMA user_version holds the number of applied migrations. Never edit an applied entry.
MIGRATIONS: list[tuple[str, str | Callable[[sqlite3.Connection], None]]] = [
    (
        "system_events and control_runs",
        """
        CREATE TABLE system_events (
            id      INTEGER PRIMARY KEY,
            at      TEXT NOT NULL,
            action  TEXT NOT NULL,             -- version, schema_migration, config_changed
            detail  TEXT NOT NULL DEFAULT ''
        );
        CREATE TRIGGER system_events_append_only_update BEFORE UPDATE ON system_events
        BEGIN SELECT RAISE(ABORT, 'events are append-only'); END;
        CREATE TRIGGER system_events_append_only_delete BEFORE DELETE ON system_events
        BEGIN SELECT RAISE(ABORT, 'events are append-only'); END;

        CREATE TABLE control_runs (
            id          INTEGER PRIMARY KEY,
            at          TEXT NOT NULL,
            kind        TEXT NOT NULL,         -- verify, backup, restore_test, export
            ok          INTEGER NOT NULL CHECK (ok IN (0, 1)),
            detail      TEXT NOT NULL DEFAULT '',
            app_version TEXT NOT NULL DEFAULT ''
        );
        CREATE TRIGGER control_runs_append_only_update BEFORE UPDATE ON control_runs
        BEGIN SELECT RAISE(ABORT, 'control runs are append-only'); END;
        CREATE TRIGGER control_runs_append_only_delete BEFORE DELETE ON control_runs
        BEGIN SELECT RAISE(ABORT, 'control runs are append-only'); END;
        """,
    ),
    ("hash chain over all logs", lambda conn: _introduce_hash_chain(conn)),
    (
        "expenses: allow XML e-invoices (doc_type 'xml')",
        # SQLite cannot alter a CHECK constraint: rebuild the table (sqlite.org/lang_altertable.html,
        # "other kinds of table schema changes"). DROP TABLE fires no DELETE trigger; the
        # triggers go with the old table and are recreated unchanged. migrate() switches foreign
        # keys off around the rebuild and runs foreign_key_check before committing.
        """
        CREATE TABLE expenses_new (
            id                INTEGER PRIMARY KEY,
            vendor            TEXT NOT NULL DEFAULT '',
            invoice_number    TEXT NOT NULL DEFAULT '',
            expense_date      TEXT,
            amount_cents      INTEGER CHECK (amount_cents IS NULL OR amount_cents > 0),
            category          TEXT NOT NULL DEFAULT '',
            status            TEXT NOT NULL DEFAULT 'paid'
                              CHECK (status IN ('paid', 'open', 'void')),
            paid_date         TEXT,
            notes             TEXT NOT NULL DEFAULT '',
            reviewed          INTEGER NOT NULL DEFAULT 0 CHECK (reviewed IN (0, 1)),
            doc_path          TEXT NOT NULL UNIQUE,
            doc_sha256        TEXT NOT NULL UNIQUE,
            doc_size          INTEGER NOT NULL,
            doc_type          TEXT NOT NULL CHECK (doc_type IN ('pdf', 'jpg', 'png', 'xml')),
            original_filename TEXT NOT NULL DEFAULT '',
            doc_text          TEXT NOT NULL DEFAULT '',  -- PDF text layer or e-invoice rendering
            suggestion_json   TEXT NOT NULL,
            retain_until      TEXT NOT NULL,
            created_at        TEXT NOT NULL,
            updated_at        TEXT NOT NULL
        );
        INSERT INTO expenses_new (id, vendor, invoice_number, expense_date, amount_cents, category,
            status, paid_date, notes, reviewed, doc_path, doc_sha256, doc_size, doc_type,
            original_filename, doc_text, suggestion_json, retain_until, created_at, updated_at)
        SELECT id, vendor, invoice_number, expense_date, amount_cents, category,
            status, paid_date, notes, reviewed, doc_path, doc_sha256, doc_size, doc_type,
            original_filename, doc_text, suggestion_json, retain_until, created_at, updated_at
        FROM expenses;
        DROP TABLE expenses;
        ALTER TABLE expenses_new RENAME TO expenses;
        CREATE INDEX idx_expenses_expense_date ON expenses(expense_date);
        CREATE TRIGGER expenses_no_delete
        BEFORE DELETE ON expenses
        BEGIN
            SELECT RAISE(ABORT, 'archived expenses cannot be deleted');
        END;
        CREATE TRIGGER expenses_immutable
        BEFORE UPDATE OF doc_path, doc_sha256, doc_size, doc_type, original_filename, doc_text,
            suggestion_json, retain_until, created_at
        ON expenses
        BEGIN
            SELECT RAISE(ABORT, 'archived expense documents are immutable');
        END;
        """,
    ),
    (
        "payment_method on invoices and expenses",
        # GoBD Rz. 79 (Zahlungsart). '' = unknown, for rows recorded before this migration.
        # Stays changeable: not part of the invoices_immutable trigger.
        """
        ALTER TABLE invoices ADD COLUMN payment_method TEXT NOT NULL DEFAULT ''
            CHECK (payment_method IN ('', 'bank', 'cash', 'private'));
        ALTER TABLE expenses ADD COLUMN payment_method TEXT NOT NULL DEFAULT ''
            CHECK (payment_method IN ('', 'bank', 'cash', 'private'));
        """,
    ),
    (
        "reverse_charge on expenses",
        # § 13b UStG: the recipient owes the VAT, also as Kleinunternehmer (§ 13b Abs. 5 UStG).
        # '' = not marked. Empty default keeps existing record hashes valid.
        """
        ALTER TABLE expenses ADD COLUMN reverse_charge TEXT NOT NULL DEFAULT ''
            CHECK (reverse_charge IN ('', '13b'));
        """,
    ),
    (
        "treatment on expenses",
        # Assets above the GWG limit are depreciated, not deducted at once (§ 4 Abs. 3 Satz 3 and 5,
        # § 6 Abs. 2 EStG). '' = ordinary expense. Empty default keeps record hashes valid.
        """
        ALTER TABLE expenses ADD COLUMN treatment TEXT NOT NULL DEFAULT ''
            CHECK (treatment IN ('', 'asset'));
        """,
    ),
    (
        "cancellation documents on invoices",
        # docs/CANCELLATION.md. kind '' = invoice, 'cancellation' = Stornorechnung referring to its
        # original. Defaults '' / NULL keep record hashes valid. Both columns are identity fields, so
        # the immutability trigger is recreated with them; it keeps its name for the trigger check.
        """
        ALTER TABLE invoices ADD COLUMN kind TEXT NOT NULL DEFAULT ''
            CHECK (kind IN ('', 'cancellation'));
        ALTER TABLE invoices ADD COLUMN cancels_invoice_id INTEGER REFERENCES invoices(id);
        CREATE UNIQUE INDEX idx_invoices_cancels ON invoices(cancels_invoice_id)
            WHERE cancels_invoice_id IS NOT NULL;
        DROP TRIGGER invoices_immutable;
        CREATE TRIGGER invoices_immutable
        BEFORE UPDATE OF number, issue_date, service_date, due_date, customer_name,
            customer_street, customer_city, title, description, amount_cents, source,
            pdf_path, pdf_sha256, pdf_size, payload_json, retain_until, created_at,
            kind, cancels_invoice_id
        ON invoices
        BEGIN
            SELECT RAISE(ABORT, 'archived invoice fields are immutable');
        END;
        CREATE TRIGGER invoices_cancellation_reference
        BEFORE INSERT ON invoices
        WHEN (NEW.kind = 'cancellation') != (NEW.cancels_invoice_id IS NOT NULL)
            OR (NEW.cancels_invoice_id IS NOT NULL AND NOT EXISTS (
                SELECT 1 FROM invoices WHERE id = NEW.cancels_invoice_id AND kind = ''))
        BEGIN
            SELECT RAISE(ABORT, 'a cancellation must refer to exactly one invoice');
        END;
        """,
    ),
    (
        "external receipts for the § 19 turnover limits",
        # Receipts of the same Unternehmer that are not invoiced here (§ 2 Abs. 1 Satz 2 UStG: one
        # Unternehmen). Only for the limit monitor; the records of those activities live elsewhere.
        # Append-only and part of the hash chain; corrections are counter-entries with a note.
        """
        CREATE TABLE external_receipts (
            id          INTEGER PRIMARY KEY,
            received_on TEXT NOT NULL,              -- ISO date the money was received
            amount_cents INTEGER NOT NULL CHECK (amount_cents != 0),
            source      TEXT NOT NULL,              -- where it came from, e.g. "PV-Einspeisung"
            note        TEXT NOT NULL DEFAULT '',
            created_at  TEXT NOT NULL,
            hash        TEXT NOT NULL DEFAULT ''
        );
        CREATE INDEX idx_external_receipts_date ON external_receipts(received_on);
        CREATE TRIGGER external_receipts_append_only_update BEFORE UPDATE ON external_receipts
        BEGIN SELECT RAISE(ABORT, 'external receipts are append-only'); END;
        CREATE TRIGGER external_receipts_append_only_delete BEFORE DELETE ON external_receipts
        BEGIN SELECT RAISE(ABORT, 'external receipts are append-only'); END;
        """,
    ),
    (
        "business share on expenses",
        # § 4 Abs. 4 EStG: only the business share of a mixed expense is deductible. NULL means
        # fully business, which is the case for every row recorded before this migration and the
        # normal case afterwards; a NULL default also keeps existing record hashes valid (see the
        # canonical form above). Booking data, so it stays changeable and every change is logged.
        """
        ALTER TABLE expenses ADD COLUMN business_percent INTEGER
            CHECK (business_percent IS NULL OR business_percent BETWEEN 0 AND 99);
        """,
    ),
    (
        "quotes (Angebote) and their history",
        # A quote is not a Buchungsbeleg: nothing is owed or received. Its own table keeps every sum,
        # number range and check over `invoices` untouched by construction (quotes.py). New tables
        # only: no existing row, hash or trigger changes. The history is a hash chain created with
        # its hash columns, like external_receipts. Positions live in payload_json, as on invoices.
        """
        CREATE TABLE quotes (
            id              INTEGER PRIMARY KEY,
            number          TEXT NOT NULL UNIQUE,      -- A-YYYY-NNN, own range
            issue_date      TEXT NOT NULL,             -- ISO, Angebotsdatum
            service_date    TEXT NOT NULL,             -- as printed
            valid_until     TEXT NOT NULL,             -- ISO, "Angebot gültig bis"
            customer_name   TEXT NOT NULL,
            customer_street TEXT NOT NULL DEFAULT '',
            customer_city   TEXT NOT NULL DEFAULT '',
            title           TEXT NOT NULL,
            description     TEXT NOT NULL DEFAULT '',
            amount_cents    INTEGER NOT NULL CHECK (amount_cents > 0),
            status          TEXT NOT NULL DEFAULT 'open'
                            CHECK (status IN ('open', 'accepted', 'rejected', 'expired')),
            notes           TEXT NOT NULL DEFAULT '',
            pdf_path        TEXT NOT NULL UNIQUE,      -- relative to the archive dir
            pdf_sha256      TEXT NOT NULL,
            pdf_size        INTEGER NOT NULL,
            payload_json    TEXT NOT NULL,             -- full input incl. sender snapshot
            retain_until    TEXT NOT NULL,             -- ISO date
            created_at      TEXT NOT NULL,
            updated_at      TEXT NOT NULL
        );
        CREATE INDEX idx_quotes_issue_date ON quotes(issue_date);
        CREATE TRIGGER quotes_no_delete
        BEFORE DELETE ON quotes
        BEGIN
            SELECT RAISE(ABORT, 'archived quotes cannot be deleted');
        END;
        CREATE TRIGGER quotes_immutable
        BEFORE UPDATE OF id, number, issue_date, service_date, valid_until, customer_name,
            customer_street, customer_city, title, description, amount_cents, pdf_path,
            pdf_sha256, pdf_size, payload_json, retain_until, created_at
        ON quotes
        BEGIN
            SELECT RAISE(ABORT, 'archived quote fields are immutable');
        END;

        CREATE TABLE quote_events (
            id          INTEGER PRIMARY KEY,
            quote_id    INTEGER NOT NULL REFERENCES quotes(id),
            at          TEXT NOT NULL,
            action      TEXT NOT NULL,
            detail      TEXT NOT NULL DEFAULT '',
            hash        TEXT NOT NULL DEFAULT '',
            state_hash  TEXT NOT NULL DEFAULT ''
        );
        CREATE INDEX idx_quote_events_quote ON quote_events(quote_id);
        CREATE TRIGGER quote_events_append_only_update BEFORE UPDATE ON quote_events
        BEGIN SELECT RAISE(ABORT, 'events are append-only'); END;
        CREATE TRIGGER quote_events_append_only_delete BEFORE DELETE ON quote_events
        BEGIN SELECT RAISE(ABORT, 'events are append-only'); END;
        """,
    ),
    (
        "invoices: link to the quote they were created from",
        # Issue #24 part B. NULL for every existing row and for invoices not created from a quote;
        # the canonical form omits NULL, so existing record hashes and state_hash stay valid. Set
        # once on insert: an identity field, so the immutability trigger is recreated with it (it
        # keeps its name for the trigger check). Only an ordinary invoice may carry it, and only for
        # an accepted quote. One counting invoice per quote: a new or reopened one only while every
        # other invoice from the quote is cancelled, and the quote stays accepted meanwhile. The
        # same rules are checked in quotes.py / archive.py with readable messages first.
        """
        ALTER TABLE invoices ADD COLUMN from_quote_id INTEGER REFERENCES quotes(id);
        CREATE INDEX idx_invoices_from_quote ON invoices(from_quote_id) WHERE from_quote_id IS NOT NULL;
        DROP TRIGGER invoices_immutable;
        CREATE TRIGGER invoices_immutable
        BEFORE UPDATE OF number, issue_date, service_date, due_date, customer_name,
            customer_street, customer_city, title, description, amount_cents, source,
            pdf_path, pdf_sha256, pdf_size, payload_json, retain_until, created_at,
            kind, cancels_invoice_id, from_quote_id
        ON invoices
        BEGIN
            SELECT RAISE(ABORT, 'archived invoice fields are immutable');
        END;
        CREATE TRIGGER invoices_quote_reference
        BEFORE INSERT ON invoices
        WHEN NEW.from_quote_id IS NOT NULL AND (NEW.kind != '' OR NOT EXISTS (
            SELECT 1 FROM quotes WHERE id = NEW.from_quote_id AND status = 'accepted'))
        BEGIN
            SELECT RAISE(ABORT, 'only an invoice may refer to a quote, and only to an accepted one');
        END;
        CREATE TRIGGER invoices_quote_single
        BEFORE INSERT ON invoices
        WHEN NEW.from_quote_id IS NOT NULL AND EXISTS (
            SELECT 1 FROM invoices WHERE from_quote_id = NEW.from_quote_id AND status != 'cancelled')
        BEGIN
            SELECT RAISE(ABORT, 'a quote already has an invoice that is not cancelled');
        END;
        CREATE TRIGGER invoices_quote_single_reopen
        BEFORE UPDATE OF status ON invoices
        WHEN NEW.from_quote_id IS NOT NULL AND OLD.status = 'cancelled' AND NEW.status != 'cancelled'
            AND EXISTS (SELECT 1 FROM invoices WHERE from_quote_id = NEW.from_quote_id AND id != NEW.id
                        AND status != 'cancelled')
        BEGIN
            SELECT RAISE(ABORT, 'a quote already has an invoice that is not cancelled');
        END;
        CREATE TRIGGER quotes_invoiced_stay_accepted
        BEFORE UPDATE OF status ON quotes
        WHEN OLD.status = 'accepted' AND NEW.status != 'accepted' AND EXISTS (
            SELECT 1 FROM invoices WHERE from_quote_id = OLD.id AND status != 'cancelled')
        BEGIN
            SELECT RAISE(ABORT, 'an invoiced quote stays accepted while its invoice is not cancelled');
        END;
        """,
    ),
    (
        "locked years: an EÜR once filed is not changed by accident",
        # GOBD.md item 12. A new append-only, hash-chained table: no existing row, hash or trigger
        # changes. A year is locked while its newest row says 'lock'; unlocking and locking again
        # are further rows, each with a reason. The triggers refuse what yearlock.py refuses first
        # with a readable message: a change of the figures of a locked year (receipts and refunds by
        # payment date, expenses by booking date, § 13b purchases by the quarter of their date) and new documents
        # dated into it. Written out literally, so that this applied entry never changes.
        """
        CREATE TABLE locked_years (
            id          INTEGER PRIMARY KEY,
            year        TEXT NOT NULL CHECK (length(year) = 4 AND year GLOB '[0-9][0-9][0-9][0-9]'),
            action      TEXT NOT NULL CHECK (action IN ('lock', 'unlock')),
            reason      TEXT NOT NULL CHECK (trim(reason) != ''),
            filed_on    TEXT,                       -- ISO date the EÜR was filed, optional
            at          TEXT NOT NULL,
            hash        TEXT NOT NULL DEFAULT ''
        );
        CREATE INDEX idx_locked_years_year ON locked_years(year);
        CREATE TRIGGER locked_years_append_only_update BEFORE UPDATE ON locked_years
        BEGIN SELECT RAISE(ABORT, 'year locks are append-only'); END;
        CREATE TRIGGER locked_years_append_only_delete BEFORE DELETE ON locked_years
        BEGIN SELECT RAISE(ABORT, 'year locks are append-only'); END;
        CREATE TRIGGER locked_years_alternate
        BEFORE INSERT ON locked_years
        WHEN NEW.action = COALESCE(
            (SELECT action FROM locked_years WHERE year = NEW.year ORDER BY id DESC LIMIT 1), 'unlock')
        BEGIN
            SELECT RAISE(ABORT, 'a year is locked and unlocked in turn');
        END;

        CREATE TRIGGER invoices_locked_year_insert
        BEFORE INSERT ON invoices
        WHEN (SELECT action FROM locked_years WHERE year = substr(NEW.issue_date, 1, 4) ORDER BY id DESC LIMIT 1) = 'lock'
            OR (NEW.paid_date IS NOT NULL AND (SELECT action FROM locked_years WHERE year = substr(NEW.paid_date, 1, 4) ORDER BY id DESC LIMIT 1) = 'lock')
        BEGIN
            SELECT RAISE(ABORT, 'the year is locked');
        END;
        CREATE TRIGGER invoices_locked_year_update
        BEFORE UPDATE OF status, paid_date, payment_method ON invoices
        WHEN (OLD.paid_date IS NOT NEW.paid_date OR OLD.payment_method IS NOT NEW.payment_method
            OR (OLD.paid_date IS NOT NULL AND ((OLD.kind = '' AND OLD.status IN ('paid', 'cancelled'))
                OR (OLD.kind = 'cancellation' AND OLD.status = 'paid')))
               IS NOT (NEW.paid_date IS NOT NULL AND ((NEW.kind = '' AND NEW.status IN ('paid', 'cancelled'))
                OR (NEW.kind = 'cancellation' AND NEW.status = 'paid'))))
            AND ((OLD.paid_date IS NOT NULL AND (SELECT action FROM locked_years WHERE year = substr(OLD.paid_date, 1, 4) ORDER BY id DESC LIMIT 1) = 'lock')
              OR (NEW.paid_date IS NOT NULL AND (SELECT action FROM locked_years WHERE year = substr(NEW.paid_date, 1, 4) ORDER BY id DESC LIMIT 1) = 'lock'))
        BEGIN
            SELECT RAISE(ABORT, 'the year is locked');
        END;

        CREATE TRIGGER expenses_locked_year_insert
        BEFORE INSERT ON expenses
        WHEN (NEW.status = 'paid' AND (SELECT action FROM locked_years WHERE year = substr(COALESCE(NEW.paid_date, NEW.expense_date, substr(NEW.created_at, 1, 10)), 1, 4) ORDER BY id DESC LIMIT 1) = 'lock')
            OR (NEW.reverse_charge = '13b' AND NEW.status != 'void' AND (SELECT action FROM locked_years WHERE year = substr(COALESCE(NEW.expense_date, NEW.paid_date, substr(NEW.created_at, 1, 10)), 1, 4) ORDER BY id DESC LIMIT 1) = 'lock')
        BEGIN
            SELECT RAISE(ABORT, 'the year is locked');
        END;
        CREATE TRIGGER expenses_locked_year_booking
        BEFORE UPDATE OF vendor, invoice_number, expense_date, amount_cents, category, status, paid_date, payment_method, reverse_charge, treatment, business_percent ON expenses
        WHEN (OLD.vendor IS NOT NEW.vendor
            OR OLD.invoice_number IS NOT NEW.invoice_number
            OR OLD.expense_date IS NOT NEW.expense_date
            OR OLD.amount_cents IS NOT NEW.amount_cents
            OR OLD.category IS NOT NEW.category
            OR OLD.status IS NOT NEW.status
            OR OLD.paid_date IS NOT NEW.paid_date
            OR OLD.payment_method IS NOT NEW.payment_method
            OR OLD.reverse_charge IS NOT NEW.reverse_charge
            OR OLD.treatment IS NOT NEW.treatment
            OR OLD.business_percent IS NOT NEW.business_percent)
            AND ((OLD.status = 'paid' AND (SELECT action FROM locked_years WHERE year = substr(COALESCE(OLD.paid_date, OLD.expense_date, substr(OLD.created_at, 1, 10)), 1, 4) ORDER BY id DESC LIMIT 1) = 'lock')
              OR (NEW.status = 'paid' AND (SELECT action FROM locked_years WHERE year = substr(COALESCE(NEW.paid_date, NEW.expense_date, substr(NEW.created_at, 1, 10)), 1, 4) ORDER BY id DESC LIMIT 1) = 'lock'))
        BEGIN
            SELECT RAISE(ABORT, 'the year is locked');
        END;
        CREATE TRIGGER expenses_locked_year_reverse_charge
        BEFORE UPDATE OF expense_date, paid_date, amount_cents, status, reverse_charge ON expenses
        WHEN ((OLD.reverse_charge = '13b' AND OLD.status != 'void')
                IS NOT (NEW.reverse_charge = '13b' AND NEW.status != 'void')
              OR (substr(COALESCE(OLD.expense_date, OLD.paid_date, substr(OLD.created_at, 1, 10)), 1, 4) || '-Q' || ((CAST(substr(COALESCE(OLD.expense_date, OLD.paid_date, substr(OLD.created_at, 1, 10)), 6, 2) AS INTEGER) + 2) / 3))
                 IS NOT (substr(COALESCE(NEW.expense_date, NEW.paid_date, substr(NEW.created_at, 1, 10)), 1, 4) || '-Q' || ((CAST(substr(COALESCE(NEW.expense_date, NEW.paid_date, substr(NEW.created_at, 1, 10)), 6, 2) AS INTEGER) + 2) / 3))
              OR OLD.amount_cents IS NOT NEW.amount_cents)
            AND ((OLD.reverse_charge = '13b' AND OLD.status != 'void' AND (SELECT action FROM locked_years WHERE year = substr(COALESCE(OLD.expense_date, OLD.paid_date, substr(OLD.created_at, 1, 10)), 1, 4) ORDER BY id DESC LIMIT 1) = 'lock')
              OR (NEW.reverse_charge = '13b' AND NEW.status != 'void' AND (SELECT action FROM locked_years WHERE year = substr(COALESCE(NEW.expense_date, NEW.paid_date, substr(NEW.created_at, 1, 10)), 1, 4) ORDER BY id DESC LIMIT 1) = 'lock'))
        BEGIN
            SELECT RAISE(ABORT, 'the year is locked');
        END;

        CREATE TRIGGER external_receipts_locked_year
        BEFORE INSERT ON external_receipts
        WHEN (SELECT action FROM locked_years WHERE year = substr(NEW.received_on, 1, 4) ORDER BY id DESC LIMIT 1) = 'lock'
        BEGIN
            SELECT RAISE(ABORT, 'the year is locked');
        END;
        """,
    ),
    (
        "login log: authentication events",
        # GOBD.md item 14. A new append-only, hash-chained table: no existing row, hash or trigger
        # changes. One row per login, logout or rejected session; repeated failures are collapsed
        # into one row with a count (loginlog.py). The IP is stored shortened (IPv4 /24, IPv6 /48),
        # never a password. `event` has no CHECK so later events (auditor login, Z1) need no rebuild;
        # loginlog.py only writes known ones.
        """
        CREATE TABLE login_events (
            id          INTEGER PRIMARY KEY,
            at          TEXT NOT NULL,              -- UTC, the latest attempt the row stands for
            first_at    TEXT,                       -- UTC, the first one when count > 1
            event       TEXT NOT NULL,
            account     TEXT NOT NULL DEFAULT '',   -- a known account name only, never free input
            role        TEXT NOT NULL DEFAULT '',   -- owner; later auditor
            ip          TEXT NOT NULL DEFAULT '',   -- shortened network, e.g. 192.0.2.0/24
            user_agent  TEXT NOT NULL DEFAULT '',   -- truncated
            count       INTEGER NOT NULL DEFAULT 1 CHECK (count >= 1),
            detail      TEXT NOT NULL DEFAULT '',
            hash        TEXT NOT NULL DEFAULT ''
        );
        CREATE INDEX idx_login_events_at ON login_events(at);
        CREATE TRIGGER login_events_append_only_update BEFORE UPDATE ON login_events
        BEGIN SELECT RAISE(ABORT, 'the login log is append-only'); END;
        CREATE TRIGGER login_events_append_only_delete BEFORE DELETE ON login_events
        BEGIN SELECT RAISE(ABORT, 'the login log is append-only'); END;
        """,
    ),
    (
        "auditor accounts: read-only access for an Außenprüfung (Z1)",
        # GOBD.md item 11. Two new tables: no existing row, hash or trigger changes. An account row
        # is written once and never changed (username, password hash, last valid day, audited
        # years); its state comes from its events: created, then at most one of revoked or expired.
        # auditor_events is append-only and hash-chained, and every event seals the account row with
        # state_hash like the other record histories, so a silent change of the expiry date, the
        # years or the hash breaks verification.
        """
        CREATE TABLE auditor_accounts (
            id            INTEGER PRIMARY KEY,
            username      TEXT NOT NULL UNIQUE CHECK (username GLOB '[a-z0-9]*' AND length(username) BETWEEN 3 AND 32),
            password_hash TEXT NOT NULL CHECK (password_hash != ''),
            valid_until   TEXT NOT NULL,              -- ISO date, the last day the account is valid
            years         TEXT NOT NULL DEFAULT '',   -- audited years, comma-separated; '' = all
            created_at    TEXT NOT NULL
        );
        CREATE TRIGGER auditor_accounts_no_update BEFORE UPDATE ON auditor_accounts
        BEGIN SELECT RAISE(ABORT, 'auditor accounts are never changed'); END;
        CREATE TRIGGER auditor_accounts_no_delete BEFORE DELETE ON auditor_accounts
        BEGIN SELECT RAISE(ABORT, 'auditor accounts are never deleted'); END;
        CREATE TABLE auditor_events (
            id          INTEGER PRIMARY KEY,
            account_id  INTEGER NOT NULL REFERENCES auditor_accounts(id),
            at          TEXT NOT NULL,
            action      TEXT NOT NULL CHECK (action IN ('created', 'revoked', 'expired')),
            detail      TEXT NOT NULL DEFAULT '',
            hash        TEXT NOT NULL DEFAULT '',
            state_hash  TEXT NOT NULL DEFAULT ''
        );
        CREATE INDEX idx_auditor_events_account ON auditor_events(account_id);
        CREATE TRIGGER auditor_events_append_only_update BEFORE UPDATE ON auditor_events
        BEGIN SELECT RAISE(ABORT, 'auditor events are append-only'); END;
        CREATE TRIGGER auditor_events_append_only_delete BEFORE DELETE ON auditor_events
        BEGIN SELECT RAISE(ABORT, 'auditor events are append-only'); END;
        CREATE TRIGGER auditor_events_final
        BEFORE INSERT ON auditor_events
        WHEN EXISTS (SELECT 1 FROM auditor_events WHERE account_id = NEW.account_id AND action IN ('revoked', 'expired'))
            OR (NEW.action = 'created') = EXISTS (SELECT 1 FROM auditor_events WHERE account_id = NEW.account_id)
        BEGIN
            SELECT RAISE(ABORT, 'an auditor account is created once and ends once');
        END;
        """,
    ),
    (
        "invoices: mark e-invoices",
        # docs/EINVOICE-ISSUE.md. Which documents carry an e-invoice XML and of which profile: ''
        # for none (every existing row), 'en16931' for ZUGFeRD / Factur-X, 'xrechnung'. The canonical
        # form omits '', so existing record hashes and state_hash stay valid. Set once on insert,
        # together with the e-invoice data in payload_json: an identity field, so the immutability
        # trigger is recreated with it (it keeps its name for the trigger check).
        """
        ALTER TABLE invoices ADD COLUMN einvoice TEXT NOT NULL DEFAULT ''
            CHECK (einvoice IN ('', 'en16931', 'xrechnung'));
        DROP TRIGGER invoices_immutable;
        CREATE TRIGGER invoices_immutable
        BEFORE UPDATE OF number, issue_date, service_date, due_date, customer_name,
            customer_street, customer_city, title, description, amount_cents, source,
            pdf_path, pdf_sha256, pdf_size, payload_json, retain_until, created_at,
            kind, cancels_invoice_id, from_quote_id, einvoice
        ON invoices
        BEGIN
            SELECT RAISE(ABORT, 'archived invoice fields are immutable');
        END;
        """,
    ),
    (
        "invoices: archived e-invoice XML",
        # docs/EINVOICE-ISSUE.md, build step 2. An e-invoice archives its XML as its own file next
        # to the hybrid PDF, write-once with SHA-256 like the PDF: for the buyer the XML is the
        # invoice. NULL for every other invoice, so the canonical form (which omits NULL) and with
        # it every existing record hash stays valid. The CHECK ties the XML to the `einvoice`
        # column: no e-invoice without its XML, no XML on another invoice; SQLite tests it against
        # the existing rows, none of which is an e-invoice. Identity fields, so the immutability
        # trigger is recreated with them.
        """
        ALTER TABLE invoices ADD COLUMN xml_path TEXT
            CHECK ((xml_path IS NULL) = (einvoice = ''));
        ALTER TABLE invoices ADD COLUMN xml_sha256 TEXT
            CHECK ((xml_sha256 IS NULL) = (xml_path IS NULL));
        ALTER TABLE invoices ADD COLUMN xml_size INTEGER
            CHECK ((xml_size IS NULL) = (xml_path IS NULL));
        CREATE UNIQUE INDEX idx_invoices_xml_path ON invoices(xml_path);
        DROP TRIGGER invoices_immutable;
        CREATE TRIGGER invoices_immutable
        BEFORE UPDATE OF number, issue_date, service_date, due_date, customer_name,
            customer_street, customer_city, title, description, amount_cents, source,
            pdf_path, pdf_sha256, pdf_size, payload_json, retain_until, created_at,
            kind, cancels_invoice_id, from_quote_id, einvoice, xml_path, xml_sha256, xml_size
        ON invoices
        BEGIN
            SELECT RAISE(ABORT, 'archived invoice fields are immutable');
        END;
        """,
    ),
]


def schema_version(conn: sqlite3.Connection) -> int:
    return conn.execute("PRAGMA user_version").fetchone()[0]


def init_db(conn: sqlite3.Connection) -> None:
    existing = conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'invoices'").fetchone()
    missing = missing_triggers(conn) if existing else []
    conn.executescript(SCHEMA)
    conn.commit()
    migrate(conn)
    if missing:
        # Restore every missing trigger in its latest definition (the schema script alone would
        # bring back an outdated invoices_immutable and none from migrations), and keep a permanent
        # trace (GoBD Rz. 108).
        definitions = trigger_definitions(schema_version(conn))
        with conn:
            for name in missing:
                conn.execute(f"DROP TRIGGER IF EXISTS {name}")
                conn.execute(definitions[name])
            add_system_event(conn, "trigger_missing", ", ".join(missing))


def migrate(conn: sqlite3.Connection) -> None:
    for number, (description, sql) in enumerate(MIGRATIONS, start=1):
        # Re-read inside the loop: another process may have migrated concurrently.
        if schema_version(conn) >= number:
            continue
        # Table rebuilds drop a table other tables reference. Foreign keys must be off for that,
        # and the pragma is a no-op inside a transaction, so switch it around the transaction.
        foreign_keys = conn.execute("PRAGMA foreign_keys").fetchone()[0]
        conn.execute("PRAGMA foreign_keys = OFF")
        conn.execute("BEGIN IMMEDIATE")
        try:
            if schema_version(conn) >= number:
                conn.rollback()
                continue
            if callable(sql):
                sql(conn)
            else:
                for statement in _statements(sql):
                    conn.execute(statement)
            broken = conn.execute("PRAGMA foreign_key_check").fetchall()
            if broken:
                raise sqlite3.IntegrityError(f"migration {number} breaks foreign keys: {broken[:3]}")
            conn.execute(f"PRAGMA user_version = {number}")
            add_system_event(conn, "schema_migration", f"{number}: {description}")
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.execute(f"PRAGMA foreign_keys = {int(foreign_keys)}")


def _statements(sql: str) -> list[str]:
    """Split a migration script into statements; trigger bodies contain ';' too."""
    statements, current = [], ""
    for line in sql.splitlines(keepends=True):
        current += line
        if sqlite3.complete_statement(current):
            if current.strip():
                statements.append(current.strip())
            current = ""
    if current.strip():
        raise ValueError(f"incomplete migration statement: {current.strip()[:80]}")
    return statements


# ── Hash chain (GoBD Rz. 110) ──────────────────────────────────────────────
#
# Triggers stop accidental changes, but anyone with the database file can drop them. Every log
# table is therefore a hash chain: each row stores sha256(previous hash + row content). Events on
# invoices, expenses and quotes also store the hash of the record's full state after the change, so a
# silent UPDATE of a record or an edited, inserted or removed log entry breaks verification.
# Removing the newest entries is only detectable against a copy of the chain head, which every
# backup manifest records.
#
# Canonical form: JSON of all columns, sorted, with NULL and '' omitted. New columns that default
# to NULL or '' therefore leave existing hashes valid; other defaults need a re-seal migration.

CHAINED_TABLES = ("events", "expense_events", "system_events", "control_runs", "external_receipts",
                  "quote_events", "locked_years", "login_events", "auditor_events")
RECORD_OF = {"events": ("invoices", "invoice_id"), "expense_events": ("expenses", "expense_id"),
             "quote_events": ("quotes", "quote_id"), "auditor_events": ("auditor_accounts", "account_id")}
UNHASHED_RECORD_COLUMNS = ("updated_at",)


def canonical(values: dict) -> bytes:
    kept = {k: v for k, v in values.items() if v is not None and v != ""}
    return json.dumps(kept, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()


def chain_hash(prev_hash: str, row: dict) -> str:
    content = {k: v for k, v in row.items() if k != "hash"}
    return hashlib.sha256(prev_hash.encode() + canonical(content)).hexdigest()


def record_state_hash(conn: sqlite3.Connection, table: str, record_id: int) -> str:
    row = conn.execute(f"SELECT * FROM {table} WHERE id = ?", (record_id,)).fetchone()
    if row is None:
        return ""
    state = {k: row[k] for k in row.keys() if k not in UNHASHED_RECORD_COLUMNS}
    return hashlib.sha256(canonical(state)).hexdigest()


def _columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}


def _append(conn: sqlite3.Connection, table: str, values: dict) -> None:
    """Insert a log row, chained to the previous one when the table has a hash column."""
    if not conn.in_transaction:
        # Take the write lock before reading the chain head, so two processes cannot both
        # append to the same head.
        conn.execute("BEGIN IMMEDIATE")
    columns = _columns(conn, table)
    if "hash" in columns:
        if table in RECORD_OF:
            record_table, ref = RECORD_OF[table]
            values["state_hash"] = record_state_hash(conn, record_table, values[ref])
        head = conn.execute(f"SELECT id, hash FROM {table} ORDER BY id DESC LIMIT 1").fetchone()
        values = {"id": head["id"] + 1 if head else 1, **values}
        values["hash"] = chain_hash(head["hash"] if head else "", values)
    names = ", ".join(values)
    marks = ", ".join("?" for _ in values)
    conn.execute(f"INSERT INTO {table} ({names}) VALUES ({marks})", tuple(values.values()))


def chain_head(conn: sqlite3.Connection, table: str) -> dict:
    head = conn.execute(f"SELECT id, hash FROM {table} ORDER BY id DESC LIMIT 1").fetchone()
    return {"id": head["id"], "hash": head["hash"]} if head else {"id": 0, "hash": ""}


# The chained tables as of this migration; later ones (external_receipts) are created with their
# hash column, so this list must stay as it was.
CHAINED_AT_MIGRATION_2 = ("events", "expense_events", "system_events", "control_runs")


def _introduce_hash_chain(conn: sqlite3.Connection) -> None:
    for table in CHAINED_AT_MIGRATION_2:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN hash TEXT NOT NULL DEFAULT ''")
        if table in RECORD_OF:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN state_hash TEXT NOT NULL DEFAULT ''")
    # Existing entries get their hashes once. Their content is not changed; the append-only
    # triggers are lifted for this and restored within the same transaction.
    triggers = {
        name: sql for name, sql in conn.execute(
            "SELECT name, sql FROM sqlite_master WHERE type = 'trigger' AND name IN (?, ?, ?, ?)",
            ("events_append_only_update", "expense_events_append_only_update",
             "system_events_append_only_update", "control_runs_append_only_update"))
    }
    for name in triggers:
        conn.execute(f"DROP TRIGGER {name}")
    for table in CHAINED_AT_MIGRATION_2:
        prev = ""
        for row in conn.execute(f"SELECT * FROM {table} ORDER BY id").fetchall():
            values = dict(zip(row.keys(), row)) if isinstance(row, sqlite3.Row) else dict(row)
            prev = chain_hash(prev, values)
            conn.execute(f"UPDATE {table} SET hash = ? WHERE id = ?", (prev, values["id"]))
    for sql in triggers.values():
        conn.execute(sql)
    # Seal the current state of every record, so later silent changes are detectable.
    for (invoice_id,) in conn.execute("SELECT id FROM invoices ORDER BY id").fetchall():
        add_event(conn, invoice_id, "sealed", "Hash-Kette eingeführt")
    for (expense_id,) in conn.execute("SELECT id FROM expenses ORDER BY id").fetchall():
        add_expense_event(conn, expense_id, "sealed", "Hash-Kette eingeführt")


def expected_triggers(version: int) -> set[str]:
    """Names of all protective triggers the schema defines up to a migration version."""
    scripts = [SCHEMA] + [sql for _desc, sql in MIGRATIONS[:version] if isinstance(sql, str)]
    pattern = re.compile(r"CREATE TRIGGER (?:IF NOT EXISTS )?(\w+)", re.IGNORECASE)
    return {name for script in scripts for name in pattern.findall(script)}


def trigger_definitions(version: int) -> dict[str, str]:
    """Latest CREATE TRIGGER statement per name, up to a migration version."""
    scripts = [SCHEMA] + [sql for _desc, sql in MIGRATIONS[:version] if isinstance(sql, str)]
    pattern = re.compile(r"^\s*CREATE TRIGGER (?:IF NOT EXISTS )?(\w+)", re.IGNORECASE)
    definitions = {}
    for script in scripts:
        for statement in _statements(script):
            match = pattern.match(statement)
            if match:
                definitions[match.group(1)] = statement
    return definitions


def missing_triggers(conn: sqlite3.Connection) -> list[str]:
    present = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'trigger'")}
    return sorted(expected_triggers(schema_version(conn)) - present)


def add_event(conn: sqlite3.Connection, invoice_id: int, action: str, detail: str = "") -> None:
    _append(conn, "events", {"invoice_id": invoice_id, "at": now_iso(), "action": action, "detail": detail})


def add_expense_event(conn: sqlite3.Connection, expense_id: int, action: str, detail: str = "") -> None:
    _append(conn, "expense_events",
            {"expense_id": expense_id, "at": now_iso(), "action": action, "detail": detail})


def add_quote_event(conn: sqlite3.Connection, quote_id: int, action: str, detail: str = "") -> None:
    _append(conn, "quote_events", {"quote_id": quote_id, "at": now_iso(), "action": action, "detail": detail})


def add_system_event(conn: sqlite3.Connection, action: str, detail: str = "") -> None:
    _append(conn, "system_events", {"at": now_iso(), "action": action, "detail": detail})


def last_system_event(conn: sqlite3.Connection, action: str):
    return conn.execute(
        "SELECT * FROM system_events WHERE action = ? ORDER BY id DESC LIMIT 1", (action,)
    ).fetchone()


def add_external_receipt(conn: sqlite3.Connection, received_on: str, amount_cents: int,
                         source: str, note: str = "") -> None:
    """Append a receipt earned outside this tool; corrections are counter-entries."""
    from . import yearlock

    yearlock.check_receipt(conn, datetime.fromisoformat(received_on).date())
    with conn:
        _append(conn, "external_receipts", {"received_on": received_on, "amount_cents": amount_cents,
                                            "source": source, "note": note, "created_at": now_iso()})


def add_control_run(conn: sqlite3.Connection, kind: str, ok: bool, detail: str = "",
                    app_version: str = "") -> None:
    with conn:
        _append(conn, "control_runs", {"at": now_iso(), "kind": kind, "ok": int(ok), "detail": detail,
                                       "app_version": app_version})

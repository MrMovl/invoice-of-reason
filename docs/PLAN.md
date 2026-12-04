# Plan and architecture

## Goals

1. **Create** an invoice from a few fields and get the finished PDF, rendered exactly like the
   first hand-made invoice (`rechnung_branded.py`, pixel-identical output).
2. **Track** every invoice: number, dates, customer, amount, payment status, notes, download.
3. **Archive** invoices for 10 years, tamper-evident, on the home server, with backups that can
   later be copied off-site.
4. **Expenses**: upload received invoices and receipts, get amount/date/vendor suggested from the
   PDF, see income vs. expenses per year.

Reachable at `invoices.example.com` behind a login.

## Stack

| Concern      | Choice                                   | Why |
|--------------|------------------------------------------|-----|
| Language     | Python 3.13                              | The existing renderer is reportlab. |
| PDF          | reportlab canvas, ported 1:1             | Keeps the approved design untouched. |
| Web          | Flask + Jinja templates, a few lines of JS | Tiny, server-rendered, no build step. |
| App server   | gunicorn, 1 worker, 4 threads            | Fits the Pi's 1 GB RAM. |
| Storage      | SQLite (WAL) + PDF files on disk         | One user, zero ops, trivially backed up. |
| Runtime      | Docker on `debian:trixie-slim` with Debian's python3-reportlab/flask/gunicorn | PyPI has no armv7 wheels for Pillow; Debian packages are prebuilt for armhf. |
| Deploy       | Cross-build locally, `docker save` over SSH | Same pattern as the other Pi apps; the Pi never builds. |
| Ingress      | Caddy on the host -> `127.0.0.1:8082`     | TLS by Let's Encrypt, app never exposed directly. Replaced the Cloudflare Tunnel on the move from the Pi to a Hetzner server (2026-11). |

## Data model

- `invoices`: one row per invoice. Identity fields (number, dates, customer, amount, PDF path and
  SHA-256, input snapshot incl. sender data) are protected by SQLite triggers: no UPDATE, no DELETE.
  Only `status`, `paid_date`, `payment_method`, `notes` can change.
- `events`: append-only audit log (created, imported, status changes, notes).
- `expenses`: one row per uploaded document (received invoice, receipt). The document itself
  (path, SHA-256, size, type, original filename, extracted text, original suggestion) is immutable
  and the row cannot be deleted. Booking data (vendor, number, date, amount, category, status
  paid/open/void, paid date, notes) stays correctable; `reviewed` flips to 1 on the first save.
  Wrong uploads are set to "Verworfen" (void) instead of deleted.
- `expense_events`: append-only log of uploads and every change with old -> new values.
- `system_events`: append-only log of schema migrations, deployed versions and configuration changes
  (sender data, retention). `PRAGMA user_version` counts applied migrations (`db.MIGRATIONS`).
- `control_runs`: append-only log of verify, backup and restore-test runs with result and version.
- `quotes`, `quote_events`: Angebote and their history, see "Quotes" below.
- Hash chain: every row of the log tables stores `hash` = sha256(previous hash + row content).
  Invoice, expense and quote events also store `state_hash`, the hash of the record after the change.
  `verify` recomputes the chains, compares every record with its latest `state_hash` and checks
  that all protective triggers exist, so dropping a trigger and editing the file is detected.
  New columns must default to NULL or '' (omitted from hashes) or come with a re-seal migration.

## Quotes (Angebote)

Issue #24. A quote is not a Buchungsbeleg, but a sent one is an abgesandter Handels- oder
Geschäftsbrief (§ 147 Abs. 1 Nr. 3 AO), so it is archived like an invoice.

- **Storage:** own tables `quotes` and `quote_events` (migration 10), not `invoices` with another
  `kind`. Different number range, retention reasoning and meaning; above all, every existing sum and
  check over `invoices` (`cash_summary`, `turnover`, `number_gaps`, the list totals) stays free of
  quotes by construction instead of by a filter each query must remember. Positions live in
  `payload_json` exactly as on invoices, so there is no positions table.
- **Numbering:** `A-YYYY-NNN`, checked by `quotes.number_problem` and listed by
  `quotes.number_gaps` / `number_findings` on the quotes page. A parallel implementation, not a
  generalised `archive.number_problem`: the invoice functions stay byte for byte as they were. A
  deviating number needs a logged reason, as for invoices; a quote can never take an invoice number.
- **Form:** like the invoice form (customer autofill from invoices and quotes, several positions,
  service period, "Angebot gültig bis", default 30 days, at most 365). No payment terms, no due
  date, no bank data, no turnover check.
- **PDF:** the invoice layout with `pdf.Quote`: title "Angebot", "Angebotsnummer", "Angebot gültig
  bis" instead of the Zahlungsziel, and a one-line "Hinweis" ("Dieses Angebot gilt bis zum …")
  instead of the bank block. The § 19 note is printed in the current wording (open question for the
  Steuerberater). Invoice and cancellation PDFs render byte-identical to before.
- **Archive:** `data/archive/angebote/<year>/Angebot_<number>_<customer>.pdf`, written once,
  read-only, SHA-256 in the row, row and file committed together. Below `archive/`, so backups,
  restores and their read-only rule cover quotes unchanged. `verify`, backups, the restore test and
  the backups page check quote PDFs too.
- **Status:** `open`, `accepted`, `rejected`, `expired`; each change is a `status:<new>` event
  "Status: alt → neu", with an optional reason, and a required one when a decided quote is changed
  again. An open quote past `valid_until` is only displayed as expired; nothing changes a status by
  itself.
- **Retention:** the uniform `INVOICES_RETENTION_YEARS` (10), which covers the six years of
  § 147 Abs. 3 AO for Handelsbriefe; one rule for every record.
- **Export:** `quotes.csv` and `quote_events.csv` with their own column descriptions
  (`export.TABLE_DESCRIPTIONS`), `valid_until` as a date, the foreign key
  `quote_events.quote_id -> quotes`, the quote PDFs under `archive/angebote/`, filtered by quote
  date in a year export.

Part B, turning an accepted quote into an invoice:

- **Flow:** "In Rechnung übernehmen" on an accepted quote opens `/invoices/new?quote=<id>`, the
  normal invoice form prefilled with customer, service period (parsed back from the printed
  `service_date`) and positions with their amounts. A hidden `from_quote` field carries the link.
  Nothing is stored until the form is submitted; `archive.issue_invoice` runs every invoice check
  (own number from the invoice range, sequence, § 19 turnover limit) as for any invoice.
- **Link:** `invoices.from_quote_id` (migration 11), NULL for every other invoice. The canonical
  hash form omits NULL, so existing record hashes and `state_hash` stay valid without a re-seal.
  Identity field: part of the recreated `invoices_immutable`; trigger `invoices_quote_reference`
  allows it only on an ordinary invoice and only for an accepted quote.
- **Histories:** the invoice's `created` event starts with "Aus Angebot <number>" (and both totals
  when they differ); the quote gets an `invoiced` event "Rechnung <number>", written in the same
  transaction as the invoice.
- **More than one invoice per quote:** allowed only when every earlier invoice from it is
  cancelled (with or without a Stornorechnung), checked by `quotes.invoice_problem`. A cancelled
  one cannot be reopened while a later invoice from the same quote is not cancelled, and the quote
  cannot leave `accepted` while an invoice from it counts. So an accepted quote never has two
  invoices that both count. Each rule is checked in Python with a readable message and again by a
  trigger of migration 11 (`invoices_quote_single`, `invoices_quote_single_reopen`,
  `quotes_invoiced_stay_accepted`), like the cancellation rules.
- **Same customer:** the invoice must carry the quote's customer name (compared after trimming);
  a different address is allowed and recorded in the `created` event.
- **Different total:** a non-blocking hint on the form (app.js compares with the quote total) and
  after creation; no required reason (Steuerberater question 13).
- **Export:** `invoices.from_quote_id -> quotes` as a second `ForeignKey` of `invoices`; a year
  export also carries the older quote an exported invoice was created from.

## Receipts outside the tool

`external_receipts` is an append-only table (triggers, hash chain, export) of receipts belonging to
the same Unternehmer but not invoiced here (§ 2 Abs. 1 Satz 2 UStG). Entered by date, amount,
source and note on the "Extern" page; corrections are counter-entries with a mandatory note. They
count in `turnover.status` for the current and previous year and can be the crossing receipt. They
are deliberately **not** part of `cash_summary`: the records of those activities live elsewhere.

## Year lock

GOBD.md item 12. Once the EÜR of a year is filed, the owner locks the year on the "Jahre" page or
with `invoices lock-year`, with a reason and optionally the filing date. `locked_years` is an
append-only, hash-chained table: a year is locked while its newest row is `lock`; unlock and
relock are further rows with a reason, also logged as `year_locked`/`year_unlocked` in
`system_events`. A reopened year is flagged on every page until it is locked again.

The rule is "the figures of a locked year do not change": receipts and refunds count by payment
date, expenses by booking date (`expenses.booking_date_sql`), § 13b purchases by the quarter of their own date.
`yearlock.py` refuses with a German message, triggers from migration 12 refuse the same at the
database level: new invoices or Stornorechnungen dated in the year, payment changes with an old or
new payment date in it, booking-field changes of an expense counting in it (void and unvoid
included), § 13b changes there, new paid expenses and external receipts dated in it. Notes stay
editable. Open items count nowhere, so a late payment in an open year and a Stornorechnung dated
today for an invoice of a locked year go through. Locking is refused while unreviewed uploads
count in the year, since they could not be reviewed afterwards. An upload whose document date falls in a locked
year is archived as `open`. The cases are listed in 2-anwender 2.13.

## Anlage EÜR lines

GOBD.md item 13 (Rz. 97). `euer.py` groups the figures of a year by the lines of the Anlage EÜR,
on the page "Jahre" → "Anlage EÜR" (`/jahre/<year>/euer`) with a drill-down per line
(`/jahre/<year>/euer/<key>`) and in the Z3 export (`euer_zeilen.csv`, `euer_belege.csv`).

- **Data, not code:** `src/invoices/euer_zeilen.toml` holds stable line keys, the line number and
  text per form year (2025 and 2026, checked against the BMF forms, source and URL per year), and
  the expense categories per key (lower case, compared case-insensitively). A `version` string is
  raised with every change; page and export show it. No database table and no migration: the
  mapping is public form data shipped with the program, and the program version in operation is
  already logged in `system_events`, so the mapping that applied at any time follows from git.
- **Same documents and amounts as `cash_summary`:** receipts of invoices to the § 19 line, paid
  Stornorechnungen lower that line (`rules.refunds`), expenses with their business share to the line
  of their category. Unknown categories go to `rules.fallback` (übrige unbeschränkt abziehbare
  Betriebsausgaben) and are marked. Assets, private shares, the § 13b tax base and external
  receipts are notes only. `euer.reconcile` compares the line totals with `cash_summary`; the page
  shows the result; on a difference the export still runs but leaves out the two analysis tables and names the problem in README.txt. A year in which § 19 UStG no longer applies (`turnover.status`: lost) gets no line 12: a blocking error on the page and an empty line plus `note` in the export. Umsatzsteuer payments dated 1 to 10 January get a hint about the 10-day rule (§ 11 Abs. 2 Satz 2 EStG).
- **No fallback to another form year:** a tax year without its form in the TOML shows the sums by
  key without line numbers and a clear message. Adding a year means copying the lines from the
  new BMF form, with the source, and a test.

## Login log

GOBD.md item 14. `loginlog.py` writes authentication events to `login_events` (migration 13,
append-only, hash chain); page "Anmeldeprotokoll" (`/anmeldungen`, linked from Backups).

- **Events:** `login_ok`, `login_failed`, `login_locked` (attempt during the 15-minute lockout,
  password not checked), `logout`, `session_rejected` (cookie with a bad signature),
  `session_expired` (only when a browser still sends an expired cookie; usually it drops it),
  `session_ended` (an auditor session whose account was revoked or has expired).
- **Columns:** UTC time, `account` and `role` from `auth.account_role` (`owner`, or `auditor` for
  the read-only auditor accounts below), IP
  shortened to /24 or /48, user agent cut to 120 characters, `count`, `first_at`, `detail`.
  Never a password; a username only when it is a known account (a mistyped name may be a
  password).
- **Never breaks or stalls a login:** the in-memory lock guards only the buckets and is never held
  during database access; each write opens its own connection with a 2 s busy timeout, only when
  there is a row to write. Errors go to stderr, and the rows are kept (up to 200) and written with
  the next one. The fail2ban line `login failed ip=<ip>` on stdout is unchanged.
- **Flood cap:** per client and noisy event, the first in a 60 s window is written, the rest become
  one summary row with a count, written when the window is over and the next event arrives, on
  login or logout, and when the page is opened. Above 60 noisy rows in the last hour (counted in memory), all clients
  share one bucket per event and hour. Pending counts are lost on restart (journald has them).
- **Hint:** 10 or more failed or refused attempts since the previous successful login show a
  warning after login and on the page.
- **Not in the Z3 export** (`export.NOT_EXPORTED`), but in every backup.

## Auditor login (Z1)

GOBD.md item 11. Read-only access for a Prüfer during an Außenprüfung (GoBD Rz. 165).

- **Accounts:** `auditors.py`, tables `auditor_accounts` (written once, never changed or deleted)
  and `auditor_events` (`created`, then at most one `revoked` or `expired`; append-only, hash chain,
  `state_hash` over the account row), migration 14. The owner creates an account with
  `invoices auditor-create NAME --until YYYY-MM-DD [--years 2024,2025]` or on the page
  "Prüferzugänge" (`/pruefer`, linked from Backups): last valid day required, at most 90 days
  ahead; password generated (`secrets.token_urlsafe(18)`), shown once, stored as a scrypt hash.
  Revoke with `invoices auditor-revoke NAME` or on the page; `invoices auditors` lists them. An
  expiry is written when first noticed (app start, login, request, page, CLI, `verify`). Not in the
  Z3 export. The owner account stays configured in the environment.
- **Role check:** one `before_app_request` (`web.role_check`). Deny by default: an auditor reaches
  only `web.AUDITOR_ENDPOINTS` with GET/HEAD, plus POST on `web.logout`; everything else is 403
  before the view runs. Each request re-checks the account, so a revoked or expired one loses its
  session on the next request (`session_ended`). `tests/test_auditor.py` walks `app.url_map`, and
  checks that nothing in the database or on disk changes.
- **Audited years:** `web._scope(table)` adds one SQL condition to lists and to `_get_invoice`,
  `_get_expense`, `_get_quote` (404 outside). Invoices by issue or payment date, expenses by booking
  or document date, quotes by date or as the quote of an invoice in scope, external receipts by
  date. Lists redirect to one audited year at a time so every sum stays inside; "Jahre" and the
  Anlage EÜR only for those years.
- **Templates:** a banner "Prüferzugang (nur lesen), gültig bis …" on every page, write controls
  hidden, expense fields disabled. The server check is what counts.
- **Z3 for the auditor:** no export creation (writes a file and a control run); download of the
  owner's existing exports on "Kontrollprotokoll" (`/kontrollprotokoll`), for audited years only
  the yearly exports of those years.

## Cancellation documents

- Cancelling an invoice that was never sent (only while unpaid) stays a status change with a reason.
- An invoice the customer received is cancelled with a Stornorechnung: `archive.cancel_invoice`
  writes a row in `invoices` with `kind = 'cancellation'`, `cancels_invoice_id`, the next number of
  the same sequence and a negative amount, renders the PDF through the invoice layout
  (`pdf.Cancellation`) and archives it write-once. Original and document are committed together.
- The original keeps `paid_date` and `payment_method`; its status becomes `cancelled` and can no
  longer change. On the cancellation row the status is the refund: `cancelled` nothing to refund,
  `open` refund due, `paid` refunded (`paid_date` = payout).
- Every sum over `invoices` filters by `kind`: income counts receipts of invoices including later
  cancelled ones, refunds are a separate line in the year of payout, the turnover monitor counts
  receipts only and subtracts no refunds. See docs/CANCELLATION.md.

## Turnover limit monitor (§ 19 UStG)

`turnover.py` counts paid invoices by `paid_date` year (receipts), projects open invoices, and
applies the limits since 2025: previous year above 25,000 € ends the status for the whole year;
the current year limit is 100,000 €, or 25,000 € in the founding year (`INVOICES_FOUNDING_YEAR`),
with immediate effect from the crossing receipt. The invoice list and the new-invoice form show
received, open, limit and headroom, warn at 80 % and when the current year passes 25,000 €.
Issuing is refused when received + open + the new invoice exceed the limit, or the previous year
exceeded 25,000 €, unless overridden with a reason that is logged in the `created` event. Imports
are not checked. Only receipts recorded in the tool count.

## Expenses

- Upload one or many PDF/JPEG/PNG files or XML e-invoices (max. 20 MB each). Identical files are
  rejected by hash. The type is detected from the content, not the file name.
- Documents go to `data/expenses/<upload year>/<YYYYMMDD>_<original name>_<sha8>.<ext>`, same
  write-once rules as invoice PDFs.
- PDFs with a text layer are read with `pdftotext -layout` (first 5 pages). `extract.py` suggests
  vendor (legal form like GmbH, else first line), invoice number, invoice date and the gross total
  (labelled totals like "Gesamtbetrag"/"Zahlbetrag" win, net/VAT lines are skipped, else the largest
  amount with a currency). Scans and photos get no suggestion. No OCR, nothing leaves the server.
- E-invoices (`einvoice.py`): XRechnung/EN 16931 XML in UBL 2.1 (Invoice, CreditNote) or CII is
  archived byte for byte (`doc_type = 'xml'`); anything else that looks like XML is rejected, as is
  XML with DOCTYPE/ENTITY declarations. Seller, number, date and payable amount become the
  suggestion (other currencies are not prefilled; credit notes are flagged, amount stays positive).
  The detail page renders the invoice (parties, dates, lines, totals) from the archived XML; "XML
  ansehen" serves the raw file as `text/plain`, never as renderable XML. `doc_text` holds a plain
  text rendering for search.
- ZUGFeRD/Factur-X PDFs: `pdfdetach` looks for an attached `factur-x.xml`, `zugferd-invoice.xml` or
  `xrechnung.xml`; its values win over the text-layer heuristics. The PDF stays the archived
  document. `suggestion_json.source` records `xml`, `zugferd`, `text` or `none`.
- Every upload stays "zu prüfen" until saved once; "Speichern und nächster" walks the review queue.
  Uploads unreviewed for more than 10 days are marked "über 10 Tage ungeprüft" (GoBD Rz. 47).
- Saving requires a category, and for paid expenses a payment method (bank/card, cash, paid
  privately), unless the expense is voided (GoBD Rz. 50, 79).
- Capital assets: `treatment` ('' | 'asset') is set by hand when reviewing. Assets are excluded from
  the expense total of the overview and shown separately; the surplus is labelled "vor AfA". The
  review form shows a non-blocking hint when the (gross) amount exceeds `GWG_LIMIT_NET_CENTS`
  (800 € net, § 6 Abs. 2 EStG) and the field is empty. Asset register and AfA stay outside the tool.
- Reverse charge (§ 13b UStG): `reverse_charge` ('' | '13b') is set by hand when reviewing. At upload
  `expenses.charged_vat` first checks whether the document charges VAT (e-invoice tax total > 0 or
  category S with a rate > 0; a VAT line with rate and amount > 0 in the PDF text). If it does, the
  amount is recorded in `suggestion_json.vat_charged` and there is no § 13b hint, because a supplier
  abroad may charge German VAT (OSS) and still print conditional reverse charge boilerplate.
  Otherwise `suggestion_json.reverse_charge_hint` records why it may apply (e-invoice VAT category
  AE, seller country ≠ DE, wording such as "reverse charge"); it is shown, never applied.
  The expenses page sums marked, non-void expenses per quarter of the selected year by invoice
  date as the tax base, with 19 % as a labelled orientation value. Filter "Nur § 13b UStG".
  For an invoice in a foreign currency the review form points to the monthly average rate published
  by the BMF (§ 16 Abs. 6 UStG); the tool stores one EUR amount.
- Overview on the archive page: income (paid invoices) vs. expenses (paid expenses except assets) by
  payment date, per selected year, which matches the cash basis of an EÜR before AfA. An expense without a paid date counts
  on its invoice date.

## Archive rules

- PDFs are stored under `data/archive/<year>/Rechnung_<nummer>_<kunde>.pdf`, written with exclusive
  create, fsynced, and made read-only (0444). The DB row and file are committed together.
- Nothing is ever regenerated. Changing `sender.toml` only affects future invoices.
- Every detail page and every backup re-verifies the SHA-256 of the stored PDFs.
- `retain_until` = 31.12. of (issue year + `INVOICES_RETENTION_YEARS`, default 10). It is a
  minimum, not an end date, and nothing is ever deleted. Since 2025 Buchungsbelege such as invoices
  need 8 years (BEG IV); 10 is a deliberate conservative default, see [GOBD.md](GOBD.md#retention).
- Cancelled invoices stay in the archive with status "Storniert" and a reason.
- Invoice numbers follow `YYYY-NNN` without gaps. The archive page lists gaps, numbers outside the
  scheme and numbers whose year differs from the issue date (`archive.number_gaps`). Creating an
  invoice that would add such a finding needs "Abweichende Nummer bewusst verwenden" plus a reason,
  which is logged in the `created` event.
- Marking an invoice paid requires the payment method; setting it back clears it (logged).

## GoBD

See [GOBD.md](GOBD.md) for the gap analysis against the GoBD and the resulting work plan.

## Backups

See [BACKUP.md](BACKUP.md). Daily tar.gz with SQLite snapshot, all PDFs, and a checksum manifest.
Off-site target is intentionally left open; the backup directory is the pickup point.

## Security

- One owner account, scrypt password hash from env, 12h session, Secure/HttpOnly/SameSite cookies.
  Read-only auditor accounts in the database (see above), refused everywhere but an allowlist.
- CSRF token on every POST, login throttle (5 failures -> 15 min lock per client IP).
- Strict CSP, no inline scripts, `X-Frame-Options: DENY`, `no-store` on authenticated pages.
- Port bound to loopback only; Caddy is the only ingress. Client IP from `X-Real-IP`, which Caddy
  always overwrites; no other forwarding header is trusted.
- Every failed login logs `login failed ip=<ip>` to journald (tag `invoices`); fail2ban bans on it.
- Logins, failures, logouts and rejected sessions are kept in the login log (see above), with the
  IP shortened.
- Personal data (IBAN, tax number, address) lives only in `config/sender.toml` on the server,
  never in git.

## Scope

Done:
- New invoice form with PDF preview, auto numbering (`YYYY-NNN`), customer autofill,
  "use as template", Leistungszeitraum, configurable Zahlungsziel.
- Archive list with year/status/search filters, totals, overdue marker.
- Detail page: download/view, mark paid/open, cancel (with or without a Stornorechnung), record
  refunds, notes, integrity status, history.
- Invoices enter the archive through the create form. Invoices issued before the tool existed are
  archived from their original PDF with the `invoices import-invoice` CLI (source "imported"): no
  web route, reason required, number and amount cross-checked with the PDF text, typed
  confirmation, same write-once rules and hash chain as created invoices.
- Backups: automatic daily, manual button, download, rotation, verify, restore CLI. They include
  `data/dokumentation/`, where part 6 of the Verfahrensdokumentation and similar documents live.
- Expenses: upload, text-layer and e-invoice (XRechnung, ZUGFeRD) suggestions, review queue,
  categories, payment method, § 13b and asset marking, search in document text, income/expense
  summary. Included in verify and backups.
- GoBD: hash chain over all logs, control log, Z3 export, Programmidentität, retention per record.
- § 19 UStG: turnover limit monitor with receipts recorded outside the tool.
- Quotes (Angebote): form, own number range with gap analysis, archived PDF, status with
  log, list and detail pages, and turning an accepted quote into an invoice (linked both ways).
- Year lock after the EÜR is filed: "Jahre" page and CLI, reason required each way, triggers.
- Anlage EÜR lines per year with drill-down and in the export, reconciled with the overview.
- Persistent login log (append-only, hash chain, shortened IPs, flood cap) with a filterable page.
- Read-only auditor login (Z1) with expiry, optional audited years, revocation, central allowlist.

Later (not built), see docs/GOBD.md for the full list:
- Off-site backup target (decide: see BACKUP.md options).
- VAT (Regelbesteuerung) once no longer Kleinunternehmer.
- Issuing e-invoices (ZUGFeRD/XRechnung). B2B e-invoicing obligations apply to
  Kleinunternehmer for receiving only (done); issuing stays optional for them.
- Sending invoices by email.
- OCR for scanned expense receipts (tesseract).

# GoBD compliance

State of this tool against the GoBD (BMF-Schreiben vom 28.11.2019, BStBl I S. 1269, geändert
durch BMF-Schreiben vom 11.03.2024, BStBl I S. 374, und vom 14.07.2025, BStBl 2025 I S. 1502,
anzuwenden ab 14.07.2025, Rz. 185). "Rz." refers to the Randziffern of the GoBD in that current
version. This is an engineering reading of the text, not tax advice: have a Steuerberater look at
the Verfahrensdokumentation and at the questions at the end.

Context: Kleinunternehmer (§ 19 UStG), Einnahmen-Überschuss-Rechnung. Rz. 15: the
requirements are judged "auch mit Blick auf die Unternehmensgröße". Proportionality applies, the
principles do not go away.

## Status

Numbers are stable; they are referenced from PRs, code comments and the questions below.

| # | Item | State |
|---|---|---|
| 1 | Verfahrensdokumentation | parts 1–5 in [verfahrensdokumentation/](verfahrensdokumentation/README.md); **open:** the private part 6 (template in the repo, content only on the server) |
| 2 | Programmidentität | done: version in the image and in `system_events`, deploys only from `main` |
| 3 | Complete change log | done: old → new values, reasons required, config changes logged |
| 4 | Z3 export | done: CSV + `index.xml` + DTD, see [EXPORT.md](EXPORT.md); **open:** a test import into IDEA |
| 5 | Control log, restore test | done: `control_runs`, `invoices restore-test` |
| 6 | Off-site backup | provider decided (2026-09-20): Hetzner Storage Box BX11 in Germany, restic over SFTP, see [BACKUP.md](BACKUP.md); **open:** verify the setup against a real Storage Box, including a restore test |
| 7 | Receive e-invoices | done: XRechnung XML and ZUGFeRD, kept unchanged |
| 8 | Completeness and timeliness checks | done: number gaps, 10-day review, category, payment method |
| 9 | Cancellation document | done: Stornorechnung, see [CANCELLATION.md](CANCELLATION.md) |
| 10 | Hash chain, trigger check | done: all logs chained, record states sealed, triggers restored and logged |
| 11 | Read-only auditor login (Z1) | done: accounts created by the owner (CLI `auditor-create`, page "Prüferzugänge") with a required last valid day at most 90 days ahead, a generated password shown once and stored as a scrypt hash, optional audited years; revocable any time; created, revoked and expired in `auditor_events` (migration 14, append-only, hash chain, `state_hash` over the account); one central role check, deny by default, allowlist of read-only GET endpoints tested against the whole URL map; records outside the audited years answer 404, lists stay within one audited year; banner on every page; login log records account and role; a revoked or expired account loses its session on the next request; Z3 export only as download of existing yearly exports of the audited years; not in the Z3 export itself; **open:** questions 25 and 26 |
| 12 | Lock a year after the EÜR is filed | done: `locked_years` (append-only, hash chain), lock (refused while unreviewed uploads count in the year) and unlock with a reason on the "Jahre" page and the CLI, both in the system log; a locked year refuses changes to its figures in Python and in triggers, corrections in an open year stay possible; a reopened year is flagged on every page; state in the overviews, the report and the Z3 export |
| 13 | Map categories to Anlage-EÜR lines (Rz. 97) | done: lines and texts per form year as data (`euer_zeilen.toml`, forms 2025 and 2026 checked against the BMF forms, sources cited; no form for 2024 and earlier, shown as missing instead of borrowed), categories to lines with a marked fallback, page "Anlage EÜR" per year with drill-down, reconciled to the cent with the overview, in the Z3 export (`euer_zeilen`, `euer_belege`); no migration, the mapping version is in the docs and on page and export; **open:** questions 16–23 below |
| 14 | Persistent login log | done: `login_events` (migration 13, append-only, hash chain, in trigger check, backup manifest and restore test): login, failure, refused attempt during the lockout, logout, rejected or expired session, with UTC time, account and role (seam for #11), shortened IP (/24, /48), truncated user agent; never a password or an unknown username; repeated failures collapsed into summary rows with a count, capped per hour; a failing write never blocks a login; page "Anmeldeprotokoll" with filters and a hint after 10 failures; not in the Z3 export, decided below; **open:** question 24 |
| 15 | Issue e-invoices (ZUGFeRD/Factur-X) | **done, optional; open: CI validation (step 3)**. Kleinunternehmer are exempt (§ 34a UStDV). Design in [EINVOICE-ISSUE.md](EINVOICE-ISSUE.md): CII XML (EN 16931, XRechnung 3.0 for buyers with a Leitweg-ID) built by `einvoice_out.py`, hybrid ZUGFeRD/Factur-X PDF/A-3b by `pdfa.py` (pikepdf, sRGB output intent, XML as `/AFRelationship /Alternative`). Archive: hybrid PDF and the XML as separate write-once files with SHA-256 (migration 16, one transaction), both in `invoices verify`, backup manifest, restore test and Z3 export, XML download for owner and auditor from the archived bytes, never rebuilt. A Stornorechnung of an e-invoice is one too (type 384). Validated locally: veraPDF PDF/A-3b pass, Mustang valid, KoSIT accept (XRechnung). Verfahrensdokumentation 2.1, 2.3, 3.1, 3.2, 3.3, 3.6, 3.7; **open:** questions in EINVOICE-ISSUE.md |
| 16 | § 19 note in the 2025 wording (§ 34a Nr. 5 UStDV) | done; invoices created earlier keep the old sentence |
| 17 | GoBD as amended 14.07.2025, retention since BEG IV | done: documentation only, no code change needed |
| 18 | Reverse charge on expenses (§ 13b UStG) | done: flag, hints, quarterly sums |
| 19 | Capital assets out of the expense total | done: register and AfA stay outside the tool |
| 20 | Turnover limit monitor (§ 19 UStG since 2025) | done: status block, warnings, blocking with logged override |
| 21 | Hotfix: cancelling a paid invoice erased the receipt | done: refused, and older cases are reported |
| 22 | External receipts for the § 19 limits | done: append-only table, counted by the monitor |
| 23 | § 13b in foreign currency | done: hint pointing to the BMF average rate (§ 16 Abs. 6 UStG) |
| 25 | Business share of mixed expenses | done: percentage per document, only that share is deducted |
| 26 | Wrong uploads on the expense side | done: own invoices refused, near-duplicate hint, voiding in its own block with a reason each way and a `voided` event, payment data kept (GitHub issue #23) |
| 27 | Angebote | done: own tables `quotes`/`quote_events`, own range `A-YYYY-NNN` with gap analysis, archived write-once PDF with checksum, status log in the hash chain, never in any invoice sum or check, in the Z3 export with their own descriptions and PDFs; an accepted quote becomes an invoice through the normal invoice form with all its checks, linked by `invoices.from_quote_id` (exported as a foreign key) and logged in both histories, a second invoice only after the first is cancelled (GitHub issue #24) |

## What is open

1. **Part 6 of the Verfahrensdokumentation (#1).** The business-specific part: business and
   responsibilities, other systems and the flow of documents (bank, email, paper), the
   Organisationsanweisung for scanning (Rz. 136), where the asset register and the records of
   activities outside this tool are kept, the off-site backup target and its key, and the
   organisational controls actually performed. Template:
   [6-betrieb-vorlage.md](verfahrensdokumentation/6-betrieb-vorlage.md); the filled-in version
   never belongs in this repository.
2. **Off-site backup (#6).** The target is decided: a Hetzner Storage Box BX11 in Germany, written
   with restic over SFTP by `scripts/offsite-backup.sh` (see [BACKUP.md](BACKUP.md)). Still open:
   running the setup against the real Storage Box and recording a first off-site restore test in
   the control log. The decryption key has to stay available for the whole retention period
   (Rz. 134), and a restore test belongs in the control log once a year.
3. **Test import of the export (#4).** `index.xml` is validated against the official DTD in the
   tests, but the ZIP has never been imported into the tax office's audit software (IDEA).
4. **Optional item #15** as listed in the table.
5. **Questions for the Steuerberater** below.

## How the requirements are met

Short map from the GoBD to the implementation; details in the Verfahrensdokumentation.

| Requirement | Rz. | Where |
|---|---|---|
| Nachvollziehbarkeit, Belegfunktion | 30–35, 61–81 | unique numbers, document and booking data linked, history per record |
| Vollständigkeit, Einzelaufzeichnung | 36–43 | number gap analysis, duplicate detection by hash, nothing deletable |
| Zeitgerechtheit | 45–52 | 10-day review warning, recorded capture and booking dates |
| Unveränderbarkeit | 58–60, 107–112 | triggers, write-once files, SHA-256, change log with old → new, hash chain over all logs |
| IKS | 100–102 | automatic checks and the control log, see [5-iks.md](verfahrensdokumentation/5-iks.md) |
| Datensicherheit | 103–106 | access control, daily verified backup, restore test, off-site copy to a Storage Box (setup still to be verified) |
| Aufbewahrung, Formate | 113–144 | received format kept unchanged, e-invoices whole, minimum retention per record, nothing deleted |
| Verfahrensdokumentation | 151–155 | parts 1–5 public, part 6 private |
| Datenzugriff Z1–Z3 | 158–178 | read-only auditor login (Z1), filtered analyses, ZIP export with `index.xml` and DTD |

## Retention

- Since 1.1.2025 (BEG IV) Buchungsbelege, including invoices, are kept 8 years (§ 147 Abs. 3 AO,
  § 14b UStG). Books and records (Aufzeichnungen) stay at 10 years.
- The tool keeps one uniform period, `INVOICES_RETENTION_YEARS`, default 10, as a deliberate
  conservative choice: the database rows are the records (Grundaufzeichnungen) belonging to the
  documents, documents and records stay together, the Verfahrensdokumentation and logs needed to
  understand them are covered, and one rule avoids mistakes about which document is which kind.
- The period starts at the end of the calendar year (§ 147 Abs. 4 AO): of the invoice date for
  invoices, of the upload for expense documents.
- `retain_until` is a minimum, not an end date: the retention period does not end while the
  documents still matter for taxes whose assessment period is open (§ 147 Abs. 3 AO). The tool
  never deletes anything, so nothing happens automatically on that date.

## Public repository

The GoBD do not require the code to be secret. Integrity comes from triggers, hashes, the hash
chain and off-site copies, not from obscurity, and a public git history supports proving
Programmidentität. Rules that follow:

- No business data in the repo: `config/sender.toml`, `data/`, `backups/`, `.env` stay ignored.
- The business-specific part of the Verfahrensdokumentation, the control log and deploy history
  live on the server or in a private repository, never here.
- Test fixtures stay synthetic.

## Where the items were built

The status table at the top is the only current state. Branches of the items built after the
first pass, for the git history:

| # | Item | Branch |
|---|---|---|
| 9 | Cancellation document | `gobd/cancellation` |
| 16 | § 19 note in the 2025 wording | `fix/small-business-note` |
| 17 | GoBD second amendment, retention since BEG IV | `gobd/legal-state-2025` |
| 18 | Reverse charge flag on expenses | `gobd/reverse-charge` |
| 19 | Capital assets excluded from the expense total | `gobd/capital-assets` |
| 20 | Turnover limit monitor | `gobd/turnover-limit` |
| 21 | Hotfix: cancelling a paid invoice erased the receipt | `fix/paid-cancellation` |
| 22 | External receipts for the § 19 limits | `gobd/external-receipts` |
| 23 | § 13b in foreign currency | `gobd/rc-currency` |
| 24 | § 13b hint: no false positive when the document charges VAT | `fix/reverse-charge-false-positive` |
| 25 | Business share of mixed expenses | `feat/business-share` |
| 26 | Wrong uploads on the expense side | `fix/expense-void` |
| 27 | Angebote part A | `feat/quotes` |
| 27 | Angebote part B, quote to invoice | `feat/quote-to-invoice` |
| 12 | Lock a year after the EÜR is filed | `feat/year-lock` |
| 13 | Anlage-EÜR lines | `feat/euer-lines` |
| 14 | Persistent login log | `feat/login-log` |
| 11 | Read-only auditor login (Z1) | `feat/auditor-login` |

## Questions for the Steuerberater

Found while implementing. "Open" means the code takes a documented position that has not been
confirmed; "decided" means the position is deliberate and needs no answer. Business-specific
questions are kept privately outside this repository.

### Open

1. **§ 13b reporting period.** Does the Finanzamt require Umsatzsteuer-Voranmeldungen for the § 13b
   tax of a Kleinunternehmer, or only the annual return? The tool shows quarterly and annual sums
   either way. (#18)
2. **§ 13b timing.** The tax arises with the end of the period in which the service was performed.
   The tool assigns a purchase to a quarter by its invoice date, as it does not record the service
   period. Is that acceptable, or does the service period need its own field? (#18)
3. **Assets between 250 € and 1,000 €.** The tool only knows "asset" or "immediately deductible"
   with the 800 € GWG limit. Should the Sammelposten option (§ 6 Abs. 2a EStG) be supported, and how
   should depreciable assets below the limit that are deliberately depreciated be marked? (#19)
4. **Asset hint on gross amounts.** The hint compares the gross amount with the 800 € net limit, so
   it also appears for net prices between about 673 € and 800 € (at 19 % VAT). Is a net amount field
   worth adding? (#19)
5. **Which activities count.** Receipts outside the tool count toward the Gesamtumsatz (see
   "Decided"), but whether a given activity is unternehmerisch at all, and which of its receipts
   therefore belong in the monitor, needs an answer per activity. (#22)
6. **Cancellation document required?** For an invoice the customer already received, is a separate
   cancellation document required for a Kleinunternehmer, or does the status plus reason suffice?
   Does the customer's bookkeeping prefer the title "Rechnungskorrektur" over "Stornorechnung"?
   (#9, CANCELLATION.md)
7. **Splitting mixed expenses.** An expense can be recorded with a business share below 100 %, and
   only that share is deducted; the Aufteilungsmaßstab is required in the note. Is a share estimated
   by the taxpayer acceptable for the kinds of expense that occur here (subscriptions used privately
   as well), and which of them fall under the Aufteilungsverbot of § 12 Nr. 1 EStG and may not be
   split at all? Is the full amount correct as the § 13b tax base when the service is only partly
   business? (#25)
8. **Refunds and the Gesamtumsatz.** If a paid invoice is cancelled and the money refunded, does the
   refund reduce the § 19 turnover of the refund year, of the receipt year, or not at all? The tool
   subtracts nothing from the turnover and shows the refund separately in the cash overview, where
   it counts in the year it is paid out. (#9, #20, #21)
9. **Voided expenses and their payment data.** A voided expense keeps its payment date and method,
   the conservative choice: nothing that happened is erased. Is that right for a document that was
   genuinely paid but turns out not to be a business expense? And must "privately caused"
   (privat veranlasst, paid from the business account) be a distinct outcome from a plain wrong
   upload, because it affects the EÜR differently (Entnahme)? Today both are "void" with the reason
   in the note; a partly private expense uses the business share instead (#25). (#26)
10. **Documents from a previous year.** May a document found late simply be booked now with its own
    dates (so it counts in the year of payment), or does it need a correction procedure, in
    particular when the EÜR of that year is already filed? The tool's position since the year lock
    (#12): the document is always archived; if it was paid in an open year it is booked there; if
    it was paid in a locked year, the booking is refused and the document stays open until the
    owner decides with the Steuerberater whether the filed EÜR is corrected (then the year is
    reopened with a reason and locked again afterwards). Is that the right procedure, or should a
    small late expense of a filed year rather be booked in the current year? (#26, #12)
11. **Third-party personal data in a document.** If someone whose personal data appears in an
    uploaded document demands erasure (Art. 17 DSGVO), does the retention duty of § 147 AO override
    it (Art. 17 Abs. 3 lit. b DSGVO), and are restricted access or redaction of a copy permissible?
    The tool deletes nothing and takes no position on this yet. (#26)
12. **§ 19 note on an Angebot.** The tool prints the § 19 note in the current wording on every
    quote, as on invoices. § 34a Nr. 5 UStDV only requires it on invoices, and no supply has happened
    yet when the quote is written. Is the note useful there (it tells the customer the price is final,
    without VAT), or should it go, or be phrased differently? (#27)
13. **Quote and later invoice differ.** When an accepted quote is invoiced with other positions or
    amounts, is the quote with its status and the invoice enough, or should the reason for the
    difference be recorded? The tool requires no reason: it shows a non-blocking hint and records
    both totals in the invoice history; a reason can go into the invoice note. (#27)

14. **Unlocking a filed year at all.** The tool allows unlocking a locked year with a reason; the
    step is logged in a hash chain and the year is flagged on every page until it is locked again.
    Is that the right balance, or should a filed year stay closed for good, so that every later
    change goes through counter-entries in the current year? A berichtigte EÜR (§ 153 AO) needs the
    old year's figures changed, which speaks for allowing it. (#12)
15. **What a lock should cover.** The lock refuses changes to the figures of the year: receipts and
    refunds by payment date, expenses by booking date, § 13b sums by the quarter of the document date, new documents
    dated in it. It allows notes, the late payment of an open item of the locked year in an open
    year, a Stornorechnung dated today for an invoice of the locked year, and archiving an upload
    dated in it (recorded as open). Should the lock also cover the § 19 turnover of the previous
    year (it does, through the payment dates), open invoices issued in the locked year (they count
    nowhere until paid), or anything else the Steuerberater relies on after filing? (#12)
16. **Refunds in the EÜR.** A paid Stornorechnung (money paid back to a customer) lowers line 12
    (Betriebseinnahmen als Kleinunternehmer) of the year it is paid, since the Anleitung asks there
    for the "tatsächlich vereinnahmten Gesamtbetrag". The Anleitung says nothing about refunds.
    Is netting them in line 12 right, or should a refund be a Betriebsausgabe (line 60 in 2025,
    61 in 2026)? The profit is the same; the reported receipts differ. Two consequences of netting:
    line 12 can turn negative in a year with refunds but few receipts, and line 12 is the turnover
    the tax office sees for § 19 UStG, so netting lowers it, while the tool's limit monitor counts
    the receipts without deducting refunds. (#13)
17. **§ 13b tax of a Kleinunternehmer.** The tool expects the VAT paid to the Finanzamt on § 13b
    purchases to be booked as its own expense with the category "Umsatzsteuer" and maps it to
    "An das Finanzamt gezahlte und ggf. verrechnete Umsatzsteuer" (line 58 in 2025, 59 in 2026) in
    the year of payment. The Anleitung only speaks of tax paid "aufgrund der
    Umsatzsteuervoranmeldungen oder aufgrund der Umsatzsteuerjahreserklärung", which fits the
    § 18 Abs. 4a UStG declaration. Is that line right, and is the purchase itself correctly entered
    with its net invoice amount (no VAT on the invoice) in the line of its category? The Anleitung
    to that line names the 10-day rule of § 11 Abs. 2 Satz 2 EStG: a Vorauszahlung due and paid
    within ten days after the turn of the year belongs to the previous year. The tool books by
    payment date and only shows a non-blocking hint for Umsatzsteuer payments dated 1 to 10
    January. Is a hint enough, or should such a payment be moved to the previous year, and does
    the rule apply to the § 13b declaration of a Kleinunternehmer at all? (#13)
18. **Hosting and other running IT costs.** Hosting, servers and domains are mapped to "Laufende
    EDV-Kosten (z. B. Beratung, Wartung, Reparatur)" (line 50/51). Is that the intended line, or do
    they belong in "Übrige unbeschränkt abziehbare Betriebsausgaben" (60/61) or "Miete/Leasing für
    bewegliche Wirtschaftsgüter" (47/48)? (#13)
19. **Hardware under the GWG limit.** Hardware not marked as an asset is mapped to "Aufwendungen für
    geringwertige Wirtschaftsgüter nach § 6 Abs. 2 EStG" (36/37). Is that right for every
    independently usable item up to 800 € net, also below 250 € (the Anleitung requires a separate
    register only above 250 €), and how does the one-year useful life for computer hardware
    (BMF-Schreiben vom 22.02.2022) fit with it? Accessories that are not independently usable would
    belong elsewhere. A GWG with a business share below 100 % enters the GWG line with that share
    only. Is that right, or is the usual treatment for business assets used privately to be
    applied: the full cost in the GWG line and the private use as a Nutzungsentnahme (line 21,
    "Sonstige Sach-, Nutzungs- und Leistungsentnahmen"), and nothing at all below 10 % business
    use (no Betriebsvermögen)? (#13)
20. **Software and tools left unmapped.** "Software" (subscriptions, or licences bought outright as
    immaterielle Wirtschaftsgüter) and "Werkzeug" have no clear line, so they land in the fallback
    line with a marker. Which lines should they use: software subscriptions in "Laufende
    EDV-Kosten" or "übrige", bought licences and tools as GWG? (#13)
21. **Line 13 of the form.** "davon nicht steuerbare Umsätze sowie Umsätze nach § 19 Abs. 2 Satz 1
    Nr. 1 und 2 sowie Satz 2 UStG" is not filled by the tool. Which receipts of a Kleinunternehmer
    belong there, for example services to businesses abroad (place of supply outside Germany), and
    should the tool mark such invoices? (#13)
22. **Losing § 19 UStG and the Anlage EÜR.** When the previous year's turnover exceeded 25,000 € or
    the current year's limit was crossed, the tool leaves line 12 empty, shows a blocking error and
    marks the export: receipts then belong in lines 15 to 17, partly with VAT the tool does not
    compute. In the year the 100,000 € limit is crossed, which receipts stay in line 12 (those
    before the crossing receipt) and which go to line 15 with VAT in line 17? What else changes for
    that year (Vorsteuer in line 57/58, Umsatzsteuer-Voranmeldungen)? (#13)
23. **"Büro" and "Gebühren".** These categories are left unmapped (fallback line with a marker):
    "Büro" may be office supplies (Arbeitsmittel, line 51/52) or office rent (Raumkosten, line
    39/40), and "Gebühren" may be bank fees (usually übrige, 60/61) or public fees (Beiträge,
    Gebühren, Abgaben, 49/50). Which lines are right, and should the tool ask for more specific
    category names instead? (#13)
24. **Login log and data protection (for data protection advice rather than tax).** The login log
    (`login_events`) is append-only and never deleted, like every log of the tool. Per login,
    failure and logout it stores the time, the network of the client's IP address shortened to /24
    (IPv4) or /48 (IPv6), the browser's user agent (up to 120 characters) and, for known accounts
    only, the account name. Full IP addresses of failures are only in the server journal, with its
    own retention. Data subjects are the owner and strangers trying to log in. Legal basis assumed:
    Art. 6 Abs. 1 Buchst. f DSGVO (security of the system, proof of access control, GoBD Rz. 103).
    The tension: the log is not part of the books, which is why it is left out of the Z3 export,
    so GoBD retention alone does not justify keeping it ten years; the reason to keep it is the
    documented access control. IP network and user agent are inside the hashed, trigger-protected
    content of each row, so a real deletion period cannot be added by deleting or blanking rows:
    it needs a re-seal migration (recompute the chain after blanking old values, logged as a schema
    change) or a design change (for example IP and user agent in a separate, unchained table).
    (a) Is a /24 network still personal data here, given that time and user agent are stored with
    it and may single out a person together? (b) Does it need a deletion period (Art. 5 Abs. 1
    Buchst. e, Art. 17 DSGVO), or is keeping it as long as the other records justified as part of
    the documented access control? If a period is needed, which one, and is a yearly re-seal
    migration acceptable? (c) Must strangers who try to log in be informed under Art. 13 DSGVO, for
    example by a short note with a link to a privacy notice on the login page? (d) Do the GoBD
    expect the login log itself to be kept, or only the description of the access control in the
    Verfahrensdokumentation? (#14)
25. **Z1 for data from before the program.** Invoices issued before the program existed are
    imported as PDFs with their data (`import-invoice`), so they are in Z1 like the others. Records
    kept elsewhere before the program (earlier invoices not imported, expenses, the records of
    activities outside the tool, Teil 6) are not. Does the unmittelbare Datenzugriff (Rz. 165) have
    to cover those years through this program too, or is it enough to give access to them in the
    system where they are kept, or on paper where they were kept on paper? (#11)
26. **Scope of an auditor limited to audited years.** The tool counts a record into an audited
    year when one of its own dates falls into it: an invoice by its date or its payment date, an
    expense by booking or document date, a quote by its date or as the quote of an invoice in
    scope. The control log is shown whole (no business transactions), and links to a related record
    of another year (for example a Stornorechnung issued the following year) show its number but
    not its page. Is that the right boundary for "the period under audit", or should the
    Stornorechnung of an audited invoice, or the following year's 10-day payments (§ 11 Abs. 2
    Satz 2 EStG), be visible too? (#11)

### Decided

- **The login log is not in the Z3 export** (#14). It documents access to the program, not
  business transactions: no Buchungsbeleg, no record of the books, so not part of the data access
  of Rz. 158 ff., and it holds personal data of strangers. It is part of the database, so it is in
  every backup and checked with it, and an auditor can be shown the page. Only shortened IP
  networks are stored, so that "nothing deleted" does not mean keeping full addresses for years.
- **Z3 export for the auditor: download only** (#11). Creating an export writes a ZIP into the
  backup folder and a control log entry, so the auditor cannot create one. The auditor can download
  the exports the owner created, on the page "Kontrollprotokoll"; an auditor limited to audited
  years sees only the yearly exports of those years, not the export of all years. The owner creates
  them on the Backups page or with `invoices export --year`.
- **Auditor accounts are not in the Z3 export** (#11). Like the login log, they document access to
  the program, not business transactions, and they hold password hashes. They are in every backup.
- **Auditor accounts end once** (#11). A revoked or expired account cannot be extended or reopened;
  a longer audit gets a new account with its own name, so every login in the log points to one
  period of access. At most 90 days per account keeps a forgotten account from staying open.
- **The Anlage-EÜR mapping is not stored per locked year** (#13). The lines are computed from the
  bookings and `euer_zeilen.toml`, whose version is shown on the page and in the export; the
  program version in operation is logged in `system_events`, so the mapping that applied at any
  time follows from git. A lock freezes the bookings; a later mapping change can only move amounts
  between lines, never change the totals, and the reconciliation would show any difference.
- **Income outside the tool counts** (was question 5). For VAT a person has one Unternehmen covering
  all of their self-employed activities (§ 2 Abs. 1 Satz 2 UStG), so the Gesamtumsatz of § 19
  includes receipts not invoiced here. Implemented as append-only external receipts (#22); which
  activities belong in it stays open above.
- **Blocking on projected amounts stays** (was question 6). The monitor counts open invoices toward
  the limit and refuses a new § 19 invoice when the projection exceeds it. Once the limit is
  crossed, later receipts are taxable even for work done earlier, so an open § 19 invoice is a real
  risk; the exceptions are covered by the override, whose reason is logged. (#20)
- **Quotes are kept ten years** (issue #24). A sent quote is a Handels- oder Geschäftsbrief with six
  years (§ 147 Abs. 1 Nr. 3, Abs. 3 AO); the tool uses its one uniform period instead, which covers
  the six years, keeps an accepted quote as long as the invoice it led to, and avoids a second rule.
  Drafts that were never sent would not need keeping (Rz. 5); archiving every quote on creation is
  the simple and safe side. (#27)
- **Expired quotes are only displayed as expired** (issue #24). A status never changes by itself;
  an open quote past its validity date is shown as "Abgelaufen" until someone sets a status, which
  is logged like every other change. (#27)
- **One counting invoice per quote** (issue #24). An accepted quote can be turned into a new
  invoice only when every earlier invoice from it is cancelled, e.g. after a mistake corrected by a
  Stornorechnung. Two invoices that both count for one accepted quote would bill the work twice. (#27)
- **Cancellation: same number sequence, title "Stornorechnung", document in `invoices`** with a
  negative amount and the refund tracked on it. (#9, CANCELLATION.md)

## History

1. First pass (#1–#10, #16 excluded): change log, Programmidentität, control log, export, receiving
   e-invoices, checks, hash chain, Verfahrensdokumentation.
2. Review against § 34a UStDV, § 19 UStG and the GoBD 2025 (#16–#20).
3. Second review: hotfix #21, cancellation document #9, external receipts #22, currency hint #23.
4. Wrong uploads on the expense side (#26, GitHub issue #23).
5. Angebote part A (#27, GitHub issue #24).
6. Angebote part B: turning an accepted quote into an invoice (#27, GitHub issue #24).
7. Year lock after the EÜR is filed (#12).
8. Anlage-EÜR lines per form year, reconciliation and export (#13).
9. Persistent login log (#14).
10. Read-only auditor login, Z1 (#11).

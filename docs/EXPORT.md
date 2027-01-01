# Datenexport for a tax audit (Z3)

GoBD Rz. 128, 167 and the Anlage (2024 version): in an audit the tax office may demand all
records on a data carrier in a machine-readable format its audit software (IDEA) reads without
extra tools. SQLite is not one of those formats, so the app writes a ZIP of CSV files described
by an `index.xml`.

```sh
docker compose run --rm app invoices export --year 2025   # one year
docker compose run --rm app invoices export               # everything
```

Or on the "Backups" page, section "Datenexport für die Betriebsprüfung". Files land in
`backups/exports/gobd-export-<year|alle>-YYYYMMDD-HHMMSS.zip` (read-only, not rotated). Every run,
successful or not, is recorded in the control log (`control_runs.kind = export`).

## Contents

| File | |
|------|---|
| `invoices.csv`, `events.csv`, `expenses.csv`, `expense_events.csv`, `external_receipts.csv`, `quotes.csv`, `quote_events.csv`, `system_events.csv`, `control_runs.csv`, `locked_years.csv` | One CSV per table. Any table a later migration adds is exported too. A year export holds only that year: invoices by issue date, quotes by date (plus older quotes an exported invoice came from), expenses by booking date, the record histories of those records, `external_receipts` by `received_on`, `locked_years` by `year`, `system_events` and `control_runs` by the year of `at` (UTC). For these four logs a year export is a slice of the hash chain: the first row's predecessor is not in the file, the chain can be recomputed from there on. A full export holds every row. |
| `euer_zeilen.csv`, `euer_belege.csv` | Derived analysis, computed at export time (docs/GOBD.md item 13): per year the sums by line of the Anlage EÜR, and each counting document with its line and the amount that counts. A year export covers that year, a full export every year with a receipt or expense. If the lines do not reconcile with the overview, the export is still created (the Datenüberlassung is a legal duty) without these two tables, and README.txt names the difference. In a year in which § 19 UStG no longer applies, `line` of the income stays empty and `note` gives the reason. Own running `id` as primary key; `document_id` points to `invoices.id` or `expenses.id` depending on `source`, so no `<ForeignKey>` is declared. |
| `index.xml` | GDPdU "Beschreibungsstandard", `<!DOCTYPE DataSet SYSTEM "gdpdu-01-03-2019.dtd">` |
| `gdpdu-01-03-2019.dtd` | The DTD, which the standard requires next to `index.xml` |
| `archive/<pdf_path>` | Archived invoice PDFs, and the quote PDFs below `archive/angebote/` |
| `archive/<xml_path>` | The archived XML of e-invoices (CII), next to their hybrid PDF, exactly as archived |
| `expenses/<doc_path>` | Uploaded expense documents, original format |
| `README.txt` | German explanation for the auditor: format, links between tables, status values, event actions |

- **Unfiltered, schema-driven** (Rz. 173): columns come from `PRAGMA table_info`, so a column
  added by a migration appears without code changes. Primary key first, then schema order; the
  CSV header and `index.xml` list the same columns in the same order.
- **CSV format** (Anlage defaults): header row, `;` separator, CRLF record delimiter, `"` text
  qualifier with doubled quotes, UTF-8 without BOM. Line breaks inside a text are written as LF
  so CRLF only ever ends a record.
- **Types**: INTEGER columns are `<Numeric/>`; `issue_date`, `due_date`, `paid_date`,
  `expense_date`, `retain_until` are `<Date>` with format `YYYY-MM-DD`; everything else, including
  UTC timestamps (`at`, `created_at`, `updated_at`, ISO 8601), is `<AlphaNumeric/>`.
- **Money**: `amount_cents` stays the stored integer; a derived `amount_eur` column follows it with
  decimal comma (`<Numeric><Accuracy>2</Accuracy></Numeric>`).
- **Links**: `<ForeignKey>` for `events.invoice_id -> invoices`,
  `expense_events.expense_id -> expenses`, `quote_events.quote_id -> quotes`,
  `invoices.cancels_invoice_id -> invoices` (Stornorechnung to the cancelled invoice) and
  `invoices.from_quote_id -> quotes` (invoice to the accepted quote it was created from). A table
  may carry several `<ForeignKey>` elements (`ForeignKey*` in the DTD).
- **Year filter**: invoices by `issue_date`, quotes by `issue_date` plus any older quote an exported
  invoice was created from (so `from_quote_id` always resolves), expenses by booking date (payment
  date, else document date, else upload day), change logs only for the exported rows. System and control logs are
  always complete.
- **Integrity**: the hash chains, record states and triggers are verified and every document is
  checked against its SHA-256 first; any problem aborts the export. The table rows are read in one SQLite transaction.

The DTD (`src/invoices/gdpdu-01-03-2019.dtd`, version 1.6) is taken verbatim from the
"Beschreibungsstandard GDPdU/GoBD" published by Audicon / CaseWare Germany. Each table declares
`<Range><From>2</From></Range>` because the CSVs start with a header row, as the standard's FAQ
prescribes. The tests validate every generated `index.xml` against this DTD with `xmllint`. The
official DTD's `Media` content model (`Command*, Table*, Command*`) is not deterministic by strict
XML rules, which libxml2 rejects, so the tests validate against a copy with the trailing
`Command*` removed; the exports never contain `Command` elements, so this changes nothing for them.
`DataSupplier` name and location come from `config/sender.toml` (empty if it cannot be loaded).

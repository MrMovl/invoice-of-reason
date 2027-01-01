# Issuing e-invoices (spike for docs/GOBD.md #15)

Status: **build steps 1 to 3 done** (XML builder and data; hybrid PDF, archive and Storno;
validators in CI, see "Build steps"); issuing is switched on (`einvoice_out.ISSUING_ENABLED = True`).
The spike's
prototype code (`cii.py`, `pdfa.py`, `validate.sh`) is on the branch `spike/einvoice-issue`
(commit 9da7011), not in main. As of 2027-01-01.

## Recommendation

**ZUGFeRD / Factur-X hybrid PDF, profile EN 16931, CII syntax**, as an opt-in per invoice. Add the
**XRechnung** guideline ID only when the buyer asks for it (public buyers with a Leitweg-ID).

- A Kleinunternehmer never has to issue e-invoices, not in 2027 and not in 2028 (§ 34a Satz 4
  UStDV; BMF FAQ e-Rechnung). Sending one voluntarily needs no consent from the recipient (UStAE
  14.7a Abs. 3 as amended by the BMF letter of 15.10.2025). Receiving is already built
  (`einvoice.py`). Issuing becomes mandatory once the business leaves § 19; it then has to come
  with VAT support anyway.
- B2B customers of a small consultancy read the PDF, and their bookkeeping reads the XML. The
  hybrid serves both with one file. A plain XRechnung XML is only needed for public buyers, and
  the same builder produces it: the difference is the guideline ID plus four XRechnung-only fields
  (see the table).
- CII rather than UBL: ZUGFeRD and Factur-X embed CII only, so one syntax covers both cases.
  `einvoice.py` already reads both syntaxes.
- Versions current today: **ZUGFeRD 2.6 / Factur-X 1.10** were published on 8 Dec 2026 and apply
  from **4 Jan 2027**; until then 2.5.2 is current. Code list and Schematron fixes only, backward
  compatible (ferd-net.de news and downloads, fnfe-mpe.org). **XRechnung 3.0.2** (spec of
  20.06.2024), KoSIT validator configuration **v2026-08-31** (CEN Schematron 1.3.16), KoSIT
  validator **1.6.3**. The embedded XML does not carry the ZUGFeRD minor version: the guideline ID
  `urn:cen.eu:en16931:2017` and the XMP `fx:Version 1.0` are the same across 2.x.

## § 19 UStG in EN 16931

| What | Value | Rule / source |
|---|---|---|
| VAT category BT-118, BT-151 | `E` (exempt), rate `0` | BR-E-*. Category `O` is wrong here: BR-O-02 forbids a seller VAT ID, and § 19 is an exemption since 2025 |
| Exemption reason BT-120 | "Kein Ausweis von Umsatzsteuer, da Kleinunternehmer gemäß § 19 UStG" | BR-E-10 (BT-120 or BT-121). Wording from XRechnung 3.0.2 spec section 13.3, which puts the same text into BT-33 |
| Exemption reason code BT-121 | none | No VATEX code for § 19 in code list 1.3.17; the XRechnung spec says not to send one |
| Tax totals | BT-110 = 0.00, BT-117 = 0.00, BT-116 = net | BR-E-08, BR-E-09 |
| § 34a Nr. 5 UStDV note | BT-22 note with subject code `REG`, as printed (`SMALL_BUSINESS_NOTE`) | free text |
| Seller tax number BT-32 | Steuernummer, CII `SpecifiedTaxRegistration/ID schemeID="FC"` | satisfies BR-E-02 and BR-DE-16 |
| Seller identifier BT-29 | **also the Steuernummer**, if there is no USt-IdNr | **BR-CO-26** accepts BT-29, BT-30 or BT-31 but not BT-32. A first run without BT-29 was rejected for exactly this reason. The FeRD § 19 sample does the same. Alternative: request a USt-IdNr (BT-31) from the BZSt |

Stornorechnung: **type code 384** (corrected invoice) with BG-3 (BT-25 = original number, BT-26 =
original date). Amounts are negative, as in the app; **BR-27 forbids a negative net price**, so a
position is quantity `-1` at the positive price. This matches the FeRD sample `E20_Rechnungskorrektur`
and the federal FAQ (e-rechnung-bund.de). 381 (credit note, positive amounts) also validates, but
XRechnung defines it as a commercial credit note. BR-DE-26 (a warning) expects BG-3 for 384. The
BMF letter of 15.10.2026 (Rn. 20–21) leaves the type code open, provided the document is
unambiguous.

## Field mapping and missing data

"App" means `InvoiceData`, `Sender` (`config/sender.toml`) and the invoice form (`new.html`).
XR = required only by the XRechnung CIUS, not by the ZUGFeRD EN 16931 profile.

| BT | Meaning | CII | App today | Gap |
|---|---|---|---|---|
| 1, 2, 3 | number, date, type | `ExchangedDocument` | `number`, `issue_date`, 380/384 | none |
| 9, 20 | due date, terms | `SpecifiedTradePaymentTerms` | `due_date`, `payment_days` | none (BR-CO-25) |
| 10 | buyer reference / Leitweg-ID | `BuyerReference` | none | **XR (BR-DE-15)**: form field, per invoice |
| 13 | order reference | `BuyerOrderReferencedDocument` | none | optional; useful for customers with POs |
| 22 | notes | `IncludedNote` | § 19 note, Storno reference | none |
| 25, 26 | original invoice | `InvoiceReferencedDocument` | `cancels_invoice_id` → number, date | none |
| 27, 29, 32, 33 | seller name, ID, Steuernummer, legal info | `SellerTradeParty` | `name`, `tax_number` | none (BT-29 = Steuernummer) |
| 31 | seller VAT ID | `SpecifiedTaxRegistration schemeID="VA"` | none | optional `vat_id` in sender.toml |
| 34 | seller electronic address | `URIUniversalCommunication schemeID="EM"` | `email` | none |
| 35–40 | seller address | `PostalTradeAddress` | `street`, `city` as "12345 Ort" | postcode split by regex (works for DE); **country** missing: `country = "DE"` in sender.toml |
| 41, 42, 43 | seller contact | `DefinedTradeContact` | `account_holder`, none, `email` | **phone missing, XR (BR-DE-6)**: `phone` in sender.toml |
| 44, 50–55 | buyer name, address | `BuyerTradeParty` | `customer_name/street/city` | postcode split; **buyer country** missing (form field, default DE) |
| 49 | buyer electronic address | `BuyerTradeParty/URIUniversalCommunication` | none | **XR (PEPPOL-EN16931-R010)**: buyer e-mail, form field |
| 72 / 73, 74 | delivery date / period | `ActualDeliverySupplyChainEvent` / `BillingSpecifiedPeriod` | `service_date` free text; the form has `service_from`, `service_to` | parse the text (prototype) or store both dates in `payload_json` |
| 81, 84–86 | SEPA credit transfer 58, IBAN, holder, BIC | `SpecifiedTradeSettlementPaymentMeans` | `iban`, `account_holder`, `bic` | none. Storno: code `1`, since the buyer's IBAN for a refund is unknown (BR-DE-1 needs BG-16) |
| 126–154 | lines | `IncludedSupplyChainTradeLineItem` | `LineItem` title, description, amount | quantity 1, unit `C62`; no quantity/unit price in the app (fine for EN 16931) |

Running the XRechnung variant with only today's data gives exactly the expected rejections
(`invoice-xrechnung-appdata.xml`): BR-DE-15 (BT-10), BR-DE-6 (BT-42), PEPPOL-EN16931-R010 (BT-49).
The EN 16931 variant is **valid with today's data**, apart from the BT-29 fix in the builder.

How to collect it, without touching hashed or immutable columns:

- `sender.toml`: `country` (default `DE`), `phone`, optional `vat_id`. Add them to `Sender` with
  defaults, so existing files and snapshots keep working. They are snapshotted into `payload_json`
  as today.
- Invoice form: checkbox "E-Rechnung (ZUGFeRD) erzeugen", buyer country (default DE), and under
  "XRechnung" the buyer reference and buyer e-mail. Store them in `payload_json` under
  `"einvoice": {...}`. That column is written once and covered by the immutability trigger, so no
  migration of existing rows is needed.
- One additive migration: `ALTER TABLE invoices ADD COLUMN einvoice TEXT NOT NULL DEFAULT ''
  CHECK (einvoice IN ('', 'en16931', 'xrechnung'))`, recreate `invoices_immutable` with the new
  column (same pattern as `kind` and `from_quote_id`). It marks which documents carry XML, for the
  list, the export and the auditor view.
- Quotes stay as they are (no e-invoice).

## PDF/A-3b and the hybrid

Both ways produce files that **pass veraPDF 1.30.4 (PDF/A-3b) and Mustang 2.27.0 (ZUGFeRD 2.6
rules)**. Both ran in a `debian:trixie-slim` container with the Debian packages (reportlab 4.3.1,
pikepdf 9.5.2) and also on reportlab 5.0.1. Output is byte-identical across runs (`invariant=1`,
`deterministic_id=True`). The app's own receiving code (`einvoice.from_pdf`, via `pdfdetach`)
reads both back correctly.

What a hybrid needs: XMP metadata with `pdfaid:part=3`, `conformance=B`, the Factur-X fields
(`fx:DocumentType INVOICE`, `fx:DocumentFileName factur-x.xml`, or `xrechnung.xml` for the
XRechnung profile, `fx:Version 1.0`, `fx:ConformanceLevel EN 16931` or `XRECHNUNG`) and the PDF/A
extension schema describing them; Info and XMP values must agree. It also needs an sRGB output
intent, the XML as `/EmbeddedFile /Subtype /text#2Fxml` with `/AFRelationship /Alternative`,
listed in `/Names/EmbeddedFiles` and in the catalog's `/AF`, and every font embedded (the app
uses only embedded TTFs).

1. **reportlab only** (`PdfA3Canvas`): adds the objects to reportlab's catalog before saving. Two
   traps found by veraPDF: reportlab writes `endstream` directly after binary data (ISO 19005
   6.1.7.1, 15 failures on the font streams), and `PDFName` escapes `#`, so the MIME type has to
   be written as a raw name. The first is fixed by wrapping `pdfdoc.PDFStream.format` during
   `save()`. That works, but it depends on undocumented internals (`PDFCatalog.__NoDefault__`,
   `PDFStream.format`) and, as written, patches a class while gunicorn runs 4 threads. A real
   build would patch once at import, which changes the bytes of every PDF (and the pinned hashes
   in `tests/test_pdf.py`).
2. **pikepdf post-processing** (`attach_pikepdf`): renders the normal PDF and then adds the XMP,
   the output intent and the attachment through documented APIs (`AttachedFileSpec` with
   `relationship`). qpdf rewrites the streams with correct EOLs. The plain PDF path stays exactly
   as it is today.

**Choice: pikepdf.** `python3-pikepdf` 9.5.2 is in trixie for amd64, arm64, armhf and armel. It
adds about 13 MB to `/usr`, pulling in python3-lxml, libqpdf30, libxml2 and libxslt. It keeps
reportlab untouched, and invoices without e-invoice keep their current bytes. The reportlab way
stays as a fallback without the extra package. The `factur-x` PyPI package is not needed.

ICC profile: `sRGB.icc` from Debian `colord-data` (16 KB, CC0-1.0, `data/profiles/*` in its
copyright file). **Vendor the file** into `src/invoices/` next to the fonts rather than installing
the package, so the PDF bytes do not depend on a package version.

Archive (decided in step 2): **both profiles archive two files**, the hybrid PDF (`pdf_path`)
and the XML as its own write-once file next to it (`xml_path`, same name with `.xml`), each with
its SHA-256 in the row and in the `created` event, written in the same transaction as today's PDF.
The GoBD treat the XML as the invoice (Rz. 118 ff.), and for an XRechnung the XML alone is what the
public buyer receives (usually through its portal); the PDF is then only the readable copy, with
`xrechnung.xml` embedded. Keeping the XML as its own file costs a few KB and makes the record
checkable and exportable without a PDF tool, and the download hands out exactly the archived
bytes. Keeping the PDF for an XRechnung as well covers Rz. 119 (a readable part with additional
content, here the printed Leitweg-ID and order number, is to be kept) and costs nothing extra,
since the PDF is made anyway. The two are the same XML byte for byte; `tests/test_einvoice_pdf.py`
checks that.

AFRelationship: **Alternative**. Factur-X 1.07.2 / ZUGFeRD 2.3.2, section 6.2.2 allows only
`Alternative` in Germany for BASIC, EN 16931, EXTENDED and XRECHNUNG (the PDF is a visual
representation of the same legal content); `Data` is for MINIMUM and BASIC WL, which are not
invoices in Germany. The step 2 brief's "Data for EN 16931" was checked against this and not
followed.

## Validation

| File | KoSIT 1.6.3 + XRechnung conf 2026-08-31 | Mustang 2.27.0 | veraPDF 1.30.4 |
|---|---|---|---|
| invoice, EN 16931 | n/a (no XRechnung ID) | valid (1 warning PEPPOL-EN16931-R008: empty `ApplicableHeaderTradeDelivery` when only a period is known) | |
| invoice, XRechnung | **accept** | valid | |
| invoice, XRechnung, today's data only | reject: BR-DE-15, BR-DE-6, PEPPOL-EN16931-R010 (expected) | invalid | |
| Storno 384 / 381, both profiles | **accept** | valid | |
| hybrid PDF, reportlab and pikepdf, both profiles, and Storno 384 | | valid (PDF/A-3b and XML) | **PASS 3b** |
| step 2, from the app (`test_sample_documents_for_the_validators`): invoice and Storno, EN 16931 and XRechnung, PDF and XML (8 files) | **accept** (both XRechnung XML) | valid, 0 warnings (all 8) | **PASS 3b** (all 4 PDFs) |
| step 3, CI samples (`scripts/einvoice-samples.py`, 10 files, see below) | **accept** (both XRechnung XML) | valid, 0 warnings (all 10, PDF/A-3b included) | via Mustang |
| step 3, tampered: GrandTotalAmount changed in an XRechnung XML, `pdfaid:part` removed from a PDF | **reject** | invalid (BR-CO-15; PDF/A) | |

Before the BT-29 fix, every file failed with BR-CO-26, so the validators do catch semantic errors.

Downloads, all pinned with SHA-256 in `scripts/einvoice-validate.sh` (GitHub release asset digests):

- KoSIT validator `validator-1.6.3-standalone.jar` (10 MB), github.com/itplr-kosit/validator
- XRechnung configuration `xrechnung-3.0.2-validator-configuration-2026-08-31.zip` (0.5 MB),
  github.com/itplr-kosit/validator-configuration-xrechnung
- Mustang `Mustang-CLI-2.27.0.jar` (58 MB, bundles veraPDF 1.30.4 and the ZUGFeRD 2.6 XSLT),
  github.com/ZUGFeRD/mustangproject, also on Maven Central as `org.mustangproject:Mustang-CLI`
- veraPDF greenfield 1.30.4, software.verapdf.org (izpack installer, PGP signature only, no
  SHA-256). **Not needed in CI**: Mustang runs the same veraPDF PDF/A-3b profile.

### In CI

The workflow `.github/workflows/einvoice.yml` runs on pull requests and pushes to `main` that touch
`src/invoices/**`, the Dockerfile, `.dockerignore`, the example sender, the two scripts or the
workflow itself, weekly (the sample stage installs the current Debian packages, which can change
the PDFs on their own) and by hand via "Run workflow":

1. `docker build --target einvoice-samples --output type=local,dest=out/einvoice .` runs
   `scripts/einvoice-samples.py` in the runtime image (Debian packages, pikepdf). It issues through
   `archive.issue_invoice` and `archive.cancel_invoice` into a fresh database in a temporary data
   directory with `config/sender.example.toml`: an EN 16931 invoice with three positions, a service
   period, an order reference and special characters (`& < > „ “ ß ↔ ×`), one to an Austrian
   buyer, an XRechnung with Leitweg-ID, order reference and period, and the Storno of the EN 16931
   and the XRechnung invoice. Out come 5 PDFs and 5 XMLs. Java never enters an image.
2. `actions/setup-java` (Temurin 21 JRE) and `actions/cache` for `~/.cache/einvoice-validators`,
   keyed on `scripts/einvoice-validate.sh --versions` (the three versions and a hash of the three
   checksums).
3. `scripts/einvoice-validate.sh out/einvoice out/reports` downloads missing jars, checks every
   jar's SHA-256 on every run (a cache hit too; a mismatch downloads once more and fails if the new
   copy does not match either), runs Mustang on all files (for PDFs with veraPDF PDF/A-3b) and KoSIT
   on the XMLs with the XRechnung guideline ID. `EINVOICE_EXPECT=5,5,2` makes it fail unless there
   are exactly 5 PDFs, 5 XMLs and 2 XRechnung XMLs. Any invalid result, KoSIT reject or non-zero
   KoSIT exit fails the job; the table goes to the job summary. On failure
   the samples and reports are uploaded as the artifact `einvoice-validation` (14 days).

Runtime: about 2 to 3 minutes, mostly the image build (apt) and about 35 s of validation
(Mustang about 3 s per file, KoSIT one run for both XMLs); the first run also downloads 70 MB.

Run it locally (Java 17 or newer, curl, unzip or the JDK's `jar`):

```sh
docker build --target einvoice-samples --output type=local,dest=out/einvoice .
EINVOICE_EXPECT=5,5,2 scripts/einvoice-validate.sh out/einvoice out/reports
```

Without a local Java, as your own user so `out/` is not owned by root and the jars stay in
`~/.cache/einvoice-validators` (the JDK image, because its `jar` unpacks the configuration):

```sh
mkdir -p ~/.cache/einvoice-validators
docker run --rm --user "$(id -u):$(id -g)" -e HOME=/tmp -e EINVOICE_TOOLS=/tools \
  -v ~/.cache/einvoice-validators:/tools -v "$PWD":/w -w /w eclipse-temurin:21-jdk \
  scripts/einvoice-validate.sh out/einvoice out/reports
```

**Bumping a validator** (by hand, there is no Dependabot for release assets): look at the releases
of the three repositories above. In `scripts/einvoice-validate.sh` change the version
(`KOSIT_VERSION`, `XR_CONF_VERSION` plus `XR_CONF_FILE` if the XRechnung version in the file name
changed, `MUSTANG_VERSION`) and its checksum. Take the checksum from the release asset digest,
`gh api repos/ZUGFeRD/mustangproject/releases/tags/core-2.28.0 --jq '.assets[] | .name + " " + .digest'`
(the same for `itplr-kosit/validator`, tag `v1.x.y`, and
`itplr-kosit/validator-configuration-xrechnung`, tag `vYYYY-MM-DD`), and confirm it with
`sha256sum` on a downloaded copy. The cache key follows the versions, so the next run downloads the
new jar. Check the job summary for new warnings and update the table above.

## Open questions for the Steuerberater

1. BT-29: repeating the Steuernummer as "seller identifier" satisfies BR-CO-26. Is that fine, or
   should the business get a USt-IdNr from the BZSt and use it as BT-31?
2. Stornorechnung as type 384 with negative amounts and a reference to the original: agreed? If
   the original was sent as an e-invoice, must the Stornorechnung also be one (BMF 15.10.2026
   Rn. 20–21 speaks of mandatory e-invoices)? The plan is to make it one whenever the original was.
3. The XML carries the BT-120 text from the XRechnung spec ("Kein Ausweis von Umsatzsteuer, da
   Kleinunternehmer gemäß § 19 UStG") and the printed § 34a note as BT-22. Is the slightly
   different wording between the PDF and the XML acceptable, or should BT-120 repeat the printed
   sentence?
4. ~~For a hybrid the XML is the invoice. Is archiving the hybrid PDF enough?~~ Settled in step 2
   by keeping both (see "Archive"); only a confirmation is needed.
5. Does offering e-invoices change anything in the Verfahrensdokumentation beyond describing the
   format and the validation?
6. A Leitweg-ID without Feinadressierung whose check digits do not match is accepted after an
   explicit confirmation (see step 2). Is that acceptable, or should the user ask the buyer first?

## Build steps

Weights sum to 100. The turn counts are rough estimates for one agent each.

1. **XML builder and data (40, about 120 turns). Done.** `src/invoices/einvoice_out.py` (stdlib
   only) builds the CII from an invoice, the sender and `Options`, and rebuilds it byte for byte
   from a record's `payload_json` (`from_payload`). `Sender` has `country` (default DE), `phone` and
   `vat_id`, optional and checked when `sender.toml` is loaded; the IBAN is now upper-cased and
   checked with ISO 13616 MOD 97 there too.
   The form has the opt-in checkbox, the buyer country, a free **"Bestellnummer / Referenz des
   Kunden"** (BT-13, `BuyerOrderReferencedDocument`; never checked beyond length and control
   characters, never makes an XRechnung) and, under "XRechnung", the **Leitweg-ID** (BT-10) and the
   buyer e-mail (BT-49). A Leitweg-ID is normalised (spaces removed, upper case) and must match
   `Grob(-Fein)-Prüfziffer`, with or without Feinadressierung, with correct check digits (ISO 7064
   MOD 97-10, over Grob- and Feinadressierung). The spike's sample `04011000-12345-34` is invalid,
   `04011000-12345-03` is valid. A Leitweg-ID makes the invoice an XRechnung, which then also needs
   the buyer e-mail and the sender phone. BT-13 rather than BT-10 for the order number: BT-10 is
   the Leitweg-ID in XRechnung, and keeping one meaning per field avoids an order number ending up
   where a public buyer's routing expects its Leitweg-ID.
   A buyer postcode is required for XRechnung (BR-DE-9) and for German buyers; elsewhere EN 16931
   leaves it optional, and the first word of "PLZ und Ort" counts as postcode if it contains a
   digit (`1010 Wien`, `L-1234 Luxembourg`, but not `Dublin 2`).
   With a service period BT-72 is its last day besides BG-14, so the delivery element is never
   empty (PEPPOL-EN16931-R008). BT-20 uses the words of the PDF ("14 Tage netto, fällig bis …";
   0 days: "Sofort fällig, ohne Abzug, am …"; Stornorechnung: the PDF's refund or "gegenstandslos"
   note).
   Control characters: every text field of the form (`archive._clean`, also the Storno reason)
   turns vertical tab and form feed (Word's soft line break) into line breaks and refuses the
   other characters XML 1.0 cannot carry, so none reaches the immutable `payload_json`; `build()`
   refuses them as a backstop.
   The options, including the service period as dates and the BT-120 text, are stored in
   `payload_json["einvoice"]`; migration 15 adds `invoices.einvoice` ('', `en16931`,
   `xrechnung`) and recreates `invoices_immutable` with it. A Stornorechnung of an e-invoice takes
   over its profile and buyer data (type 384 with BG-3, and `refund`). Golden XML in
   `tests/fixtures/einvoice_out/`; regenerate with `INVOICES_UPDATE_GOLDEN=1`.
   **Switched off** (`ISSUING_ENABLED = False`): the form section is hidden, and the form parser,
   `issue_invoice` and `cancel_invoice` refuse an e-invoice. The `einvoice` column is immutable, so
   no row may claim an e-invoice before its XML is archived. Step 2 switches it on. **No "XML
   herunterladen" yet:** an XML rebuilt on request is not an archived document; for an XRechnung
   buyer the XML is the invoice, so the download comes with archiving in step 2.
   Validated locally (KoSIT 1.6.3 with configuration 2026-08-31, Mustang 2.27.0) on all golden
   files: KoSIT accepts the XRechnung files, Mustang finds all valid without warnings.
   **For step 2:** the archived XML is the record. Verification, the download and the export must
   use the archived bytes (and their SHA-256), never a rebuild through `from_payload`; a rebuild is
   only a test that the builder still agrees. The Leitweg-ID and the order number are in the XML
   only; step 2 should decide whether the PDF prints them too, so both representations carry the
   same references.
2. **Hybrid PDF, archive and Storno (35, about 140 turns). Done.** `python3-pikepdf` in the
   Dockerfile runtime stage (the test stage inherits it) and pyproject; `sRGB.icc` vendored in
   `src/invoices/icc/` with its CC0 note. `src/invoices/pdfa.py` (`make_hybrid`, `attached_xml`)
   post-processes the reportlab PDF: XMP (PDF/A-3b, Factur-X fields and extension schema, values
   taken from the Info dictionary), sRGB output intent, the XML with `/AFRelationship
   /Alternative`, in `/Names/EmbeddedFiles` and `/AF`; saved with `deterministic_id` and without
   object streams, so the same input gives the same bytes. No global state is touched (gunicorn
   threads). Plain PDFs are unchanged; the pinned hashes in `tests/test_pdf.py` still pass.
   The PDF prints the Leitweg-ID and the order number as extra rows in the meta block (only when
   present, so plain PDFs keep their bytes); a long value shrinks to 6 pt and is otherwise refused
   with `LayoutOverflowError`, so both halves of the hybrid carry the same references.
   Migration 16 adds `invoices.xml_path`, `xml_sha256`, `xml_size` with CHECKs (an XML exactly when
   `einvoice` is set), a unique index and the columns in `invoices_immutable`. `archive._record`
   writes the PDF and the XML write-once in one transaction and removes both files on failure.
   The XML is built from the recorded payload (`from_payload` after a JSON round trip), so it
   equals what a later rebuild gives. A Stornorechnung of an e-invoice is an e-invoice of the same
   profile (384 + BG-3), archived the same way. `invoices verify`, the backup (hash check,
   `archive/**.xml` in tar and manifest), `restore-test` and the Z3 export (file, CSV columns,
   README, `index.xml`) include the XML and always use the archived bytes. New route
   `/invoices/<id>/xml` for the owner and the auditor (in `AUDITOR_ENDPOINTS`, year scope applies,
   404 for plain invoices); the detail page shows both files with hashes.
   **Leitweg-ID check digits:** KoSIT "Leitweg-ID Format-Spezifikation" 2.0.2 (28.07.2021,
   xeinkauf.de), section 2.4: ISO/IEC 7064 MOD 97-10 over Grob- and Feinadressierung without
   hyphens, letters A=10 … Z=35. The implementation matches every three-part real example found
   (e.g. Freiburg, Munich, Saarburg-Kell, and an NRW list of 3053 IDs, 0 mismatches). The spec has
   no two-part example and none was found in the wild, so for a two-part ID a mismatch is a
   warning the user can confirm ("Leitweg-ID trotzdem verwenden"); the confirmation is noted in
   the `created` event. A three-part mismatch stays refused. Typographic hyphens (U+2010 to U+2014,
   U+2212, as in some published lists) are read as `-`.
   **Switching it off again** (`ISSUING_ENABLED = False`, e.g. after a bug in the XML) also
   blocks the Stornorechnung of an existing e-invoice, on purpose: it must be an e-invoice too
   (question 2), and a plain Storno of an e-invoice would be the wrong document. The refusal says
   so; the remedy is to fix the bug and switch issuing back on, then cancel. A wrong e-invoice that
   was not yet sent can still be cancelled without a document ("nicht versandt").
   **Review fixes:** a failed write (e.g. `fsync`) removes its partial file, so a retry works; files
   left by a crash between writing and commit, which no row refers to, are moved to
   `archive/.orphans/` and logged (`archive_orphan`, Verfahrensdokumentation 4.5); any pikepdf or
   qpdf failure becomes a form message; the order reference is limited to 70 characters and
   measured with the PDF font when the form is parsed (the longest valid Leitweg-ID always fits),
   so the renderer's `LayoutOverflowError` is only a backstop; `invoices verify` also compares the
   XML embedded in the archived PDF with the archived XML.
   **Known gap:** with 0 payment days the PDF prints "0 Tage netto" while BT-20 says "Sofort fällig";
   changing the PDF text would change the bytes of plain PDFs, so it is left for a separate change.
3. **CI validation (25, about 60 turns). Done.** `scripts/einvoice-samples.py` issues the samples
   through the real code paths, `scripts/einvoice-validate.sh` runs the checksummed and cached
   validators, `.github/workflows/einvoice.yml` runs both (see "Validation", "In CI"). Not done:
   running it from `deploy-check.sh`.

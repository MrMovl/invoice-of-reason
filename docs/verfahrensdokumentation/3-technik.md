# 3. Technische Systemdokumentation

Quellcode: `src/invoices/`. Datenbankschema: `src/invoices/db.py` (Grundschema `SCHEMA` plus
nummerierte Migrationen `MIGRATIONS`).

## 3.1 Komponenten

| Modul | Aufgabe |
|---|---|
| `web.py`, `templates/` | Weboberfläche, Formulare, Anzeige |
| `auth.py` | Anmeldung, CSRF-Schutz, Sperre nach Fehlversuchen, Konto und Rolle |
| `loginlog.py` | Anmeldeprotokoll mit Obergrenze für wiederholte Fehlversuche (`login_events`) |
| `archive.py` | Rechnungen: Nummernkreis, Erstellen, Status, Notizen, Prüfsummen |
| `quotes.py` | Angebote: eigener Nummernkreis, Erstellen, Status, Notizen, Prüfsummen |
| `pdf.py` | Erzeugung des Rechnungs-PDF, auch für Stornorechnungen und Angebote |
| `einvoice_out.py`, `pdfa.py`, `icc/` | Ausgehende E-Rechnung: XML (CII nach EN 16931 / XRechnung) und hybride PDF/A-3b mit eingebetteter XML und sRGB-Profil (3.6) |
| `expenses.py` | Belege: Hochladen, Prüfen, Änderungsprotokoll, Summen |
| `extract.py`, `einvoice.py` | Wertevorschläge aus PDF-Text, XRechnung/UBL/CII und ZUGFeRD |
| `db.py`, `chain.py` | Schema, Migrationen, Protokolle, Hash-Kette und deren Prüfung |
| `system.py` | Programmversion, Konfigurationshistorie, Kontrollprotokoll |
| `backup.py` | Datensicherung, Prüfung, Wiederherstellung, Wiederherstellungstest |
| `export.py` | Datenexport (Z3) |
| `euer.py`, `euer_zeilen.toml` | Zahlen eines Jahres nach den Zeilen der Anlage EÜR (3.8) |
| `turnover.py` | Überwachung der Umsatzgrenzen der Kleinunternehmerregelung (§ 19 UStG) |
| `invoice_import.py` | Import vor dem Programm erstellter Rechnungen (nur Kommandozeile) |
| `cli.py` | Kommandozeile: `verify`, `backup`, `verify-backup`, `restore-test`, `restore`, `export`, `import-invoice` |

## 3.2 Datenmodell

Alle Zeitstempel (`created_at`, `updated_at`, `at`) sind UTC im Format ISO 8601
(`2026-09-17T08:30:00+00:00`). Datumsfelder sind `JJJJ-MM-TT`. Beträge sind ganze Cent
(`amount_cents`, 70000 = 700,00 €); als Kleinunternehmer ohne Umsatzsteuer sind es Endbeträge.

### invoices – Ausgangsrechnungen (ein Datensatz je Rechnung)

| Feld | Bedeutung | änderbar |
|---|---|---|
| `id` | interne laufende Nummer | nein |
| `kind` | leer = Ausgangsrechnung, `cancellation` = Stornorechnung (2.3) | nein |
| `cancels_invoice_id` | bei einer Stornorechnung die `id` der stornierten Rechnung, sonst leer; genau eine Stornorechnung je Rechnung (eindeutiger Index) | nein |
| `from_quote_id` | bei einer Rechnung aus einem angenommenen Angebot (2.12) die `id` des Angebots in `quotes`, sonst leer. Nur bei Ausgangsrechnungen, nur auf ein angenommenes Angebot und nur für denselben Kunden (Trigger `invoices_quote_reference`, Kunde im Programm geprüft). Je Angebot höchstens eine nicht stornierte Rechnung: eine neue oder wieder geöffnete nur, wenn alle anderen storniert sind (Trigger `invoices_quote_single`, `invoices_quote_single_reopen`); das Angebot bleibt solange `accepted` (Trigger `quotes_invoiced_stay_accepted`) | nein |
| `einvoice` | leer = keine E-Rechnung; `en16931` = E-Rechnung nach ZUGFeRD/Factur-X (Profil EN 16931), `xrechnung` = XRechnung. Beim Erstellen gesetzt, zusammen mit den Daten der E-Rechnung (Land, Leitweg-ID, Bestellnummer, E-Mail des Kunden, Leistungszeitraum) in `payload_json` unter `einvoice`. Nur zusammen mit `xml_path` (CHECK): keine E-Rechnung ohne archivierte XML (docs/EINVOICE-ISSUE.md) | nein |
| `xml_path` | bei einer E-Rechnung der Pfad der archivierten XML unter `data/archive/`, neben der PDF (gleicher Name, Endung `.xml`), sonst leer; eindeutig | nein |
| `xml_sha256`, `xml_size` | Prüfsumme und Größe der XML, nur bei einer E-Rechnung | nein |
| `number` | Rechnungsnummer, eindeutig, Schema `JJJJ-NNN` | nein |
| `issue_date` | Rechnungsdatum | nein |
| `service_date` | Leistungsdatum/-zeitraum wie gedruckt (`16.09.2026` oder `01.09.2026 bis 15.09.2026`) | nein |
| `due_date` | Fälligkeit | nein |
| `customer_name`, `customer_street`, `customer_city` | Kunde wie auf der Rechnung | nein |
| `title`, `description` | Leistung. Bei mehreren Positionen: `title` die Titel der Positionen, durch `; ` getrennt und auf 200 Zeichen gekürzt, `description` die nummerierte Liste der Positionen mit ihren Beträgen. Die Positionen selbst stehen unverändert in `payload_json` und auf der PDF | nein |
| `amount_cents` | Rechnungsbetrag in Cent; bei einer Stornorechnung negativ (Betrag der stornierten Rechnung) | nein |
| `status` | Ausgangsrechnung: `open` offen, `paid` bezahlt, `cancelled` storniert. Stornorechnung: Stand der Erstattung, `cancelled` = keine Erstattung (Rechnung war unbezahlt), `open` = Erstattung offen, `paid` = erstattet | ja, protokolliert |
| `paid_date` | Zahlungseingang; bei einer Stornorechnung der Tag der Erstattung. Eine durch Stornorechnung stornierte Rechnung behält ihren Zahlungseingang | ja, protokolliert |
| `payment_method` | `bank` Überweisung/Karte, `cash` bar, leer = nicht erfasst (vor Einführung des Feldes) | ja, protokolliert |
| `notes` | interne Notiz | ja, protokolliert |
| `source` | `generated` im Programm erstellt, `imported` vor Einführung des Programms erstellt, Original-PDF unverändert übernommen (Teil 2.9) | nein |
| `pdf_path` | Pfad unter `data/archive/` | nein |
| `pdf_sha256`, `pdf_size` | Prüfsumme und Größe der PDF | nein |
| `payload_json` | erstellt: vollständige Eingabedaten einschließlich aller Rechnungspositionen (`invoice.items`: je Position Titel, Beschreibung und Betrag) und des Gesamtbetrags (`invoice.amount`), Absenderdaten (Name, Anschrift, Steuernummer, Bankverbindung) und die fest gedruckten Texte (`texts.small_business_note`, ab 18.09.2026) zum Erstellungszeitpunkt; importiert: Grund, ursprünglicher Dateiname, bestätigte Hinweise, Programmversion (Absenderdaten stehen nur in der Original-PDF) | nein |
| `retain_until` | Frühestes Ende der Aufbewahrung (31.12. des Rechnungsjahres + eingestellte Jahre), Mindestfrist (3.6) | nein |
| `created_at`, `updated_at` | Erfassung, letzte Änderung | `updated_at` ja |

### quotes – Angebote (ein Datensatz je Angebot)

Angebote stehen bewusst in einer eigenen Tabelle und nicht als weitere Art in `invoices`: Ein
Angebot ist kein Buchungsbeleg (es entsteht weder eine Forderung noch ein Zahlungseingang), hat
einen eigenen Nummernkreis und eine eigene Bedeutung. Eine eigene Tabelle hält jede Summe und jede
Prüfung über `invoices` (Einnahmen-Überschuss-Übersicht, Umsatzgrenze nach § 19 UStG,
Nummernkreis und Lückenanalyse der Rechnungen) schon durch ihren Aufbau frei von Angeboten; bei
einer weiteren Art in `invoices` müsste jede dieser Abfragen sie ausdrücklich ausschließen.

| Feld | Bedeutung | änderbar |
|---|---|---|
| `id` | interne laufende Nummer | nein |
| `number` | Angebotsnummer, eindeutig, eigener Nummernkreis `A-JJJJ-NNN`; nie gleich einer Rechnungsnummer | nein |
| `issue_date` | Angebotsdatum | nein |
| `service_date` | Leistungsdatum/-zeitraum wie gedruckt | nein |
| `valid_until` | „Angebot gültig bis“ | nein |
| `customer_name`, `customer_street`, `customer_city` | Kunde wie auf dem Angebot | nein |
| `title`, `description` | Leistung, gebildet wie bei `invoices`; die Positionen stehen in `payload_json` | nein |
| `amount_cents` | Angebotssumme in Cent (größer 0) | nein |
| `status` | `open` offen, `accepted` angenommen, `rejected` abgelehnt, `expired` abgelaufen. Nach Ablauf von `valid_until` wird ein offenes Angebot nur als abgelaufen angezeigt; der Status ändert sich nie von selbst | ja, protokolliert |
| `notes` | interne Notiz | ja, protokolliert |
| `pdf_path` | Pfad unter `data/archive/`: `angebote/<Jahr>/Angebot_<Nummer>_<Kunde>.pdf` | nein |
| `pdf_sha256`, `pdf_size` | Prüfsumme und Größe der PDF | nein |
| `payload_json` | vollständige Eingabedaten (`quote`: Felder, `valid_until`, Positionen `items`, Summe `amount`), Absenderdaten und die gedruckten Texte (`texts.small_business_note`, `texts.closing`) zum Erstellungszeitpunkt | nein |
| `retain_until` | Frühestes Ende der Aufbewahrung (31.12. des Angebotsjahres + eingestellte Jahre), Mindestfrist (3.6) | nein |
| `created_at`, `updated_at` | Erfassung, letzte Änderung | `updated_at` ja |

Ein Trigger verhindert das Löschen, ein weiterer jede Änderung der mit „nein“ markierten Felder.

### expenses – Eingangsbelege (ein Datensatz je hochgeladener Datei)

| Feld | Bedeutung | änderbar |
|---|---|---|
| `id` | Belegnummer, fortlaufend | nein |
| `vendor` | Lieferant | ja, protokolliert |
| `invoice_number` | Rechnungsnummer des Lieferanten | ja, protokolliert |
| `expense_date` | Rechnungs-/Belegdatum | ja, protokolliert |
| `amount_cents` | Betrag brutto in Cent | ja, protokolliert |
| `category` | Kategorie (sachliche Zuordnung) | ja, protokolliert |
| `status` | `paid` bezahlt, `open` offen, `void` verworfen (nur über „Verwerfen“ mit Grund, Anwender 2.7) | ja, protokolliert |
| `paid_date` | Zahlungsdatum; leer = Rechnungsdatum; bleibt beim Verwerfen erhalten | ja, protokolliert |
| `payment_method` | `bank`, `cash`, `private` privat bezahlt (Einlage), leer = nicht erfasst | ja, protokolliert |
| `notes` | Notiz; Gründe für Verwerfen und Aufheben werden mit Datum angehängt | ja, protokolliert |
| `reviewed` | 1 = Werte manuell geprüft | wird beim ersten Speichern 1 |
| `doc_path` | Pfad unter `data/expenses/`: `<Upload-Jahr>/<JJJJMMTT>_<Dateiname>_<8 Zeichen Prüfsumme>.<Typ>` | nein |
| `doc_sha256`, `doc_size` | Prüfsumme (eindeutig, verhindert Doppelerfassung) und Größe | nein |
| `doc_type` | `pdf`, `jpg`, `png`, `xml` | nein |
| `original_filename` | Dateiname beim Hochladen | nein |
| `doc_text` | Textebene der PDF bzw. lesbare Fassung der E-Rechnung, für die Suche | nein |
| `treatment` | `asset` = Anlagegut, wird abgeschrieben und zählt nicht zu den sofort abziehbaren Ausgaben; leer = gewöhnliche Ausgabe (auch alle Belege vor Einführung des Feldes) | ja, protokolliert |
| `reverse_charge` | `13b` = Steuerschuldnerschaft des Leistungsempfängers (§ 13b UStG), leer = nein bzw. nicht markiert (auch alle Belege vor Einführung des Feldes) | ja, protokolliert |
| `suggestion_json` | beim Hochladen gelesene Werte und deren Quelle (`xml`, `zugferd`, `text`, `none`); ggf. `reverse_charge_hint` mit dem Grund für einen § 13b-Hinweis (2.5) | nein |
| `retain_until` | Frühestes Ende der Aufbewahrung (31.12. des Upload-Jahres + eingestellte Jahre), Mindestfrist (3.6) | nein |
| `created_at`, `updated_at` | Erfassung (Hochladen), letzte Änderung | `updated_at` ja |

### events, expense_events, quote_events – Verlauf je Rechnung, Beleg bzw. Angebot

| Feld | Bedeutung |
|---|---|
| `id` | laufende Nummer, lückenlos |
| `invoice_id` / `expense_id` / `quote_id` | Verweis auf `invoices.id` / `expenses.id` / `quotes.id` |
| `at` | Zeitpunkt (UTC) |
| `action` | Art, siehe unten |
| `detail` | Inhalt; bei Änderungen `Feld: alt → neu`, mehrere durch `; ` getrennt; Texte in „…“, leer als `–` |
| `hash` | Glied der Hash-Kette (3.4) |
| `state_hash` | Hash des Datensatzes nach dieser Änderung (3.4) |

Aktionen `events`: `created` erstellt (Detail: `sha256=<PDF-Prüfsumme>`, bei einer E-Rechnung
auch `xml_sha256=<XML-Prüfsumme>`, ggf. Grund für abweichende Nummer, bei einer bewusst übernommenen
Leitweg-ID ohne passende Prüfziffer dieser Hinweis; bei einer Stornorechnung Verweis auf die stornierte Rechnung und Grund; bei einer Rechnung
aus einem Angebot „Aus Angebot <Nummer>“, bei abweichender Summe mit Angebots- und Rechnungssumme,
bei abweichender Anschrift mit beiden Anschriften), `imported` übernommen (Detail: Prüfsumme, Grund, Originaldatei, ggf. Abweichung vom
Nummernkreis und bestätigte Hinweise), `status:open`, `status:paid`, `status:cancelled` Statusänderung,
`notes` Notiz geändert, `sealed` Zustand beim Einführen der Hash-Kette festgehalten. Beim Storno
mit Dokument nennt der Eintrag `status:cancelled` der Rechnung die Nummer der Stornorechnung; auf
der Stornorechnung heißt der Statuswechsel „Erstattung: … → …“.

Aktionen `expense_events`: `uploaded` hochgeladen (`sha256=…`), `reviewed` erstmals geprüft und
gespeichert, `updated` später geändert, `voided` verworfen und `unvoided` Verwerfen aufgehoben
(jeweils Statuswechsel und Grund, Anwender 2.7), `sealed` wie oben. Verwerfungen vor Einführung
von `voided` stehen als `reviewed` bzw. `updated` mit „Status: … → Verworfen“.

Aktionen `quote_events`: `created` erstellt (Detail: `sha256=<PDF-Prüfsumme>`, ggf. Grund für
abweichende Nummer), `status:open`, `status:accepted`, `status:rejected`, `status:expired`
Statuswechsel („Status: alt → neu“, ggf. „Grund: …“; wer einen bereits entschiedenen Status
ändert, muss einen Grund angeben), `notes` Notiz geändert, `invoiced` in eine Rechnung
übernommen (Detail: `Rechnung <Nummer>`; im selben Datenbankvorgang wie die Rechnung geschrieben).

### external_receipts – außerhalb erfasste Umsätze (nur anfügbar)

| Feld | Bedeutung |
|---|---|
| `id` | laufende Nummer, lückenlos |
| `received_on` | Tag des Zahlungseingangs |
| `amount_cents` | vereinnahmter Betrag in Cent; negativ bei einer Korrektur (Gegenbuchung) |
| `source` | Herkunft (Tätigkeit, Plattform, Abnehmer) |
| `note` | Notiz; bei einer Korrektur Pflicht |
| `created_at` | Zeitpunkt der Erfassung (UTC) |
| `hash` | Glied der Hash-Kette (3.4) |

Nur für die Umsatzgrenzen des § 19 UStG (2.10); nicht Teil der Einnahmen-Überschuss-Rechnung.

### locked_years – Jahressperre nach Abgabe der EÜR (nur anfügbar)

| Feld | Bedeutung |
|---|---|
| `id` | laufende Nummer, lückenlos |
| `year` | Geschäftsjahr `JJJJ` |
| `action` | `lock` = abgeschlossen, `unlock` = wieder geöffnet |
| `reason` | Grund, Pflicht (ein Check verbietet leeren Text) |
| `filed_on` | Tag der Abgabe der EÜR, optional, nur bei `lock` |
| `at` | Zeitpunkt (UTC) |
| `hash` | Glied der Hash-Kette (3.4) |

Ein Jahr ist gesperrt, solange sein neuester Eintrag `lock` ist. Abschließen und Wiederöffnen
wechseln sich je Jahr ab (Trigger `locked_years_alternate`); Änderungen und Löschungen verbieten
Anfüge-Trigger. Jeder Schritt steht zusätzlich als `year_locked` bzw. `year_unlocked` im
Systemprotokoll. Bedienung und Wirkung: Teil 2.13.

### login_events – Anmeldeprotokoll (nur anfügbar)

| Feld | Bedeutung |
|---|---|
| `id` | laufende Nummer, lückenlos |
| `at` | Zeitpunkt (UTC); bei einem Sammeleintrag der letzte zusammengefasste Versuch |
| `first_at` | nur bei einem Sammeleintrag: der erste zusammengefasste Versuch (UTC) |
| `event` | `login_ok` Anmeldung, `login_failed` Fehlversuch (oder richtiges Passwort eines widerrufenen oder abgelaufenen Prüferzugangs, mit Grund in `detail`), `login_locked` Versuch während der Sperre nach 5 Fehlversuchen (Passwort wird nicht geprüft), `logout` Abmeldung, `session_expired` Anfrage mit abgelaufener Sitzung, `session_rejected` Anfrage mit ungültig signiertem Sitzungs-Cookie, `session_ended` Sitzung eines Prüferzugangs beendet, weil er inzwischen widerrufen oder abgelaufen ist |
| `account` | Name des Kontos, nur wenn es ein bekanntes Konto ist (Unternehmer oder ein Prüferzugang in `auditor_accounts`, gleich in welchem Stand); sonst leer |
| `role` | Rolle des Kontos: `owner` (Unternehmer) oder `auditor` (nur lesender Prüferzugang, Z1) |
| `ip` | Netz der IP-Adresse des Clients, gekürzt: IPv4 auf /24 (`192.0.2.0/24`), IPv6 auf /48 |
| `user_agent` | Kennung des Browsers, höchstens 120 Zeichen, ohne Steuerzeichen |
| `count` | Anzahl der Versuche, für die der Eintrag steht (1 oder mehr bei einem Sammeleintrag) |
| `detail` | `unbekannter Benutzername`, `Sammeleintrag`, `Sammeleintrag über alle Adressen (Obergrenze je Stunde erreicht)`, bei einem Prüferzugang `Prüferzugang widerrufen` oder `Prüferzugang abgelaufen` |
| `hash` | Glied der Hash-Kette (3.4) |

Kein Buchungsbeleg und keine Aufzeichnung der Buchführung, sondern Nachweis des Zugriffsschutzes
(Rz. 103, Teil 4.2) und Teil des internen Kontrollsystems (Teil 5). Anzeige: Seite
„Anmeldeprotokoll“ (Link auf der Backups-Seite).

**Was nie gespeichert wird.** Kein Passwort und kein Teil davon, auch nicht bei einem Fehlversuch.
Ein Benutzername wird nur gespeichert, wenn er zu einem bekannten Konto gehört: Ein falsch
eingegebener Name kann ein versehentlich ins falsche Feld getipptes Passwort sein, und Eingaben
Fremder gehören nicht in eine unveränderbare Tabelle. Unbekannte Namen erscheinen nur als Hinweis
`unbekannter Benutzername`.

**Ein Schreibfehler verhindert keine Anmeldung.** Einträge werden über eine eigene, kurze
Datenbankverbindung geschrieben, die höchstens 2 Sekunden auf die Schreibsperre eines anderen
Schreibvorgangs wartet (eine andere Anfrage, eine Migration, die Kommandozeile; Sicherungen lesen
nur und sperren nicht). Die programminterne Sperre für die Zähler wird dabei nicht gehalten, so
dass gleichzeitige Anfragen nicht nacheinander warten: Jede Anmeldung wartet höchstens diese
2 Sekunden. Schlägt das Schreiben fehl, steht `login log write failed: …` im Journal (stderr), die
Anmeldung läuft weiter, und die Einträge bleiben im Speicher und werden mit dem nächsten Eintrag
geschrieben, mit ihrem ursprünglichen Zeitpunkt (ihre `id` ist dann höher als die später
eingetretener Ereignisse). Verloren gehen sie nur bei einem Neustart des Programms, solange sie
noch nicht geschrieben sind, oder wenn mehr als 200 Einträge warten, weil die Datenbank länger
nicht beschreibbar ist; dann werden die ältesten verworfen und `login log dropped …` steht im
Journal.

**Obergrenze bei wiederholten Fehlversuchen.** Damit ein Angriff mit vielen Versuchen die Datenbank
nicht unbegrenzt wachsen lässt, gilt für Fehlversuche, Versuche während der Sperre und abgewiesene
Sitzungen (jeweils getrennt):

1. Der erste Versuch eines Clients (IP-Adresse) wird sofort eingetragen. Weitere Versuche desselben
   Clients innerhalb von 60 Sekunden werden im Speicher gezählt und danach als **ein
   Sammeleintrag** mit `count`, `first_at` und `at` geschrieben. Da Einträge nicht geändert werden
   können, ist der Zähler ein eigener, zweiter Eintrag.
2. Hat das Programm in der letzten Stunde bereits 60 solcher Einträge geschrieben (gezählt im
   Speicher seit dem Start; verteilter Angriff von vielen Adressen), teilen sich neue Versuche aller Clients einen Sammeleintrag je Ereignis und
   Stunde, ohne Netz.
3. Geschrieben wird ein Sammeleintrag beim nächsten Ereignis nach Ablauf seines Zeitfensters, bei
   jeder Anmeldung und Abmeldung und beim Öffnen des Anmeldeprotokolls.

Ein ununterbrochener Angriff erzeugt damit rund 60 Einträge je Stunde, höchstens etwa 1.500 am
Tag (einige hundert Kilobyte); kein Versuch geht verloren, er wird nur zusammengefasst. Ausnahme: Zählerstände, die beim Neustart des
Programms noch im Speicher sind, gehen verloren; jeder einzelne Fehlversuch steht ohnehin mit
voller IP-Adresse im Journal (`login failed ip=…`, 4.1), das fail2ban auswertet. Die Sperre nach
5 Fehlversuchen je Client (4.2) und fail2ban begrenzen die Versuche zusätzlich.

**Sitzungsende.** Eine abgelaufene Sitzung ist nur erkennbar, wenn der Browser das Cookie noch
sendet; meist verwirft er es selbst nach 12 Stunden, dann entsteht kein Eintrag. Ein Cookie mit
falscher Signatur (gefälscht oder mit einem alten Schlüssel signiert) ergibt `session_rejected`.
Das Cookie wird danach verworfen, so dass derselbe Vorgang einmal protokolliert wird.

**IP-Adressen und Datenschutz.** IP-Adressen sind personenbezogene Daten (Art. 4 Nr. 1 DSGVO),
betroffen sind der Unternehmer selbst und Fremde, die sich anzumelden versuchen. Das Programm löscht
nichts, auch nicht im Anmeldeprotokoll. Deshalb wird von Anfang an nur so viel gespeichert, wie
der Zweck braucht (Datenminimierung, Art. 5 Abs. 1 Buchst. c DSGVO): das Netz statt der Adresse.
Es reicht, um eigene Anmeldungen (eigener Anschluss, Mobilfunk) von fremden zu unterscheiden und
einen Angriff zu erkennen, bestimmt aber meist keinen einzelnen Anschluss. Die volle Adresse eines
Fehlversuchs steht nur im Journal des Servers, das fail2ban braucht; dort gilt die Aufbewahrung
des Journals (Teil 6), nicht die des Programms. Erfolgreiche Anmeldungen stehen mit voller Adresse
nirgends im Programm. Rechtsgrundlage: berechtigtes Interesse an der Sicherheit des Systems und am
Nachweis des Zugriffsschutzes (Art. 6 Abs. 1 Buchst. f DSGVO). Ob die gekürzten Netze ohne
Löschfrist so bleiben dürfen, ist offen (GOBD.md, Frage 24).

**Kein Teil des Datenexports.** Das Anmeldeprotokoll dokumentiert den Zugriff auf das Programm,
keine Geschäftsvorfälle, und gehört deshalb nicht zum Datenzugriff nach Rz. 158 ff. Es wird bewusst
nicht exportiert (`export.NOT_EXPORTED`, Hinweis in `README.txt` des Exports), liegt aber als Teil
der Datenbank in jeder Sicherung, wird mit ihr geprüft und ist im Programm einsehbar.

### auditor_accounts, auditor_events – Prüferzugänge (Z1)

Nur lesende Zugänge für einen Prüfer bei einer Außenprüfung (Teil 2.15, Rz. 165). Kein
Buchungsbeleg und keine Aufzeichnung der Buchführung, sondern Teil des Zugriffsschutzes.

`auditor_accounts`, ein Datensatz je Zugang, wird einmal geschrieben und nie geändert oder
gelöscht (Trigger `auditor_accounts_no_update`, `auditor_accounts_no_delete`):

| Feld | Bedeutung |
|---|---|
| `id` | laufende Nummer |
| `username` | Benutzername, eindeutig, auch nach Widerruf nie wieder vergeben (3–32 Zeichen: Kleinbuchstaben, Ziffern, `.`, `_`, `-`); nie der Name des Unternehmers |
| `password_hash` | scrypt-Hash des vom Programm erzeugten Passworts (24 Zeichen, etwa 144 Bit), dasselbe Verfahren wie beim Passwort des Unternehmers; das Passwort selbst wird nirgends gespeichert |
| `valid_until` | letzter gültiger Tag (ISO-Datum), beim Anlegen höchstens 90 Tage im Voraus |
| `years` | Prüfungsjahre, durch Komma getrennt (`2024,2025`); leer für alle Jahre |
| `created_at` | Zeitpunkt des Anlegens (UTC) |

`auditor_events` ist der Verlauf, nur anfügbar, Teil der Hash-Kette (3.4), mit `state_hash` über den
Datensatz in `auditor_accounts` wie bei Rechnungen und Belegen. Eine stille Änderung von
Ablaufdatum, Jahren oder Hash fällt damit bei jeder Prüfung auf.

| `action` | Bedeutung, `detail` |
|---|---|
| `created` | angelegt; `gültig bis <Datum>, Jahre: <Jahre oder alle>` |
| `revoked` | vom Unternehmer widerrufen; Grund, falls angegeben |
| `expired` | abgelaufen; `abgelaufen, gültig bis <Datum>` |

Der Trigger `auditor_events_final` lässt je Zugang genau einen `created`-Eintrag als ersten zu und
danach höchstens einen `revoked` oder `expired`: Ein beendeter Zugang wird nicht wieder aktiv,
der Unternehmer legt dann einen neuen an. Der Stand eines Zugangs ergibt sich aus diesen
Einträgen und dem Datum: aktiv bis einschließlich `valid_until`, danach abgelaufen, auch bevor
der `expired`-Eintrag geschrieben ist. Geschrieben wird er beim ersten Bemerken: beim Start des
Programms, bei einem Anmeldeversuch oder einer Anfrage des Zugangs, auf der Seite
„Prüferzugänge“, bei `invoices auditors`, `auditor-revoke` und `invoices verify`. Sein Zeitpunkt ist
also der des Bemerkens; das tatsächliche Ende steht im `detail`.

Beide Tabellen sind nicht im Datenexport (`export.NOT_EXPORTED`, Begründung wie beim
Anmeldeprotokoll; außerdem enthalten sie Passwort-Hashes). Sie liegen in jeder Sicherung und werden
mit ihr geprüft.

### system_events – Systemprotokoll

| `action` | `detail` |
|---|---|
| `version` | Programmversion bei Inbetriebnahme: git-Commit und Commit-Datum, `-dirty` bei nicht eingechecktem Stand, `dev` bei Entwicklung |
| `schema_migration` | `<Nummer>: <Beschreibung>` der ausgeführten Schemaänderung |
| `config_changed` | vollständige neue Konfiguration als JSON: Aufbewahrungsjahre, Anzahl Sicherungen, Gründungsjahr (`founding_year`), Absenderdaten |
| `trigger_missing` | beim Start fehlende Schutz-Trigger (werden wiederhergestellt; der Eintrag bleibt als Hinweis auf einen Eingriff) |
| `year_locked` | `<Jahr> abgeschlossen` bzw. `erneut abgeschlossen`, Grund, ggf. Abgabedatum der EÜR |
| `year_unlocked` | `<Jahr> wieder geöffnet`, Grund |
| `archive_orphan` | Archivdateien ohne Rechnung (nach einem Abbruch zwischen Schreiben und Speichern) nach `archive/.orphans/` verschoben: alter Pfad, neuer Pfad, SHA-256 (Teil 4.5) |

### control_runs – Kontrollprotokoll

`at`, `kind` (`verify`, `backup`, `restore_test`, `export`), `ok` (1/0), `detail` (Ergebnis bzw.
Fehler), `app_version`, `hash`. Siehe Teil 5.

## 3.3 Unveränderbarkeit (Rz. 58, 107–111)

1. **Datenbank-Trigger** brechen jede Änderung der mit „nein“ markierten Felder, jedes Löschen von
   Rechnungen, Angeboten und Belegen und jede Änderung oder Löschung in den Protokolltabellen ab.
2. **Archivdateien** werden exklusiv neu angelegt (bestehende Dateien können nicht überschrieben
   werden), auf Datenträger geschrieben (fsync) und schreibgeschützt (0444). Datensatz und Datei
   werden gemeinsam gespeichert; scheitert eins, wird beides verworfen. Bei einer E-Rechnung
   gehören PDF und XML zu diesem einen Vorgang: beide Dateien oder keine.
3. **Prüfsummen:** SHA-256 jeder Datei steht unveränderbar im Datensatz und wird bei jeder Anzeige,
   jeder Sicherung und jeder Prüfung verglichen. Bei einer E-Rechnung gilt das für die PDF und die XML
   getrennt (`pdf_sha256`, `xml_sha256`); eine veränderte oder fehlende XML meldet die Prüfung als
   „E-Rechnung (XML): Prüfsumme stimmt nicht“ bzw. „XML fehlt“.
4. **Änderungsprotokoll:** Jede Änderung eines änderbaren Feldes erzeugt im selben
   Datenbankvorgang einen Verlaufseintrag mit altem und neuem Wert. Texte werden vollständig
   protokolliert.
5. **Stornorechnungen** sind eigene, unveränderbare Dokumente; sie ersetzen keine Rechnung,
   sondern verweisen auf sie. Rechnung und Stornorechnung werden in einem Datenbankvorgang
   gespeichert (beide Verlaufseinträge inbegriffen) oder gar nicht. Ein Trigger stellt sicher, dass
   eine Stornorechnung genau auf eine Ausgangsrechnung verweist und keine Stornorechnung storniert
   wird; ein eindeutiger Index lässt nur eine Stornorechnung je Rechnung zu. Fehlt beim Start ein
   Schutz-Trigger, wird er in seiner aktuellen Fassung wiederhergestellt und der Vorfall
   protokolliert.
6. **Keine Neuerzeugung:** Rechnungs-PDFs werden nie neu erzeugt. Änderungen der Absenderdaten
   wirken nur auf künftige Rechnungen; die Daten zum Erstellungszeitpunkt stehen in `payload_json`
   (Stammdatenhistorie, Rz. 59 Beispiel 4).
7. **Hash-Kette und Trigger-Prüfung** (3.4) erkennen Eingriffe unter Umgehung der Trigger.
8. **Jahressperre (EÜR abgegeben):** In einem abgeschlossenen Jahr (Tabelle `locked_years`) brechen Trigger
   jede Änderung ab, die seine Zahlen ändern würde. Die Regeln prüft `yearlock.py` vorher mit einer
   lesbaren Meldung; die Trigger sind die zweite Linie gegen Zugriffe an der Anwendung vorbei.
   Ein Jahr gilt als gesperrt, wenn der neueste Eintrag in `locked_years` für dieses Jahr `lock`
   ist; die Trigger lesen das bei jeder Prüfung frisch.

   | Trigger | bricht ab |
   |---|---|
   | `invoices_locked_year_insert` | neue Rechnung oder Stornorechnung mit Rechnungsdatum im gesperrten Jahr, oder mit Zahlungsdatum darin |
   | `invoices_locked_year_update` | Änderung von `status`, `paid_date` oder `payment_method`, wenn sich Zahlungsdatum, Zahlungsart oder die Frage ändert, ob die Zahlung zählt (Einnahme: Rechnung bezahlt oder storniert mit Zahlungsdatum; Erstattung: Stornorechnung bezahlt), und das alte oder neue Zahlungsdatum im gesperrten Jahr liegt |
   | `expenses_locked_year_insert` | neuer bezahlter Beleg mit Buchungsdatum (3.5) im gesperrten Jahr, neuer § 13b-Beleg mit § 13b-Datum (Rechnungsdatum, sonst Zahlung, sonst Hochladen) darin |
   | `expenses_locked_year_booking` | Änderung eines Buchungsfelds (alle Felder außer `notes`, `reviewed` und den Dokumentfeldern), wenn der Beleg vorher oder nachher bezahlt ist und im gesperrten Jahr gebucht wird; Verwerfen und Zurückholen eingeschlossen |
   | `expenses_locked_year_reverse_charge` | Änderung von § 13b-Quartal (Jahr und Quartal des § 13b-Datums), Betrag oder Zählen (§ 13b markiert und nicht verworfen) eines § 13b-Belegs, dessen altes oder neues § 13b-Datum im gesperrten Jahr liegt |
   | `external_receipts_locked_year` | neuer externer Umsatz mit Datum im gesperrten Jahr |

   Ein `UPDATE`, das einen Wert unverändert schreibt, wird nicht abgebrochen: Die Bedingungen
   vergleichen alten und neuen Wert. Notizen, das Prüfkennzeichen und offene Posten (Rechnung oder
   Beleg ohne Zahlung) berühren kein gesperrtes Jahr.

## 3.4 Hash-Kette (Rz. 110)

Wer Zugriff auf die Datenbankdatei hat, könnte Trigger entfernen. Deshalb gilt zusätzlich:

- **Kette:** In jeder Protokolltabelle (`events`, `expense_events`, `quote_events`,
  `system_events`, `control_runs`, `external_receipts`, `locked_years`, `login_events`,
  `auditor_events`) ist
  `hash = SHA-256(hash des Eintrags mit id−1 als Hex-Text, beim ersten Eintrag leer || kanonisch(Eintrag ohne hash))`.
- **Kanonische Form:** JSON-Objekt aller Spalten, Schlüssel sortiert, ohne Felder mit NULL oder
  leerem Text, ohne Leerzeichen zwischen Elementen, UTF-8 ohne Escape von Nicht-ASCII-Zeichen.
- **Zustand:** `state_hash` in `events`/`expense_events`/`quote_events`/`auditor_events` =
  SHA-256(kanonisch(Datensatz aus `invoices`/`expenses`/`quotes`/`auditor_accounts` nach der
  Änderung, ohne `updated_at`)).
- **Prüfung** (`invoices verify`, jede Sicherung, Backups-Seite, Export, Wiederherstellungstest):
  - lückenlose ids und korrekte Hashes in jeder Kette,
  - für jede Rechnung, jeden Beleg, jedes Angebot und jeden Prüferzugang stimmt der `state_hash` des letzten Verlaufseintrags mit dem
    aktuellen Datensatz überein (erkennt Änderungen ohne Protokoll),
  - alle Schutz-Trigger des aktuellen Schemastands sind vorhanden.
- **Anker:** Jede Sicherung speichert im Manifest den letzten Eintrag (id, hash) jeder Kette. Der
  Wiederherstellungstest prüft, dass die laufende Datenbank diese Einträge unverändert enthält.
  Damit wird auch das Entfernen der neuesten Einträge erkannt, sofern eine ältere Sicherung
  außerhalb des Servers liegt.
- **Einführung:** Beim Einführen der Hash-Kette (Migration) wurden bestehende Protokolleinträge
  ohne inhaltliche Änderung mit Hashes versehen und für jeden Datensatz ein `sealed`-Eintrag
  angelegt.
- **Schemaänderungen:** Neue Spalten erhalten NULL oder leeren Text als Vorgabe und lassen so alle
  Hashes gültig.

## 3.5 Belegfunktion und Verknüpfung (Rz. 64, 71, 122)

- Index eines Belegs: `expenses.id` (Belegnummer); einer Rechnung: `invoices.number`.
- Buchungsdaten und Beleg bilden einen Datensatz; die Datei ist über `doc_path`/`pdf_path` und
  Prüfsumme dauerhaft zugeordnet. Der Verlauf verweist über `expense_id`/`invoice_id`.
- Buchungsdatum im Sinne der Einnahmen-Überschuss-Rechnung ist das Zahlungsdatum (`paid_date`);
  bei Belegen ohne Zahlungsdatum das Rechnungsdatum, ohne beides der Tag des Hochladens.

## 3.6 Formate und Aufbewahrung (Rz. 113–144)

Maßgeblich sind die GoBD in der Fassung vom 14.07.2025.

- Ausgangsrechnungen: PDF mit Textebene, wie versandt (Ursprungsformat, Rz. 133). Nach Rz. 76 wäre
  bei einem Fakturierungsprogramm unter Voraussetzungen auch ein jederzeit erzeugbares, inhaltlich
  identisches Mehrstück zulässig; das Programm speichert dennoch das versandte PDF und erzeugt es
  nie neu.
- Eingangsbelege: im Empfangsformat, byteweise unverändert (Rz. 131). Keine Konvertierung, keine
  Bildbearbeitung, keine OCR.
- Ausgehende E-Rechnungen (2.1): Format UN/CEFACT CII D16B nach EN 16931, Profil ZUGFeRD 2.x /
  Factur-X 1.0 „EN 16931“ (Kennung `urn:cen.eu:en16931:2017`) oder XRechnung 3.0 (Kennung
  `urn:cen.eu:en16931:2017#compliant#urn:xeinkauf.de:kosit:xrechnung_3.0`). Die PDF ist PDF/A-3b mit
  eingebetteter XML (`/AFRelationship /Alternative`, wie es die ZUGFeRD-Spezifikation für
  Deutschland verlangt), XMP-Metadaten mit Factur-X-Erweiterungsschema und sRGB-Ausgabeprofil;
  erzeugt mit reportlab und nachbearbeitet mit pikepdf (qpdf), reproduzierbar (gleiche Eingabe,
  gleiche Bytes). Archiviert werden die hybride PDF (`pdf_path`) und die XML als eigene Datei
  (`xml_path`), beide mit SHA-256 im Datensatz, schreibgeschützt und in Prüfung, Sicherung,
  Wiederherstellungstest und Export enthalten. Die XML ist die Rechnung im Sinne der GoBD
  (Rz. 118 ff.); die eigene Datei macht sie ohne PDF-Werkzeug prüf- und auswertbar. Bei einer
  XRechnung ist sie das Dokument, das der Auftraggeber erhält; die PDF ist dann die lesbare
  Fassung mit derselben XML. Beide werden nie neu erzeugt. Ob die Erzeugung aus den Daten noch
  dieselben Bytes liefert, prüfen die Tests (`einvoice_out.from_payload`), nicht die Archivprüfung.
  Geprüft mit dem KoSIT-Validator 1.6.3 (XRechnung-Konfiguration 2026-08-31), Mustang 2.27.0 und
  veraPDF 1.30.4 (PDF/A-3b).
- Empfangene E-Rechnungen: XML-Dateien bleiben XML; ZUGFeRD-/Factur-X-PDFs werden vollständig mit der
  eingebetteten XML-Datei aufbewahrt. Nach Rz. 119 und 131 genügt bei E-Rechnungen die
  Aufbewahrung des strukturierten Teils; der menschenlesbare Teil einer hybriden Rechnung ist nur
  aufzubewahren, wenn er zusätzliche oder abweichende steuerlich bedeutsame Informationen enthält
  (z. B. Buchungsvermerke). Das Programm bewahrt immer die ganze empfangene Datei auf und deckt
  diesen Fall damit ab. Für strukturierte Daten ist inhaltliche, nicht bildliche Übereinstimmung
  gefordert (Rz. 118); die lesbare Anzeige wird bei jedem Aufruf aus dem Original erzeugt.
- Daten: SQLite-Datenbank. E-Rechnungen und die Tabellen sind strukturierte Dateien im Sinne von
  Rz. 127; maschinelle Auswertbarkeit über den Export (Teil 4.6), der auch die XML-Dateien enthält.
- Aufbewahrungsfrist: Seit 1.1.2025 (BEG IV) gelten für Buchungsbelege einschließlich Rechnungen
  8 Jahre (§ 147 Abs. 3 AO, § 14b UStG), für Bücher und Aufzeichnungen weiterhin 10 Jahre. Das
  Programm verwendet bewusst einheitlich 10 Jahre (`INVOICES_RETENTION_YEARS`): Die Datensätze
  sind die Aufzeichnungen zu den Belegen, Beleg und Aufzeichnung bleiben zusammen, Protokolle und
  Verfahrensdokumentation sind abgedeckt, und eine einheitliche Frist vermeidet Fehler bei der
  Einordnung. Die Frist beginnt mit dem Schluss des Kalenderjahres (§ 147 Abs. 4 AO).
- `retain_until` ist eine Mindestfrist, kein Löschdatum: Die Aufbewahrungsfrist läuft nicht ab,
  soweit und solange die Unterlagen für Steuern von Bedeutung sind, deren Festsetzungsfrist noch
  nicht abgelaufen ist (§ 147 Abs. 3 AO). Das Programm löscht nichts, auch nicht nach diesem
  Datum.
- Angebote: Ein versandtes Angebot ist ein abgesandter Handels- oder Geschäftsbrief (§ 147 Abs. 1
  Nr. 3 AO, 6 Jahre). Das Programm archiviert jedes Angebot bei der Erstellung wie eine Rechnung (PDF einmalig
  geschrieben, schreibgeschützt, Prüfsumme) und wendet dieselbe einheitliche Frist von 10 Jahren an:
  Sie deckt die 6 Jahre ab, ein angenommenes Angebot gehört zur späteren Rechnung, und eine
  einzige Regel vermeidet Fehler bei der Einordnung. Ein nie versandter Entwurf wäre nicht
  aufbewahrungspflichtig (Rz. 5); ihn trotzdem aufzubewahren schadet nicht.
- Kryptografie: Keine Verschlüsselung der Daten im Programm. Verschlüsselung der auswärtigen
  Sicherung siehe Teil 6 (Schlüssel für die gesamte Frist verfügbar halten, Rz. 134).

## 3.7 Schemaänderungen (Rz. 142)

Das Grundschema wird nie geändert. Jede Änderung ist eine neue, nummerierte Migration in
`db.MIGRATIONS`, läuft beim Start einmalig in einem Datenbankvorgang, prüft danach die
Fremdschlüssel und wird in `system_events` protokolliert. `PRAGMA user_version` enthält die Anzahl
ausgeführter Migrationen. Migrationen ändern nur Struktur oder Format, nie Inhalte.

| Nr. | Beschreibung |
|---|---|
| 1 | Tabellen `system_events` und `control_runs` |
| 2 | Hash-Kette über alle Protokolle, Versiegelung bestehender Datensätze |
| 3 | `expenses` neu aufgebaut, damit `doc_type` = `xml` zulässig ist (alle Zeilen, ids, Indizes und Trigger unverändert übernommen) |
| 4 | Spalte `payment_method` in `invoices` und `expenses` |
| 5 | Spalte `reverse_charge` in `expenses` (Vorgabe leer, Hashes bleiben gültig) |
| 6 | Spalte `treatment` in `expenses` (Vorgabe leer, Hashes bleiben gültig) |
| 7 | Spalten `kind` und `cancels_invoice_id` in `invoices`, eindeutiger Index auf `cancels_invoice_id`, Trigger `invoices_cancellation_reference`; `invoices_immutable` mit beiden Spalten neu erstellt (Vorgaben leer bzw. NULL, Hashes bleiben gültig) |
| 8 | Tabelle `external_receipts` mit Anfüge-Triggern, Teil der Hash-Kette |
| 9 | Spalte `business_percent` in `expenses` (Vorgabe NULL, Hashes bleiben gültig) |
| 10 | Tabellen `quotes` und `quote_events` mit Lösch-, Unveränderbarkeits- und Anfüge-Triggern; `quote_events` von Anfang an mit `hash` und `state_hash` Teil der Hash-Kette. Nur neue Tabellen: kein bestehender Datensatz, Hash oder Trigger ändert sich, `invoices verify` bleibt auf einer bestehenden Datenbank grün |
| 11 | Spalte `from_quote_id` in `invoices` (Verweis auf `quotes`, Vorgabe NULL: die kanonische Form lässt NULL weg, Hashes und `state_hash` bestehender Datensätze bleiben gültig), Index darauf, Trigger `invoices_quote_reference`, `invoices_quote_single`, `invoices_quote_single_reopen` und `quotes_invoiced_stay_accepted`; `invoices_immutable` mit der Spalte neu erstellt |
| 12 | Tabelle `locked_years` mit Anfüge-Triggern und `locked_years_alternate`, Teil der Hash-Kette; Sperr-Trigger `invoices_locked_year_insert`, `invoices_locked_year_update`, `expenses_locked_year_insert`, `expenses_locked_year_booking`, `expenses_locked_year_reverse_charge`, `external_receipts_locked_year` (3.3 Nr. 8). Nur eine neue Tabelle und neue Trigger: kein bestehender Datensatz, Hash, `state_hash` oder Trigger ändert sich, und ohne Eintrag in `locked_years` greift keiner der neuen Trigger; `invoices verify` bleibt auf einer bestehenden Datenbank grün. Die Trigger-Prüfung und die Wiederherstellung fehlender Trigger beim Start erfassen die neuen Trigger wie alle anderen |
| 13 | Tabelle `login_events` (Anmeldeprotokoll) mit Anfüge-Triggern, Teil der Hash-Kette, Index auf `at`. Nur eine neue Tabelle: kein bestehender Datensatz, Hash, `state_hash` oder Trigger ändert sich; `invoices verify` bleibt auf einer bestehenden Datenbank grün. `event` hat bewusst keinen CHECK, damit spätere Ereignisse (Prüferzugang) keinen Neuaufbau der Tabelle brauchen; das Programm schreibt nur die bekannten |
| 14 | Tabellen `auditor_accounts` (Trigger gegen Ändern und Löschen) und `auditor_events` (Anfüge-Trigger, `auditor_events_final`, Teil der Hash-Kette mit `state_hash`), Index auf `account_id`. Nur neue Tabellen: kein bestehender Datensatz, Hash, `state_hash` oder Trigger ändert sich; `invoices verify` bleibt auf einer bestehenden Datenbank grün. Trigger-Prüfung, Wiederherstellung fehlender Trigger, Sicherungsmanifest und Wiederherstellungstest erfassen die neuen Trigger und die neue Kette wie alle anderen |
| 15 | Spalte `einvoice` in `invoices` (Vorgabe leer, CHECK auf `''`, `en16931`, `xrechnung`: die kanonische Form lässt leere Werte weg, Hashes und `state_hash` bestehender Datensätze bleiben gültig); `invoices_immutable` mit der Spalte neu erstellt |
| 16 | Spalten `xml_path`, `xml_sha256`, `xml_size` in `invoices` (Vorgabe NULL, die kanonische Form lässt NULL weg, Hashes und `state_hash` bestehender Datensätze bleiben gültig), CHECK: XML genau dann, wenn `einvoice` gesetzt ist (gegen die bestehenden Zeilen geprüft, keine ist eine E-Rechnung); eindeutiger Index auf `xml_path`; `invoices_immutable` mit den drei Spalten neu erstellt |

## 3.8 Zuordnung zur Anlage EÜR (Rz. 97)

Die Verbindung von den Buchungen zur Steuererklärung muss nachvollziehbar sein. Das Programm
ordnet deshalb jeden Beleg, der in einem Jahr zählt, einer Zeile der Anlage EÜR zu (Seite „Jahre“ →
„Anlage EÜR“, Teil 2.14, und im Datenexport). Nichts davon wird gespeichert; es wird bei jeder
Anzeige und jedem Export aus den Buchungen und der mitgelieferten Zuordnung berechnet.

**Zuordnung als Daten:** `src/invoices/euer_zeilen.toml` (öffentliche Vordruckdaten, keine
Geschäftsdaten) enthält

- Zeilenkennungen (`keys`), die über die Jahre gleich bleiben, mit Seite (Einnahme/Ausgabe),
- je Vordruckjahr die Zeilennummer und den Zeilentext wie gedruckt, mit Quelle (BMF-Schreiben,
  Vordruckkennung, URL); Zeilennummern ändern sich zwischen den Jahren (2026 kommt eine neue
  Zeile 27 hinzu: „Waren“ rückt um zwei Zeilen von 27 auf 29 hinter den Übertrag in Zeile 28, alle
  Ausgabenzeilen ab „Bezogene Fremdleistungen“ um eine; die Zeilen 12, 13 und 23 bleiben),
- die Zuordnung der Kategorien zu Zeilenkennungen, ohne Beachtung von Groß- und Kleinschreibung,
- die Regeln für Einnahmen, Erstattungen und Kategorien ohne Zuordnung,
- eine Versionskennung (`version`), die bei jeder Änderung erhöht wird und auf der Seite und im
  Export steht.

Welche Zuordnung zu einem Zeitpunkt galt, ergibt sich aus der Programmversion in `system_events`
(`version`) und der git-Historie der Datei. Eine eigene Tabelle oder Migration ist dafür nicht
nötig; auch die Jahressperre speichert die Zuordnung nicht, weil sie sich aus Buchungen und
Programmversion jederzeit wieder ergibt.

**Hinterlegte Vordrucke** (jede Zeile gegen den amtlichen Vordruck geprüft, keine Zeile erraten):

| Kennung | Vordruck 2025 | Vordruck 2026 | Kategorien |
|---|---|---|---|
| `kleinunternehmer` | 12 | 12 | Zahlungseingänge der Rechnungen, abzüglich bezahlter Erstattungen |
| `fremdleistungen` | 29 | 30 | Fremdleistungen, Freie Mitarbeiter |
| `gwg` | 36 | 37 | Hardware, GWG |
| `telekommunikation` | 43 | 44 | Telekommunikation, Telefon, Internet, Mobilfunk |
| `reisenebenkosten` | 44 | 45 | Übernachtung, Hotel |
| `fortbildung` | 45 | 46 | Fortbildung, Weiterbildung |
| `beratung` | 46 | 47 | Steuerberatung, Rechtsberatung, Buchführung |
| `beitraege` | 49 | 50 | Versicherung, Versicherungen, Beiträge |
| `edv` | 50 | 51 | Hosting, EDV |
| `arbeitsmittel` | 51 | 52 | Bürobedarf, Büromaterial, Porto, Fachliteratur |
| `werbekosten` | 54 | 55 | Werbung, Werbekosten |
| `umsatzsteuer` | 58 | 59 | Umsatzsteuer, Umsatzsteuer § 13b |
| `uebrige` | 60 | 61 | jede andere Kategorie (gekennzeichnet als „nicht zugeordnet“) |
| `waren` | 27 | 29 | keine (für spätere Kategorien hinterlegt) |

Quellen: BMF-Schreiben vom 29.08.2025 (IV C 6 - S 2142/00023/010/001), Vordrucke 2025AnlEÜR801–804
„August 2025“ mit Anleitung, und BMF-Schreiben vom 01.09.2026 (IV C 6 - S 2142/00024/010/001),
Vordrucke 2026AnlEÜR801–804 „August 2026“ mit Anleitung; URLs in der TOML-Datei. Für 2024 und
früher ist kein Vordruck hinterlegt.

**Berechnung** (`euer.year_lines`), mit denselben Belegen und Beträgen wie die Übersicht
(`expenses.cash_summary`):

- Einnahmen: Zahlungseingänge der Ausgangsrechnungen (Status bezahlt oder storniert) nach
  Zahlungsjahr in die Kleinunternehmerzeile; bezahlte Stornorechnungen im Jahr der Auszahlung mit
  negativem Betrag in dieselbe Zeile. Die Anleitung verlangt dort den „tatsächlich vereinnahmten
  Gesamtbetrag“.
- Ausgaben: bezahlte, nicht verworfene Belege ohne Anlagegut-Markierung nach Buchungsjahr, mit dem
  betrieblichen Anteil (`deductible_sql`), in die Zeile ihrer Kategorie. Als Kleinunternehmer mit
  dem Bruttobetrag (Anleitung vor Zeile 24).
- Kleinunternehmerregelung entfallen (`turnover.status` meldet für das Jahr einen Verlust, durch den
  Vorjahresumsatz oder die Grenze des Jahres): Die Einnahmen bekommen keine Zeilennummer, die
  Seite zeigt eine blockierende Meldung („Zeilen 15–17 statt 12“), der Export lässt `line` leer
  und nennt den Grund in `note`.
- Umsatzsteuerzahlungen vom 1. bis 10. Januar: nicht blockierender Hinweis auf den
  10-Tages-Zeitraum (§ 11 Abs. 2 Satz 2 EStG), gebucht bleibt nach Zahlungsdatum.
- Keine Zeile, nur Hinweise: Anlagegüter (AfA über die Anlage AVEÜR, Zeilen 31–33 bzw. 32–34),
  Privatanteile, die § 13b-Bemessungsgrundlage (die gezahlte Steuer ist ein eigener Beleg mit der
  Kategorie „Umsatzsteuer“), Umsätze außerhalb des Programms und Zeile 13.
- Ohne Vordruck für das Steuerjahr: Beträge je Kennung ohne Zeilennummer und eine deutliche
  Meldung; die Nummern eines anderen Jahres werden nie verwendet.

**Abstimmung** (`euer.reconcile`): Summe der Einnahmenzeilen = Einnahmen − Erstattungen, Summe der
Ausgabenzeilen = Ausgaben, Differenz = Überschuss vor AfA der Übersicht, centgenau. Das Ergebnis
steht auf der Seite. Bei einer Differenz wird der Datenexport trotzdem erstellt (die Datenüberlassung ist Pflicht), aber ohne die beiden Tabellen der Auswertung; README.txt nennt den Grund. Tests decken gemischte,
verworfene und offene Belege, Anlagegüter, Erstattungen und § 13b ab.

**Datenexport:** `euer_zeilen.csv` (Summe je Jahr und Zeile, Zahl der Belege, davon nicht
zugeordnet, Version, Quelle) und `euer_belege.csv` (je zählendem Beleg: Tabelle, id, Zeile,
Betrag auf dem Beleg, zählender Betrag), beschrieben in `index.xml`.

## 3.9 Rollen und Rechteprüfung (Z1, Rz. 165)

Zwei Rollen: `owner`, der Unternehmer (ein Konto, Name und Passwort-Hash in der Umgebung, 4.2),
und `auditor`, ein Prüferzugang (`auditor_accounts`). Beide melden sich auf derselben Seite an;
die Rolle steht in der signierten Sitzung.

**Eine zentrale Prüfung, Verweigerung als Regel.** Vor jeder Anfrage prüft `web.role_check`:

1. Ohne Sitzung entscheidet die Anmeldepflicht der Seite.
2. Eine Sitzung des Unternehmers darf alles. Als Unternehmer gilt nur eine Sitzung mit dem Namen
   aus der Umgebung (Sitzungen von vor der Einführung der Rollen ohne Rolle eingeschlossen).
3. Eine Prüfersitzung wird bei jeder Anfrage gegen die Datenbank geprüft: Ist der Zugang
   widerrufen oder abgelaufen, endet die Sitzung mit dieser Anfrage (`session_ended` im
   Anmeldeprotokoll, Weiterleitung zur Anmeldung). Sonst ist die Anfrage nur erlaubt, wenn ihr
   Endpunkt in der Liste `web.AUDITOR_ENDPOINTS` steht und die Methode GET oder HEAD ist. Einzige
   Ausnahme ist POST auf `web.logout` (`AUDITOR_POST_ENDPOINTS`): Die Abmeldung beendet nur die
   eigene Sitzung und ändert keine Daten. Alles andere, jeder POST und jeder künftig hinzukommende
   Endpunkt, wird mit 403 abgewiesen, bevor eine Seite ausgeführt wird.
4. Jede andere Sitzung (etwa nach einer Änderung des Unternehmernamens) wird beendet.

**Freigegebene Endpunkte (nur lesend):** `static`, `web.healthz`, `web.login` (nur die Seite),
`web.index`, `web.invoice_list`, `web.invoice_detail`, `web.invoice_pdf`, `web.quote_list`,
`web.quote_detail`, `web.quote_pdf`, `web.expense_list`, `web.expense_detail`, `web.expense_file`,
`web.external_receipts`, `web.year_list`, `web.year_euer`, `web.year_euer_line`, `web.control_log`
(Kontrollprotokoll) und `web.audit_export_download` (Herunterladen eines vorhandenen Exports).
Jeder dieser Endpunkte schreibt nichts: weder in die Datenbank noch in eine Datei. Alle übrigen
Endpunkte stehen in `web.OWNER_ONLY`; der Test verlangt, dass jeder Endpunkt in genau einer der
Listen steht. Bewusst nicht
freigegeben sind auch lesende Seiten mit Nebenwirkung oder ohne Bezug zur Prüfung: das
Anmeldeprotokoll (das Öffnen schreibt offene Sammeleinträge), die Backups-Seite und Sicherungen,
das Erzeugen eines Exports (schreibt eine Datei und einen Eintrag im Kontrollprotokoll), die
Formulare für neue Rechnungen und Angebote (zeigen die Absenderdaten mit Bankverbindung und
reservieren nichts, sind aber Schreibformulare), die Vorschauen und die Seite „Prüferzugänge“.
Der Test `tests/test_auditor.py` geht die gesamte URL-Tabelle des Programms durch und prüft für
jeden Endpunkt und jede Methode, dass er entweder freigegeben ist oder abgewiesen wird, und dass
dabei weder Datenbank noch Dateien sich ändern. Ein neuer Endpunkt ist damit für Prüfer gesperrt,
bis er bewusst in die Liste aufgenommen wird.

**Bedienelemente.** Die Seiten blenden für Prüfer alle Formulare und Schaltflächen zum Ändern aus;
die Buchungsdaten eines Belegs stehen in gesperrten Feldern. Maßgeblich ist aber die Prüfung oben,
nicht die Darstellung. Jede Seite zeigt oben „Prüferzugang (nur lesen), gültig bis …“ mit den
Prüfungsjahren.

**Prüfungsjahre.** Hat ein Zugang Prüfungsjahre, gilt für Listen, Summen, Detailseiten, Dateien und
Auswertungen dieselbe Regel (`web._scope`): Ein Datensatz gehört zu einem Jahr, wenn eines seiner
eigenen Daten hineinfällt:

| Datensatz | Datum |
|---|---|
| Rechnung, Stornorechnung | Rechnungsdatum oder Zahlungsdatum (eine Einnahme zählt im Jahr der Zahlung) |
| Beleg | Buchungsdatum (3.5) oder Rechnungsdatum |
| Angebot | Angebotsdatum, oder es ist das Angebot einer Rechnung, die dazugehört |
| externer Umsatz | Datum des Zahlungseingangs |

Ein Datensatz außerhalb ist für den Prüfer nicht vorhanden: Die Detailseite und die Datei antworten
mit 404 wie bei einer falschen Nummer. Die Listen zeigen immer genau ein Prüfungsjahr (ohne Jahr
oder mit einem anderen leitet das Programm auf das neueste Prüfungsjahr um), damit jede Summe auf
der Seite innerhalb der Prüfung bleibt. „Jahre“ und „Anlage EÜR“ zeigen nur Prüfungsjahre, die
Lückenanalyse der Nummernkreise nur deren Nummernkreise. Hinweise, die Datensätze beliebiger Jahre
nennen (Zahlungseingang einer stornierten Rechnung fehlt, eigene Rechnung als Beleg erfasst) und
die Umsatzgrenzen des laufenden Jahres sieht ein Prüfer mit Prüfungsjahren nicht. Die Zahl der
noch zu prüfenden Belege und die Kategorien (Filter, Auswahlliste) beziehen sich nur auf Belege
der Prüfungsjahre. Die Anlage EÜR eines Prüfungsjahres entscheidet über Zeile 12 (§ 19 UStG)
anhand des Umsatzes des Vorjahres; dieser fließt nur als Ergebnis (Kleinunternehmerregelung
gilt oder entfällt) in die Seite ein, Datensätze des Vorjahres zeigt sie nicht. Das
Kontrollprotokoll ist nicht nach Jahren getrennt und wird ganz gezeigt; es enthält keine
Geschäftsvorfälle. Verweise auf einen verknüpften Datensatz außerhalb (Stornorechnung eines
späteren Jahres, Rechnung aus einem Angebot) nennen nur dessen Nummer mit dem Zusatz „außerhalb
der Prüfungsjahre“, ohne Datum, Betrag, Status und Link; die Seite selbst bleibt gesperrt.

**Sitzungen.** Die Sitzung ist ein signiertes Cookie (12 Stunden), kein Eintrag auf dem Server. Ein
kopiertes Cookie bleibt deshalb auch nach der Abmeldung gültig, bis es abläuft oder der Zugang
widerrufen wird oder abläuft: Erst dann prüft das Programm bei jeder Anfrage, dass der Zugang noch
aktiv ist, und beendet die Sitzung. Für einen Prüferzugang heißt das: nach der Prüfung widerrufen,
nicht nur abmelden (Teil 4.6). Ein Anmeldeversuch mit dem richtigen Passwort eines beendeten Zugangs
zählt für die Sperre nach 5 Fehlversuchen mit (ohne Zeile für fail2ban), so dass er keine
unbegrenzten Passwortprüfungen auslösen kann.

**Datenexport (Z3) für den Prüfer.** Der Prüfer kann keinen Export erzeugen, weil das eine Datei und
einen Eintrag im Kontrollprotokoll schreibt. Er kann die vom Unternehmer erzeugten Exporte auf der
Seite „Kontrollprotokoll“ herunterladen, mit Prüfungsjahren nur die Jahresexporte dieser Jahre
(`gobd-export-<Jahr>-…zip`), nicht den Export aller Jahre. Ein Jahresexport enthält nur Daten
dieses Jahres, auch in den Protokollen: außerhalb erfasste Umsätze nach Datum des Zahlungseingangs,
die Jahressperre nach Jahr, System- und Kontrollprotokoll nach dem Jahr ihres Zeitpunkts (UTC).
Damit enthält er insbesondere keine späteren Änderungen der Absenderdaten aus `system_events`.
Diese Protokolle sind im Jahresexport Ausschnitte ihrer Hash-Kette (Erläuterung in `README.txt`
des Exports, `docs/EXPORT.md`).

# 4. Betriebsdokumentation

Technische Details zu Befehlen: `README.md`, `docs/BACKUP.md`, `docs/EXPORT.md` im Repository.

## 4.1 Installation und Betrieb

- Betrieb als Docker-Stack (Dienste `app`, `backup` und `report`) auf einem eigenen gemieteten
  Server (Hetzner Cloud, Rechenzentrum in Deutschland, Debian).
- Erreichbar nur über HTTPS: Der Webserver Caddy auf dem Server beendet TLS (Zertifikate von
  Let's Encrypt) und leitet Anfragen an das Programm weiter. Das Programm ist nur lokal auf dem
  Server gebunden (Loopback) und von außen nicht direkt erreichbar.
- Offen sind nur die Ports 22 (SSH), 80 (Weiterleitung auf HTTPS, Zertifikatsabruf) und 443
  (HTTPS). Anmeldung am Server per SSH nur mit Schlüssel, nicht mit Passwort.
- fail2ban sperrt IP-Adressen nach wiederholten Fehlversuchen bei SSH und bei der Anmeldung am
  Programm. Dafür protokolliert das Programm jeden Fehlversuch mit der IP-Adresse des Clients
  (ohne Benutzername und Passwort) in das Systemprotokoll (journald).
- Die Sicherungen (4.4) werden täglich von einem Rechner beim Unternehmer abgeholt.
- Persistente Daten im Installationsverzeichnis: `data/` (Datenbank, Archiv, `dokumentation/` mit
  Teil 6 und weiteren Unterlagen), `backups/`
  (Sicherungen, Exporte), `config/sender.toml` (Absenderdaten, nur lesend eingebunden), `.env`
  (Anmeldedaten als scrypt-Hash, Sitzungsschlüssel, Aufbewahrungsjahre, Gründungsjahr
  `INVOICES_FOUNDING_YEAR` für die Umsatzgrenzen nach § 19 UStG).
- Konkreter Server, Standort und Zugänge: Teil 6.

## 4.2 Zugriffsschutz (Rz. 103)

- Ein Benutzerkonto des Unternehmers; Passwort mindestens 12 Zeichen, gespeichert nur als
  scrypt-Hash in der Umgebung (`.env`).
- Für eine Außenprüfung zusätzlich befristete, nur lesende Prüferzugänge (4.6, Teil 2.15,
  Teil 3.9), in der Datenbank mit vom Programm erzeugtem Passwort, ebenfalls nur als scrypt-Hash.
- Sitzung 12 Stunden, Cookies nur über HTTPS, CSRF-Token bei jeder Änderung, Sperre für 15 Minuten
  nach 5 Fehlversuchen je Client; dieselbe Sperre gilt für Anmeldungen mit einem Prüferzugang.
- Die Sperre zählt je IP-Adresse des Clients, die Caddy dem Programm übergibt; zusätzlich sperrt
  fail2ban wiederholt fehlschlagende Adressen auf Serverebene (4.1).
- Anmeldungen, Fehlversuche, Abmeldungen und abgewiesene Sitzungen stehen dauerhaft im
  Anmeldeprotokoll (`login_events`, Hash-Kette, IP-Adresse nur gekürzt; Teil 3.2), einsehbar auf
  der Seite „Anmeldeprotokoll“. Durchsicht: Teil 5.2.
- Wer Zugriff auf den Server und seine Dateien hat und wie (z. B. SSH mit Schlüssel): Teil 6.
- Optional nur lesender Zugriff auf Geschäftszahlen: Der Dienst `report` schreibt stündlich eine
  Berichtsdatei (`invoices report --json`, Datenbank nur lesend geöffnet, keine Änderungen). Ein
  eigener Systemnutzer ohne Zugriff auf Programm, Datenbank und Docker kann per SSH-Schlüssel nur
  diese Datei lesen (Forced Command). Ob eingerichtet und wer den Schlüssel hat: Teil 6.

## 4.3 Programmänderungen und Programmidentität (Rz. 80, 153–154)

1. Änderungen am Programm werden im git-Repository vorgenommen und eingecheckt; Tests laufen
   automatisch. Änderungen gelangen über Pull Requests mit Merge-Commits in den Hauptzweig `main`;
   Squash- und Rebase-Merges sind im Repository abgeschaltet, `main` ist gegen Force-Push und
   Löschen geschützt. Damit bleibt jeder einmal auf `main` gelangte Commit in der Historie.
2. `deploy.sh` (über `scripts/deploy-check.sh`) verweigert die Auslieferung nicht eingecheckter
   Änderungen und jedes Commits, der nicht auf `main` liegt. Notfall-Auslieferungen sind nur
   ausdrücklich möglich und in der Version als `-dirty` bzw. `-unmerged` gekennzeichnet. Das Image wird gebaut,
   die Testsuite läuft im Zielformat, die Version (git-Commit und Datum) wird in das Image
   geschrieben.
3. Beim Start trägt das Programm jede neue Version in `system_events` (`version`) ein, führt
   ausstehende Schemaänderungen aus (`schema_migration`) und protokolliert geänderte Konfiguration
   (`config_changed`). Die Version steht in der Fußzeile jeder Seite und in jedem Eintrag des
   Kontrollprotokolls.
4. Damit ist für jeden Zeitpunkt nachweisbar, welcher Programmstand (Quellcode im git-Repository)
   und welche Konfiguration im Einsatz waren.

## 4.4 Datensicherung (Rz. 103–106)

- Der Dienst `backup` erstellt beim Start und danach alle 24 Stunden eine Sicherung; zusätzlich
  manuell über die Backups-Seite.
- Vor jeder Sicherung: Prüfung aller Dateien gegen ihre Prüfsummen, der Hash-Ketten und der
  Trigger. Bei einem Fehler wird keine Sicherung erstellt und der Fehler protokolliert.
- Inhalt: konsistente Kopie der Datenbank, alle Rechnungs-PDFs und E-Rechnungs-XML, alle
  Belegdateien, der Ordner `dokumentation/` (Teil 6 und weitere Unterlagen) sowie ein Manifest mit
  SHA-256 jeder Datei und den Kettenenden (Teil 3.4). Verwaiste Dateien in `archive/.orphans/`
  (4.5) sind als PDF bzw. XML mit darin.
- Aufbewahrung: die letzten 30 Sicherungen und dauerhaft die jeweils letzte Sicherung jedes Monats.
- Kopie außerhalb des Servers: Ziel, Häufigkeit, Verschlüsselung und Schlüsselaufbewahrung in
  Teil 6.

## 4.5 Wiederherstellung

- `invoices verify-backup <Datei>` prüft eine Sicherung gegen ihr Manifest.
- `invoices restore-test <Datei>` stellt eine Sicherung in ein temporäres Verzeichnis wieder her,
  prüft alle Dateien, Ketten und Trigger der wiederhergestellten Daten und vergleicht die
  Kettenenden mit der laufenden Datenbank. Das Ergebnis wird im Kontrollprotokoll festgehalten.
- `invoices restore <Datei> <leeres Verzeichnis>` stellt produktiv wieder her; danach
  `invoices verify`. Ablauf in `docs/BACKUP.md`.
- Eine Sicherung ist ein gewöhnliches tar.gz-Archiv und auch ohne das Programm lesbar.

**Abbruch beim Erstellen einer Rechnung (verwaiste Dateien).** Eine Rechnung wird gespeichert,
indem erst ihre Dateien (PDF, bei einer E-Rechnung auch die XML) geschrieben werden und dann der
Datenbankvorgang abgeschlossen wird. Scheitert das Schreiben einer Datei (z. B. Datenträger voll),
entfernt das Programm die angefangene Datei und verwirft den Datensatz; ein neuer Versuch ist
sofort möglich. Bricht dagegen der Prozess selbst zwischen Schreiben und Abschluss ab (Absturz,
Stromausfall), bleiben Dateien ohne Datensatz zurück; die Rechnung gilt als nicht erstellt, ihre
Nummer als nicht vergeben. Beim nächsten Erstellen unter derselben Nummer verschiebt das Programm
solche Dateien, auf die kein Datensatz in `invoices` verweist, nach
`archive/.orphans/<UTC-Zeit>Z_<Pfad>` und trägt das mit altem Pfad, neuem Pfad und SHA-256 im
Systemprotokoll ein (`archive_orphan`, Teil 3.2), bevor es die neuen Dateien schreibt. Eine Datei,
auf die ein Datensatz verweist, wird nie verschoben oder überschrieben. Die verschobenen Dateien
werden nicht gelöscht; sie sind keine Rechnungen (nie versandt, ohne Datensatz), können aber bei
der Klärung eines Abbruchs helfen und liegen mit in jeder Sicherung. Einträge `archive_orphan`
sind bei der Durchsicht des Systemprotokolls zu beachten.

## 4.6 Datenzugriff der Finanzbehörde (Rz. 158–178)

- **Z1, unmittelbarer Zugriff:** Der Prüfer erhält einen eigenen, nur lesenden Prüferzugang
  (Teil 2.15) und nutzt die Weboberfläche selbst: Listen, Filter, Suche, Detailseiten mit Verlauf,
  Anzeige und Herunterladen aller Rechnungen, Angebote und Belege, Jahre und Anlage EÜR,
  Kontrollprotokoll, auf Wunsch beschränkt auf die geprüften Jahre. Ändern kann er nichts (Teil
  3.9). Alternativ bedient der Unternehmer das Programm, und der Prüfer sieht am Bildschirm zu.
  Ablauf:
  1. Zugang anlegen (Seite „Prüferzugänge“ unter Backups oder `invoices auditor-create NAME
     --until JJJJ-MM-TT --years JJJJ,JJJJ`): Benutzername je Prüfung neu, „Gültig bis“ auf das
     geplante Ende der Prüfung (höchstens 90 Tage), Prüfungsjahre wie in der Prüfungsanordnung.
  2. Das Passwort wird nur einmal angezeigt. Benutzername und Passwort getrennt übergeben, das
     Passwort persönlich oder auf einem zweiten Weg (z. B. Benutzername per E-Mail, Passwort am
     Telefon oder auf Papier), nie zusammen in einer E-Mail. Das Passwort nicht selbst aufbewahren;
     geht es verloren, Zugang widerrufen und einen neuen anlegen.
  3. Vorab einen Datenexport der Prüfungsjahre erzeugen (Z3, unten), wenn der Prüfer ihn über den
     Zugang herunterladen soll.
  4. Nach dem Ende der Prüfung den Zugang widerrufen (Seite „Prüferzugänge“ oder
     `invoices auditor-revoke NAME --reason "Prüfung beendet"`). Spätestens am Tag nach „Gültig
     bis“ sperrt das Programm ihn von selbst. Eine laufende Sitzung endet mit der nächsten Anfrage.
     Abmelden allein genügt nicht: Die Sitzung ist ein signiertes Cookie und bliebe als Kopie bis
     zum Widerruf oder Ablauf gültig (Teil 3.9).
  5. Anlegen, Widerruf und Ablauf stehen im Verlauf der Prüferzugänge, jede Anmeldung des Prüfers
     im Anmeldeprotokoll (Konto und Rolle `auditor`). Prüfung und Zugang in Teil 6 vermerken.
- **Z2, mittelbarer Zugriff (Rz. 166 in der Fassung vom 14.07.2025):** Der Unternehmer wertet die
  Daten mit den vorhandenen Filtern und Suchen nach Vorgabe des Prüfers aus und stellt das Ergebnis
  entweder am Bildschirm zur Einsicht (Nur-Lesezugriff) oder in maschinell auswertbarer Form zur
  Verfügung. Maschinell auswertbar ausgeben kann das Programm derzeit nur den Export (Z3), ganz
  oder je Jahr; gefilterte Auswertungen (z. B. eine Kategorie) werden daraus erstellt, nicht direkt
  im Programm.
- **Z3, Datenüberlassung:** `invoices export [--year JJJJ]` bzw. Backups-Seite, Abschnitt
  „Datenexport für die Betriebsprüfung“. Ergebnis: ZIP-Datei mit
  - je einer CSV-Datei pro Tabelle (Kopfzeile, Semikolon, Dezimalkomma, CR LF, UTF-8, alle Spalten
    ungefiltert),
  - `index.xml` nach dem Beschreibungsstandard mit Feldbeschreibungen und Verknüpfungen, dazu die
    DTD `gdpdu-01-03-2019.dtd` (Version 1.6); Datensätze ab Zeile 2 jeder CSV-Datei,
  - allen zugehörigen Rechnungs-PDFs, bei E-Rechnungen der archivierten XML, und Belegdateien im Originalformat,
  - `README.txt` mit Erläuterungen zu Format, Verknüpfungen, Statuswerten, Protokollaktionen und
    der Hash-Kette.
  Vor dem Export werden alle Dateien, Ketten und Trigger geprüft; bei einem Fehler wird nicht
  exportiert. Jeder Export steht im Kontrollprotokoll.
- Die Verfahrensdokumentation Teile 1–5 wird auf Verlangen mit übergeben, Teil 6 soweit für das
  Verständnis erforderlich.

## 4.7 Systemwechsel (Rz. 142–144)

Bei Ablösung des Programms werden Datenbank und Archiv vollständig über den Export (4.6) oder die
Sicherung (4.4) in das neue System übernommen. Die letzte Sicherung, der letzte Export und der
Quellcode des letzten Programmstands werden bis zum Ende der Aufbewahrungsfrist aufbewahrt.

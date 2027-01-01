# 2. Anwenderdokumentation

Beschreibt die Arbeitsabläufe in der Weboberfläche. Bezeichnungen in Anführungszeichen sind
Beschriftungen im Programm.

## 2.1 Ausgangsrechnung erstellen

1. „Neue Rechnung“. Das Programm schlägt die nächste Nummer im Schema `JJJJ-NNN` vor
   (z. B. 2026-004), das Rechnungsdatum (heute) und ein Zahlungsziel von 14 Tagen.
2. Kunde (Name, Straße, PLZ/Ort), Leistungsdatum oder -zeitraum und die Leistungen eintragen. Eine
   Rechnung hat mindestens eine Position aus Titel, optionaler Beschreibung und Betrag; „Position
   hinzufügen“ fügt weitere hinzu, „Position entfernen“ nimmt eine wieder weg. Das Formular zeigt
   ab der zweiten Position den Gesamtbetrag. Bekannte Kunden werden vorgeschlagen; „Als Vorlage“
   übernimmt Kunde und Leistungen einer früheren Rechnung (ohne Beträge).
3. Optional „Vorschau“: erzeugt das PDF zur Ansicht. Vorschauen werden nicht gespeichert.
4. „Erstellen“: Das PDF wird erzeugt, im Archiv abgelegt und mit Prüfsumme, allen Eingaben und den
   zu diesem Zeitpunkt gültigen Absenderdaten gespeichert. Ab jetzt sind Nummer, Daten, Kunde,
   Leistungen, Betrag und PDF unveränderbar.

**E-Rechnung (freiwillig, docs/EINVOICE-ISSUE.md):** Als Kleinunternehmer besteht keine Pflicht,
E-Rechnungen auszustellen (§ 34a Satz 4 UStDV); auf Wunsch des Kunden kann jede Rechnung eine sein.
Dazu „E-Rechnung (ZUGFeRD) erzeugen“ ankreuzen, das Land des Kunden (Vorgabe DE) und optional seine
Bestellnummer oder Referenz angeben. Für öffentliche Auftraggeber kommen unter „XRechnung“ die
Leitweg-ID und die E-Mail-Adresse des Kunden hinzu; mit einer Leitweg-ID wird die Rechnung eine
XRechnung, die auch eine Telefonnummer in den Absenderdaten braucht.

- Das Programm erzeugt zur Rechnung die strukturierte Fassung als XML (UN/CEFACT CII nach EN 16931,
  bei XRechnung mit den Regeln der XRechnung 3.0). Die PDF wird eine hybride ZUGFeRD-/Factur-X-PDF
  (PDF/A-3b), die diese XML byteweise eingebettet enthält (`factur-x.xml`, bei XRechnung
  `xrechnung.xml`). Leitweg-ID und Bestellnummer stehen in der XML und auf der PDF.
- Archiviert werden beide Dateien: die PDF wie jede Rechnung und die XML als eigene Datei daneben,
  jede mit Prüfsumme und unveränderbar. Die Detailseite zeigt beide mit Prüfsumme, „XML
  herunterladen“ liefert die archivierte XML. Einem Kunden mit ZUGFeRD genügt die PDF; einem
  öffentlichen Auftraggeber wird die XML (XRechnung) übermittelt, etwa über dessen Portal.
- Eine Leitweg-ID wird auf ihren Aufbau und ihre Prüfziffer geprüft. Bei einer Leitweg-ID ohne
  Feinadressierung (zweiteilig, z. B. `04011000-45`) gibt eine abweichende Prüfziffer nur eine
  Warnung: Stimmt die Angabe des Auftraggebers, wird sie mit „Leitweg-ID trotzdem verwenden“
  übernommen, und der Verlauf hält das fest. Eine dreiteilige Leitweg-ID mit falscher Prüfziffer
  wird abgelehnt.
- Die E-Rechnung ist Teil der Rechnung: Sie wird beim Erstellen einmal erzeugt und nie neu erzeugt.
  Anzeige, Download, Prüfung, Sicherung und Export verwenden immer die archivierten Dateien.

**Mehrere Positionen:** Jede Position wird mit Titel, Beschreibung und eigenem Betrag gedruckt,
darunter der Gesamtbetrag. Passen die Positionen nicht auf eine Seite, läuft die Rechnung auf
weiteren Seiten weiter; jede trägt oben Rechnungsnummer und Seitenzahl und wiederholt die
Tabellenüberschrift. Gesamtbetrag, § 19-Hinweis und Bankverbindung stehen immer zusammen auf der
letzten Seite. Der Rechnungsbetrag ist die Summe der Positionen; die Umsatzgrenze des § 19 UStG
wird gegen diese Summe geprüft.

**Hinweis auf die Kleinunternehmerregelung (§ 34a Nr. 5 UStDV):** Jede Rechnung trägt den Satz
„Für diese Leistung gilt die Steuerbefreiung für Kleinunternehmer (§ 19 UStG). Es wird keine
Umsatzsteuer berechnet.“ Rechnungen, die vor dem 18.09.2026 erstellt wurden, tragen den bis dahin
verwendeten Satz „Gemäß § 19 UStG wird keine Umsatzsteuer berechnet.“ Archivierte PDFs werden nicht
neu erzeugt; der jeweils gedruckte Satz steht zusätzlich in `payload_json` (Teil 3.2).

**Nummernkreis (Rz. 40, 50):** Eine Nummer, die das Schema verlässt, nicht zum Jahr des
Rechnungsdatums passt oder eine Lücke erzeugt, wird abgelehnt. Nur mit „Abweichende Nummer bewusst
verwenden“ und einem Grund wird sie angenommen; der Grund steht im Verlauf der Rechnung. Die
Rechnungsliste zeigt Lücken und Abweichungen im Nummernkreis als Warnung an.

**Fehlerhafte Rechnung:** Eine erstellte Rechnung wird nie geändert oder gelöscht. Sie wird
storniert (2.3) und eine neue, korrekte Rechnung erstellt.

**Umsatzgrenzen der Kleinunternehmerregelung (§ 19 UStG, Regeln seit 2025):** Das Formular und die
Rechnungsliste zeigen für das laufende Jahr die Zahlungseingänge (bezahlte Rechnungen nach
Zahlungsdatum), die offenen Rechnungen, die maßgebliche Grenze und den verbleibenden Spielraum
einschließlich offener Rechnungen, außerhalb des Gründungsjahrs auch den Vorjahresumsatz.

- Maßgebliche Grenze: im Gründungsjahr (Einstellung `INVOICES_FOUNDING_YEAR`) 25.000 € für das
  Gründungsjahr selbst, sonst 100.000 € für das laufende Jahr. Wird sie überschritten, endet die
  Kleinunternehmerregelung sofort; der Zahlungseingang, mit dem die Grenze überschritten wird, und
  alle späteren sind steuerpflichtig. Das Programm nennt diese Rechnung.
- Lag der Vorjahresumsatz über 25.000 €, gilt die Regelung im laufenden Jahr nicht.
- Warnungen: ab 80 % der maßgeblichen Grenze (offene Rechnungen eingerechnet), sobald das laufende
  Jahr 25.000 € übersteigt (dann gilt die Regelung im Folgejahr nicht), und wenn das Gründungsjahr
  nicht eingestellt ist.
- Sperre: Würden Eingänge, offene Rechnungen und die neue Rechnung zusammen die maßgebliche Grenze
  übersteigen, oder lag das Vorjahr über 25.000 €, wird die Rechnung abgelehnt. Eine Rechnung mit
  Hinweis auf § 19 UStG wäre für eine steuerpflichtige Leistung falsch, und das Programm kann noch
  keine Rechnungen mit Umsatzsteuer erstellen. Nur mit „Trotz Umsatzgrenze erstellen“ und einem Grund
  wird sie erstellt; Prüfergebnis und Grund stehen im Verlauf der Rechnung.
- Es zählen nur die im Programm erfassten Zahlungseingänge. Importierte Rechnungen (2.9) werden nicht
  gesperrt, zählen aber mit, sobald sie als bezahlt erfasst sind.

## 2.2 Zahlungseingang erfassen

Auf der Detailseite der Rechnung „Als bezahlt markieren“ mit Zahlungsdatum und Zahlungsart
(„Überweisung/Karte“ oder „Bar“). Vorbelegt ist „Überweisung/Karte“ als der übliche Fall; bei einer
Barzahlung ist die Auswahl zu ändern. Barzahlungen sind am Tag des Eingangs zu erfassen (Rz. 48).
„Wieder auf offen setzen“ nimmt eine irrtümliche Erfassung zurück. Jede Änderung steht mit altem
und neuem Wert im Verlauf.

## 2.3 Rechnung stornieren

„Stornieren“ mit Pflichtangabe eines Grundes. Die Rechnung bleibt mit Nummer und PDF im Archiv, hat
den Status „Storniert“ und zählt nicht zu den Einnahmen. Die Nummer bleibt vergeben (keine Lücke).

Es gibt zwei Wege, je nachdem, ob der Kunde die Rechnung erhalten hat. Beide verlangen einen Grund
und sind nicht umkehrbar.

**Nicht versandt** (nur bei offenen Rechnungen): „Stornieren – wurde nicht versandt“. Die Rechnung
bekommt den Status „Storniert“, der Grund steht im Verlauf, es entsteht kein weiteres Dokument.

**Versandt: Stornorechnung erstellen.** Das Programm erzeugt ein eigenes Dokument:

- Es erhält die nächste Nummer desselben Nummernkreises, trägt den Titel „Stornorechnung“, verweist
  auf Nummer und Datum der Rechnung, zeigt den Betrag negativ und denselben Hinweis auf die
  Kleinunternehmerregelung wie die ursprüngliche Rechnung.
- Es wird wie eine Rechnung unveränderbar archiviert (Prüfsumme, Verlauf); beide Dokumente sind in
  beide Richtungen verlinkt, im Verlauf und in der Übersicht.
- War die Rechnung eine E-Rechnung (2.1), ist die Stornorechnung auch eine: derselbe Typ (ZUGFeRD
  oder XRechnung), dieselben Angaben zum Kunden, in der XML als Rechnungskorrektur (Typ 384) mit
  Verweis auf Nummer und Datum der Rechnung, archiviert als hybride PDF und XML wie die Rechnung.
- Die ursprüngliche Rechnung erhält den Status „Storniert“ und behält Zahlungsdatum und
  Zahlungsart, falls sie bezahlt war. Ihr Status kann danach nicht mehr geändert werden.
- War die Rechnung **nicht** bezahlt, steht auf der Stornorechnung „Keine Erstattung“ und im PDF,
  dass die Rechnung gegenstandslos ist.
- War sie **bezahlt**, steht dort „Erstattung offen“ und im PDF, dass der Betrag erstattet wird.
  Nach der Auszahlung wird sie mit „Erstattung erfassen“ (Datum, Zahlungsart) auf „Erstattet“
  gesetzt. Die Erstattung mindert die Einnahmen im Jahr der Auszahlung; der ursprüngliche
  Zahlungseingang bleibt im Jahr seines Eingangs.
- Für die Umsatzgrenzen (§ 19 UStG) zählt der ursprüngliche Zahlungseingang weiter; Erstattungen
  werden nicht abgezogen, solange nicht geklärt ist, in welchem Jahr sie den Umsatz mindern (2.1).

Eine **bezahlte** Rechnung kann nicht ohne Stornorechnung storniert werden: Der Zahlungseingang ist
eine Tatsache und bleibt erhalten; rückgängig gemacht wird er nur durch eine Erstattung. War die
Zahlung irrtümlich erfasst, wird sie mit „Wieder auf offen setzen“ zurückgenommen (protokolliert).
Für eine früher ohne Dokument stornierte Rechnung kann eine Stornorechnung nachträglich erstellt
werden. Die Rechnungsliste meldet stornierte Rechnungen, die unmittelbar vor dem Stornieren als
bezahlt erfasst waren (Stand vor dieser Sperre), weil ihr Zahlungseingang in Übersicht und
Umsatzgrenze fehlt; die Meldung ändert nichts an den Daten.

## 2.4 Notizen

Freitext zu einer Rechnung. Jede Änderung wird mit altem und neuem Text protokolliert.

## 2.5 Eingangsbeleg erfassen

1. „Ausgaben“ → Dateien auswählen (PDF, JPEG, PNG, XRechnung-XML; mehrere möglich, je max. 20 MB)
   → hochladen. Der Beleg sollte zeitnah nach Eingang hochgeladen werden.
2. Das Programm speichert die Datei unverändert im Archiv (Prüfsumme, schreibgeschützt), vergibt
   die Belegnummer (fortlaufende id) und lehnt eine bereits hochgeladene identische Datei ab.
   Abgelehnt wird auch eine eigene Ausgangsrechnung, die das Programm schon archiviert hat (gleiche
   Prüfsumme); die Meldung verweist auf diese Rechnung. Eine Einnahme ist keine Ausgabe. Wurde
   eine eigene Rechnung vor Einführung dieser Prüfung als Beleg erfasst, meldet die Ausgabenliste
   das, ebenso `invoices verify` (als Hinweis im Kontrollprotokoll), bis der Beleg verworfen ist.
3. Werte werden automatisch vorgeschlagen, in dieser Reihenfolge:
   - E-Rechnung als XML (XRechnung, UBL oder CII): Werte aus den strukturierten Daten.
   - PDF mit eingebetteter E-Rechnung (ZUGFeRD/Factur-X): Werte aus dem eingebetteten XML.
   - Sonstiges PDF mit Textebene: Werte aus dem Text (heuristisch).
   - Scan oder Foto ohne Text: keine Vorschläge.
   Die Quelle wird unter „Automatisch erkannt“ angezeigt.
4. Hinweis auf § 13b UStG: Das Programm prüft zuerst, ob der Beleg Umsatzsteuer ausweist (in einer
   E-Rechnung ein Steuerbetrag über null oder die Kategorie S mit einem Satz über null, im Text
   eine Umsatzsteuerzeile mit Satz und Betrag über null). **Weist der Beleg Umsatzsteuer aus, gibt
   es keinen § 13b-Hinweis**, auch wenn der Rechnungssteller im Ausland sitzt oder im Fußtext ein
   Reverse-Charge-Satz steht; stattdessen erscheint ein neutraler Hinweis auf die ausgewiesene
   Steuer. Weist der Beleg keine Umsatzsteuer aus, merkt das Programm einen möglichen Fall vor,
   wenn eine E-Rechnung die Steuerkategorie AE enthält, der Rechnungssteller laut E-Rechnung nicht
   in Deutschland sitzt oder der Belegtext Formulierungen wie „Reverse charge“ oder
   „Steuerschuldnerschaft des Leistungsempfängers“ enthält. Das Feld selbst wird nie automatisch
   gesetzt.
5. Der Beleg hat den Hinweis „Zu prüfen“, bis er einmal gespeichert wurde.
6. Hinweis auf mögliche Doppelerfassung: Gibt es schon einen nicht verworfenen Beleg mit gleichem
   Lieferanten und gleicher Rechnungsnummer oder mit gleichem Betrag und gleichem Rechnungsdatum,
   zeigt die Detailseite einen Hinweis mit Verweis auf diesen Beleg (beim Hochladen mehrerer
   Dateien auch eine Meldung je Datei). Das fängt ein erneut heruntergeladenes PDF ab, dessen Bytes
   sich unterscheiden und das die Prüfsumme deshalb nicht erkennt. Nur ein Hinweis: zwei echte
   Käufe mit gleichem Betrag am selben Tag sind möglich. Ist es derselbe Beleg, wird die spätere
   Erfassung (höhere Belegnummer) verworfen (2.7); der Hinweis nennt sie. Der Filter „Nur mögliche
   Doppelerfassungen“ der Ausgabenliste zeigt alle betroffenen Belege.

## 2.6 Beleg prüfen und kontieren

Auf der Detailseite Lieferant, Betrag (brutto, wie bezahlt), Rechnungsdatum, Rechnungsnummer des
Lieferanten, Kategorie, Status und – bei „Bezahlt“ – Zahlungsdatum und Zahlungsart prüfen oder
eintragen, dann „Geprüft, speichern“. „Speichern und nächster“ führt durch alle ungeprüften Belege.

- **Kategorie** ist Pflicht; sie ist die sachliche Zuordnung des Belegs (Rz. 50).
- **Zahlungsart:** „Überweisung/Karte“ (vorbelegt), „Bar“ oder „Privat bezahlt (Einlage)“ für
  Ausgaben, die aus privaten Mitteln bezahlt wurden. Die Vorbelegung ersetzt keine Prüfung: Der
  gespeicherte Wert wird wie jede andere Änderung protokolliert.
- **Zahlungsdatum** leer bedeutet: bezahlt am Rechnungsdatum.
- **Anlagegut (AfA):** ankreuzen, wenn der Beleg ein abnutzbares Wirtschaftsgut betrifft, das nicht
  sofort abgezogen werden darf, weil der Nettopreis über 800 € liegt (GWG-Grenze, § 6 Abs. 2 EStG).
  Maßgeblich ist der Nettopreis, auch wenn keine Vorsteuer abgezogen wird. Ist der eingetragene
  (Brutto-)Betrag höher als 800 € und das Feld leer, zeigt das Formular einen Hinweis; speichern ist
  trotzdem möglich. Anlagegüter zählen nicht zu den Ausgaben der Übersicht (2.8). Das
  Anlagenverzeichnis und die Abschreibung werden außerhalb des Programms geführt (§ 4 Abs. 3
  Satz 5 EStG, Teil 6). Änderungen werden protokolliert.
- **Betrieblicher Anteil:** Prozentwert, voreingestellt 100. Unter 100 nur bei gemischt genutzten
  Leistungen, die zugleich betrieblich und privat genutzt werden (z. B. ein Abo, ein Anschluss).
  Abgezogen wird dann nur der betriebliche Teil (§ 4 Abs. 4 EStG), kaufmännisch auf ganze Cent
  gerundet; der Rest erscheint in der Übersicht als „Privatanteil“ und mindert den Gewinn nicht.
  Wie der Anteil ermittelt wurde (der Aufteilungsmaßstab), ist bei einem Wert unter 100 % Pflicht
  und gehört in die Notiz; ohne sie speichert das Programm nicht. Der Anteil ist schätzbar, muss
  aber nachvollziehbar und über die Jahre gleichbleibend begründet sein; wiederkehrende Fälle
  gehören in Teil 6. 0 % ist zulässig für eine privat veranlasste Zahlung vom Geschäftskonto.
  **Nicht jede gemischte Ausgabe darf aufgeteilt werden** (§ 12 Nr. 1 EStG); im Zweifel ist das
  eine Frage an die Steuerberatung. Der Anteil gilt auch für Anlagegüter: als „Anlagegüter“ wird
  dann nur der betriebliche Teil der Anschaffungskosten gezeigt. Für § 13b UStG bleibt der volle
  Betrag die Bemessungsgrundlage, weil die Umsatzsteuer auf das Entgelt der bezogenen Leistung
  entsteht und nicht von der privaten Mitbenutzung abhängt. Änderungen werden protokolliert.
- **Steuerschuldnerschaft des Leistungsempfängers (§ 13b UStG):** ankreuzen, wenn der Leistende die
  Umsatzsteuer nicht selbst berechnet und sie deshalb der Unternehmer schuldet, typischerweise bei
  Leistungen von Unternehmen im Ausland (Cloud-Dienste, Software, APIs). Das gilt auch für
  Kleinunternehmer (§ 13b Abs. 5 UStG). Ob ein Fall vorliegt, entscheidet der Unternehmer; ein
  Hinweis aus dem Hochladen (2.5) ist nur ein Anlass zur Prüfung. Änderungen werden protokolliert.
  **Faustregel:** Steht auf dem Beleg eine Umsatzsteuer mit Satz und Betrag, ist es kein § 13b-Fall
  — ein Anbieter im Ausland kann deutsche Umsatzsteuer berechnen (Behandlung als Privatkunde, OSS)
  und trotzdem einen allgemeinen Reverse-Charge-Satz im Fußtext drucken. Nur wenn keine
  Umsatzsteuer ausgewiesen ist, kommt § 13b in Betracht.
- **Fremdwährung bei § 13b UStG:** Ist die Rechnung nicht in Euro ausgestellt und als § 13b
  markiert (oder als solche vorgemerkt), weist das Formular darauf hin, dass die
  Bemessungsgrundlage mit dem vom BMF veröffentlichten monatlichen Durchschnittskurs umzurechnen ist
  (§ 16 Abs. 6 UStG) und nicht mit dem Kurs der Karte oder der Bank. Das Programm speichert nur
  einen Euro-Betrag; er ist nach diesem Kurs einzutragen. Die Summen auf der Ausgabenseite bleiben
  Orientierungswerte.
- **E-Rechnungen** werden auf der Detailseite als lesbare Rechnung angezeigt (Rz. 157);
  „Herunterladen“ liefert die Originaldatei. Gutschriften und Fremdwährungen sind gekennzeichnet;
  bei Fremdwährung ist der Euro-Betrag von Hand einzutragen.

**Frist (Rz. 47):** Ein Beleg, der mehr als 10 Tage nach dem Hochladen noch ungeprüft ist, wird in
der Liste und auf der Detailseite als „über 10 Tage ungeprüft“ markiert.

**Korrektur:** Buchungsdaten bleiben korrigierbar, außer bei Belegen, die in einem abgeschlossenen
Jahr zählen (2.13); die Notiz bleibt immer änderbar. Jede Änderung wird mit Feld, altem und neuem
Wert im Verlauf protokolliert; die Belegdatei selbst ist unveränderbar.

## 2.7 Fehl-Upload (Verwerfen)

Ein irrtümlich hochgeladener Beleg wird nicht gelöscht, sondern verworfen. Dafür hat die
Detailseite einen eigenen Abschnitt „Verwerfen“ („Beleg verwerfen (Storno eines Fehl-Uploads)“);
im Status-Feld des Buchungsformulars ist „Verworfen“ nicht wählbar.

- **Grund ist Pflicht** und gehört zu diesem Schritt: Er wird mit Datum an die Notiz angehängt
  („Verworfen am TT.MM.JJJJ: …“) und im Verlauf als eigener Eintrag `voided` mit altem Status
  protokolliert. Eine schon vorhandene Notiz zählt nicht als Grund. Vor dem Absenden fragt der
  Browser nach einer Bestätigung.
- **Nichts wird gelöscht:** Die Datei bleibt im Archiv, der Beleg bleibt in der Liste (Filter
  „Verworfen“, Zahl in der Übersicht) und im Datenexport. Nur die Buchung zählt nicht mehr zu den
  Ausgaben, zur § 13b-Summe oder zu den zu prüfenden Belegen.
- **Zahlungsdaten bleiben erhalten:** Zahlungsdatum und Zahlungsart werden beim Verwerfen nicht
  geleert (vgl. 2.3 für Rechnungen). Die übrigen Buchungsdaten bleiben korrigierbar.
- **Kein Storno-Dokument:** Der Beleg stammt von einem Dritten und geht an niemanden; das Programm
  erzeugt kein Dokument über die Rechnung eines anderen.
- **Zurückholen:** Im selben Abschnitt „Verwerfen aufheben“, nur wenn das Verwerfen ein Irrtum war,
  wieder mit eigenem Grund (Notiz und Verlaufseintrag `unvoided`). Der Beleg erhält den Status
  zurück, den er vor dem Verwerfen hatte (aus dem Verlauf). War er davor noch nicht geprüft oder
  fehlen Buchungsdaten, ist er wieder „zu prüfen“.

Die üblichen Fälle:

| Fall | Vorgehen |
|---|---|
| Eigene Ausgangsrechnung als Beleg | Ist sie im Programm archiviert, lehnt das Hochladen sie ab (2.5). Sonst (z. B. eine abweichende Datei) verwerfen, Grund „eigene Rechnung Nr. …“. |
| Privater Beleg, nichts betrieblich | Verwerfen, Grund „privat“. Wurde er vom Geschäftskonto bezahlt, bleiben die Zahlungsdaten stehen. Ist er nur teilweise betrieblich, nicht verwerfen, sondern den betrieblichen Anteil eintragen (2.6). |
| Falsche Datei, Duplikat | Verwerfen, Grund nennt den richtigen Beleg („doppelt, siehe Beleg …“). Den richtigen Beleg hochladen bzw. behalten. |
| Beleg aus einem früheren Jahr | Kein Fehl-Upload: Ein echter Beleg wird nicht verworfen, sondern mit seinem Rechnungs- und Zahlungsdatum erfasst; er zählt dann im Jahr der Zahlung. Liegt die Zahlung in einem abgeschlossenen Jahr (2.13), lehnt das Programm die Buchung dort ab; der Beleg bleibt archiviert und offen. Ob die EÜR jenes Jahres berichtigt wird, klärt die Steuerberatung; nur dann wird das Jahr mit Grund wieder geöffnet. Verwerfen nur, wenn der Beleg schon erfasst ist (Duplikat). |
| Beleg mit personenbezogenen Daten Dritter | Verwerfen ändert nichts an der Aufbewahrung: die Datei bleibt archiviert. Ob ein Löschverlangen die Aufbewahrungspflicht (§ 147 AO) überwiegt, ist offen und eine Frage an die Steuerberatung; das Programm löscht nichts. |

## 2.8 Auswertungen und Suche

- Stornorechnungen stehen in der Rechnungsliste mit dem Kennzeichen „Storno“, negativem Betrag und
  dem Stand der Erstattung; der Filter „Stornorechnungen“ zeigt nur sie. Summen wie „Umsatz“,
  „Bezahlt“ und „Offen“ enthalten nur Ausgangsrechnungen; offene Erstattungen stehen getrennt.
- Rechnungsliste: Filter nach Jahr, Status, Suche in Nummer, Kunde, Leistung; Summen; überfällige
  Rechnungen markiert; Einnahmen und Ausgaben je Jahr nach Zahlungsdatum. Als Anlagegut markierte
  Belege sind nicht in den Ausgaben enthalten, sondern werden getrennt als „Anlagegüter“ gezeigt;
  der Überschuss heißt deshalb „Überschuss vor AfA“.
- Ausgabenliste: Filter „Nur Anlagegüter“; markierte Belege tragen das Kennzeichen „Anlagegut“.
  Belege mit einem betrieblichen Anteil unter 100 % tragen das Kennzeichen „… % betrieblich“.
- Einnahmen und Ausgaben: „Ausgaben“ und „Anlagegüter“ enthalten nur den betrieblichen Anteil der
  bezahlten Belege. Die Differenz zum tatsächlich gezahlten Betrag steht als „Privatanteil“
  darunter, sodass sich die Übersicht mit den Kontoauszügen abstimmen lässt.
- § 13b UStG (Ausgabenseite): Für das gewählte Jahr (ohne Auswahl das laufende) je Quartal und für
  das Jahr die Summe der als § 13b markierten, nicht verworfenen Belege als Bemessungsgrundlage,
  zugeordnet nach Rechnungsdatum als Näherung für den Leistungszeitraum, dazu 19 % als
  gekennzeichneter Orientierungswert. Das Programm berechnet keine Steuer und erstellt keine
  Anmeldung. Die an das Finanzamt gezahlte Steuer wird anschließend als gewöhnliche Ausgabe erfasst.
- Ausgabenliste: Filter „Nur § 13b UStG“; markierte Belege tragen das Kennzeichen „§ 13b“.
- Ausgabenliste: Filter nach Jahr (Zahlungsdatum, sonst Rechnungsdatum, sonst Upload), Status,
  Kategorie, „zu prüfen“, „Nur mögliche Doppelerfassungen“; Zahl der verworfenen Belege des Jahres
  (unabhängig von den übrigen Filtern) mit Link auf den Filter; Volltextsuche in Lieferant, Nummer, Kategorie, Notiz, Dateiname und
  Belegtext.

## 2.9 Import einer vor dem Programm erstellten Rechnung

Nur für Rechnungen, die vor Einführung des Programms erstellt und versandt wurden. Kein Weg über
die Weboberfläche; auf dem Server per Kommandozeile `invoices import-invoice` (Aufruf in
`README.md`).

1. Original-PDF, wie versandt, und alle Angaben der Rechnung (Nummer, Datum, Leistungsdatum,
   Fälligkeit, Kunde, Leistung, Betrag) sowie ein Grund für den Import werden angegeben.
2. Das Programm prüft die Angaben wie beim Erstellen, lehnt eine bereits vergebene Nummer, ein
   Rechnungsdatum in der Zukunft und eine bereits archivierte Datei (als Rechnung oder Beleg) ab
   und gleicht Rechnungsnummer und Betrag mit dem Text der PDF ab.
3. Alle Angaben und etwaige Abweichungen werden angezeigt. Abweichungen müssen ausdrücklich
   bestätigt werden (`--accept-warnings`); zum Import wird die Rechnungsnummer eingetippt.
4. Die PDF wird unverändert archiviert (keine Neuerzeugung, keine Konvertierung), mit denselben
   Regeln wie eine im Programm erstellte Rechnung (Teil 3.3). Herkunft `imported`; der
   Verlaufseintrag enthält Grund, ursprünglichen Dateinamen, eine etwaige Abweichung vom
   Nummernkreis und bestätigte Hinweise. Danach ist die Rechnung unveränderbar und kann wie jede
   andere als bezahlt markiert oder storniert werden.

## 2.10 Umsätze außerhalb dieses Programms

Für die Umsatzsteuer hat eine Person ein Unternehmen mit allen selbständigen Tätigkeiten
(§ 2 Abs. 1 Satz 2 UStG). Für die Grenzen des § 19 UStG zählen deshalb auch Einnahmen, die nicht
über dieses Programm abgerechnet werden (z. B. Einspeisevergütung, Verkäufe über eine Plattform).
Ob eine Tätigkeit überhaupt unternehmerisch ist, klärt die Steuerberatung.

Unter „Extern“ werden solche Zahlungseingänge mit Datum, Betrag, Herkunft und optionaler Notiz
erfasst. Einzutragen ist der vereinnahmte Betrag, nicht der Gewinn; beim Wiederverkauf mit
Differenzbesteuerung der volle Verkaufserlös, nicht die Marge.

- Die Einträge sind nur anfügbar: Sie können nicht geändert oder gelöscht werden und sind Teil der
  Hash-Kette. Eine Korrektur ist eine Gegenbuchung mit negativem Betrag und Pflichtnotiz.
- Sie zählen in der Übersicht der Umsatzgrenze (2.1) für das laufende und das Vorjahr mit und können
  auch der Umsatz sein, mit dem eine Grenze überschritten wird.
- Sie sind **keine** Einnahmen der Einnahmen-/Ausgabenübersicht (2.8) und ersetzen keine
  Aufzeichnung: Die Belege und Aufzeichnungen dieser Tätigkeiten werden außerhalb geführt (Teil 6).

## 2.11 Backups-Seite

Zeigt das Ergebnis der Integritätsprüfung (Prüfsummen, Hash-Kette, Trigger), die vorhandenen
Sicherungen, das Kontrollprotokoll und erzeugt den Datenexport für die Betriebsprüfung
(Teil 4.6). Von dort führt ein Link zum Anmeldeprotokoll: Anmeldungen, Fehlversuche (Sammeleinträge
mit Anzahl), Abmeldungen und abgewiesene Sitzungen mit Zeit, Konto, gekürztem Netz und Browser,
filterbar nach Ereignis und Datum (Teil 3.2, `login_events`). Sind seit der vorherigen Anmeldung 10
oder mehr Versuche fehlgeschlagen, weist das Programm direkt nach der Anmeldung und auf der Seite
darauf hin. Ein weiterer Link führt zu den Prüferzugängen (2.15).

## 2.12 Angebote

Ein Angebot ist kein Buchungsbeleg: Es zählt weder zu den Einnahmen (2.8) noch zur Umsatzgrenze
(2.10) und berührt den Nummernkreis der Rechnungen nicht. Ein versandtes Angebot ist aber ein
Geschäftsbrief und wird deshalb wie eine Rechnung archiviert.

1. „Angebote“ → „Neues Angebot“. Das Programm schlägt die nächste Nummer im eigenen Schema
   `A-JJJJ-NNN` vor (z. B. A-2026-003), das Angebotsdatum (heute) und „Angebot gültig bis“ in 30
   Tagen (höchstens 365 Tage nach dem Angebotsdatum).
2. Kunde, Leistungsdatum oder -zeitraum und die Positionen wie bei einer Rechnung (2.1) eintragen.
   Kunden aus Rechnungen und Angeboten werden vorgeschlagen; „Als Vorlage“ übernimmt Kunde und
   Positionen eines früheren Angebots (ohne Beträge). Es gibt kein Zahlungsziel und keine
   Prüfung der Umsatzgrenze. Eine abweichende Nummer wird wie bei Rechnungen nur mit Grund
   angenommen; eine Nummer, die schon eine Rechnung trägt, nie.
3. „Vorschau“ und „Angebot erstellen“ wie bei Rechnungen. Das PDF trägt den Titel „Angebot“, das
   Gültigkeitsdatum statt des Zahlungsziels, den § 19-Hinweis und statt der Bankverbindung den Satz
   „Dieses Angebot gilt bis zum …“. Es wird unter `archive/angebote/<Jahr>/` unveränderbar mit
   Prüfsumme abgelegt; Nummer, Daten, Kunde, Positionen und Betrag sind ab dann fest.

**Status:** „Offen“, „Angenommen“, „Abgelehnt“, „Abgelaufen“. Auf der Detailseite wird der Status
mit optionalem Grund gesetzt; einen bereits entschiedenen Status zu ändern („Status korrigieren“)
geht nur mit Grund. Jede Änderung steht mit altem und neuem Status im Verlauf. Ist das
Gültigkeitsdatum vorbei und das Angebot noch offen, wird es nur als „Abgelaufen“ angezeigt
(Filter „Gültigkeit abgelaufen, noch offen“); der Status ändert sich nie von selbst.

**In Rechnung übernehmen:** Bei einem angenommenen Angebot öffnet „In Rechnung übernehmen“ auf der
Detailseite das normale Rechnungsformular (2.1), vorausgefüllt mit Kunde, Leistungszeitraum und den
Positionen samt Beträgen. Die Rechnung erhält die nächste Rechnungsnummer (nicht die
Angebotsnummer) und durchläuft alle Prüfungen einer Rechnung, auch die Umsatzgrenze (2.10). Erst
„Rechnung erstellen“ stellt sie aus; bis dahin ist nichts gespeichert. Alles im Formular kann
angepasst werden, z. B. das Leistungsdatum der tatsächlich erbrachten Leistung, nur nicht der
Kunde: Die Rechnung geht an den Kunden des Angebots, ein anderer Name wird abgelehnt. Eine andere
Anschrift (z. B. nach einem Umzug) ist erlaubt. Weicht die Summe vom Angebot ab, zeigt das Formular
einen Hinweis; das ist erlaubt, ein Grund wird nicht verlangt. Der Verlauf der Rechnung hält „Aus
Angebot …“ fest, bei abweichender Summe oder Anschrift mit beiden Werten;
wer den Grund festhalten will, schreibt ihn in die Notiz der Rechnung. Der Verlauf des Angebots
erhält den Eintrag „In Rechnung übernommen“ mit der Rechnungsnummer. Beide Detailseiten verweisen
aufeinander.

Ein Angebot führt zu höchstens einer gültigen Rechnung. Eine weitere Rechnung aus demselben Angebot
ist erst möglich, wenn alle früheren storniert sind (2.3), z. B. nach einem Fehler in der ersten
Rechnung. Eine so ersetzte, ohne Stornorechnung stornierte Rechnung kann danach nicht wieder auf
„offen“ gesetzt werden. Solange eine Rechnung aus dem Angebot nicht storniert ist, bleibt das
Angebot „Angenommen“; sein Status kann erst nach dem Storno korrigiert werden. Offene, abgelehnte
und abgelaufene Angebote können nicht übernommen werden; sagt der Kunde doch noch zu, zuerst den
Status mit Grund auf „Angenommen“ korrigieren.

**Nummernkreis:** Lücken und Nummern außerhalb des Schemas zeigt die Angebotsliste an, getrennt
von den Rechnungsnummern.

**Aufbewahrung:** wie alle Datensätze mindestens bis zum 31.12. des Angebotsjahres plus der
eingestellten Jahre (Teil 3.6).

## 2.13 Jahressperre nach Abgabe der EÜR

**Wann:** Sobald die Einnahmen-Überschuss-Rechnung eines Jahres beim Finanzamt abgegeben ist.
Vorher die Zahlen des Jahres mit der EÜR abstimmen (Teil 5.2) und alle Belege des Jahres prüfen.
Solange ungeprüfte Belege mit ihren erkannten Werten in das Jahr zählen, lehnt das Programm das
Abschließen ab, nennt ihre Zahl und verweist auf die gefilterte Ausgabenliste: Nach dem Abschluss
ließen sie sich nicht mehr prüfen, weil jede Angabe der Prüfung ein Buchungsfeld ist.

**Wie:** Seite „Jahre“: Für jedes abgelaufene Jahr „Abschließen“ mit Pflichtgrund (z. B. „EÜR 2025
abgegeben“) und optional dem Abgabedatum. Auf der Kommandozeile:
`invoices lock-year 2025 --reason "EÜR 2025 abgegeben" --filed-on 2026-05-20`; `invoices years`
zeigt den Stand. Das laufende Jahr lässt sich erst nach seinem Ende abschließen. Die Seite zeigt je
Jahr den Stand mit Einnahmen, Ausgaben und Überschuss und darunter das Protokoll aller Schritte;
die Übersicht im Archiv und die Ausgabenliste kennzeichnen ein abgeschlossenes Jahr.

**Was ein abgeschlossenes Jahr ablehnt** (Meldung „Das Jahr … ist abgeschlossen“; dieselben Regeln
sichert die Datenbank mit Triggern, Teil 3.3 Nr. 8):

- eine neue Rechnung, Stornorechnung oder importierte Rechnung mit Rechnungsdatum im Jahr,
- Zahlungsstatus, Zahlungsdatum oder Zahlungsart einer Rechnung oder Erstattung ändern, wenn das
  alte oder neue Zahlungsdatum im Jahr liegt (also auch: eine Zahlung neu mit Datum im Jahr
  erfassen, eine Zahlung im Jahr zurücknehmen),
- die Buchungsdaten eines Belegs ändern (Lieferant, Rechnungsnummer, Rechnungsdatum, Betrag,
  Kategorie, Status, Zahlungsdatum, Zahlungsart, § 13b, Anlagegut, betrieblicher Anteil), wenn er
  vorher oder nachher bezahlt ist und im Jahr gebucht wird (Zahlungsdatum, sonst Rechnungsdatum);
  Verwerfen und Verwerfen aufheben eingeschlossen,
- bei einem § 13b-Beleg Betrag, Markierung oder das Quartal seines Rechnungsdatums ändern, wenn er
  nach Rechnungsdatum in die § 13b-Summen des Jahres zählt (auch wenn er noch offen ist); die
  Summen werden je Quartal ausgewiesen, deshalb ist auch eine Verschiebung innerhalb des Jahres
  gesperrt,
- einen externen Umsatz (2.10) mit Datum im Jahr erfassen.

**Was erlaubt bleibt**, weil sich die Zahlen des abgeschlossenen Jahres dadurch nicht ändern:

- Notizen an Rechnungen und Belegen,
- die späte Zahlung einer offenen Rechnung oder eines offenen Belegs aus dem Jahr mit einem
  Zahlungsdatum in einem offenen Jahr; sie zählt dann dort (Zuflussprinzip). Bei einem Beleg das
  Zahlungsdatum angeben, sonst gilt das Rechnungsdatum,
- eine Stornorechnung mit heutigem Datum für eine Rechnung aus dem Jahr (2.3): Die Zahlung der
  Rechnung bleibt in ihrem Jahr, die Erstattung zählt, wenn sie gezahlt wird,
- das Stornieren einer offenen, nie versandten Rechnung aus dem Jahr (ohne Zahlung zählt sie
  nirgends),
- das Hochladen eines Belegs mit Rechnungsdatum im Jahr: Er wird immer archiviert, aber als „offen“
  erfasst (Verlauf: „Belegdatum im abgeschlossenen Jahr …: als offen erfasst“) und zählt erst, wenn
  die Zahlung eingetragen wird, siehe 2.7 „Beleg aus einem früheren Jahr“. Prüfen (Lieferant,
  Kategorie, Zahlungsart usw.) geht wie bei jedem Beleg, solange er offen bleibt oder mit einem
  Zahlungsdatum in einem offenen Jahr gespeichert wird,
- eine Gegenbuchung unter „Extern“ mit Datum in einem offenen Jahr,
- Angebote; sie sind keine Buchungsbelege.

**Ein abgeschlossenes Jahr korrigieren:** Der Normalfall ist eine Korrektur im laufenden Jahr
(Stornorechnung, Erstattung, Gegenbuchung, späte Zahlung). Ist das abgeschlossene Jahr selbst
falsch und wird die EÜR berichtigt, wird es auf der Seite „Jahre“ mit „Wieder öffnen“ und
Pflichtgrund geöffnet (Kommandozeile: `invoices unlock-year 2025 --reason "…"`). Solange es wieder
offen ist, zeigt jede Seite einen roten Hinweis mit Datum und Grund. Nach der Korrektur das Jahr
wieder abschließen, mit Grund (z. B. „Berichtigte EÜR abgegeben“) und neuem Abgabedatum. Jeder
Schritt steht in `locked_years` (Hash-Kette) und im Systemprotokoll, beide sind im Datenexport.

## 2.14 Anlage EÜR ausfüllen

**Wo:** Seite „Jahre“, Link „Anlage EÜR“ beim Jahr. Die Seite zeigt die Zahlen des Jahres nach den
Zeilen des Vordrucks Anlage EÜR dieses Jahres: Zeilennummer, Zeilentext wie gedruckt, Betrag, Zahl
der Belege und den Link „Belege“ auf die Belege hinter der Zeile, jeweils mit dem Betrag, der zählt.
Gezeigt werden nur Zeilen mit Buchungen. Darüber steht, ob die Zeilen mit der Übersicht
übereinstimmen (Einnahmen, Ausgaben, Überschuss vor AfA); bei einer Abweichung nichts übertragen
und den Fehler klären.

**Vorher:** alle Belege des Jahres prüfen (keine „zu prüfen“ mehr), Zahlungen mit dem Kontoauszug
abgleichen (Teil 5.2), Kategorien kontrollieren.

**Übertragen:**

- Die Beträge je Zeile in die gleichnamige Zeile des Vordrucks (bzw. ELSTER) übernehmen. Zeile 12
  enthält die Zahlungseingänge abzüglich bezahlter Erstattungen (Stornorechnungen mit negativem
  Betrag unter „Belege“).
- Die Summenzeilen des Vordrucks (Summe Betriebseinnahmen, Summe Betriebsausgaben) bildet der
  Vordruck bzw. ELSTER selbst; sie enthalten auch Beträge, die nicht im Programm gebucht sind.
- **Nicht zugeordnet:** Belege, deren Kategorie keiner Zeile zugeordnet ist, stehen in den
  „übrigen unbeschränkt abziehbaren Betriebsausgaben“ (2025: Zeile 60, 2026: Zeile 61) und sind
  dort gekennzeichnet; die Seite nennt die Kategorien. Vor dem Übertragen prüfen, ob eine andere
  Zeile passt. Wenn ja: die Kategorie des Belegs auf eine zugeordnete Kategorie ändern (das ist
  eine protokollierte Änderung, im offenen Jahr möglich), oder die Zuordnung im Programm ergänzen
  lassen (Teil 3.8). Welche Kategorie in welche Zeile geht, zeigt die Tabelle in Teil 3.8.
- **Nicht in den Zeilen**, als Hinweis unter der Tabelle:
  - Anlagegüter: Die AfA wird außerhalb des Programms berechnet und über die Anlage AVEÜR
    eingetragen; die Seite nennt die Anschaffungskosten des Jahres und die Zeilen.
  - Privatanteile gemischter Belege: In den Zeilen steht nur der betriebliche Anteil.
  - § 13b UStG: Die Eingangsleistung steht mit ihrem Betrag in der Zeile ihrer Kategorie. Die an
    das Finanzamt gezahlte Steuer wird mit ihrer Zahlung als Beleg mit der Kategorie
    „Umsatzsteuer“ erfasst und erscheint dann in der Zeile „An das Finanzamt gezahlte und ggf.
    verrechnete Umsatzsteuer“ des Zahlungsjahres.
  - Zeile 13 („davon nicht steuerbare Umsätze …“) füllt das Programm nicht aus.
  - Umsätze außerhalb des Programms (2.10): Ihre Einnahmen und Ausgaben stammen aus den
    Aufzeichnungen dieser Tätigkeiten (Teil 6).
- **Kleinunternehmerregelung entfallen:** Lag der Umsatz des Vorjahres über 25.000 € oder wurde
  im Jahr die Grenze überschritten (2.1), füllt das Programm Zeile 12 nicht, sondern zeigt eine
  rote Meldung: Die Einnahmen gehören dann in die Zeilen 15–17, teils mit Umsatzsteuer. Nicht
  übertragen, mit der Steuerberatung klären.
- **Umsatzsteuer, gezahlt vom 1. bis 10. Januar:** Die Seite weist auf den 10-Tages-Zeitraum hin
  (§ 11 Abs. 2 Satz 2 EStG): Eine um den Jahreswechsel fällige Vorauszahlung für das Vorjahr kann
  ins Vorjahr gehören. Das Programm bucht nach Zahlungsdatum; die Zuordnung klärt die
  Steuerberatung.
- **Jahr ohne hinterlegten Vordruck:** Die Seite sagt das deutlich und zeigt die Beträge nur nach
  Bereichen, ohne Zeilennummer. Dann die Zeilen selbst nach dem Vordruck des Jahres zuordnen oder
  das Programm um den Vordruck ergänzen lassen.

**Danach:** EÜR abgeben und das Jahr abschließen (2.13). Die Zuordnung ist auch im Datenexport
enthalten (`euer_zeilen.csv`, `euer_belege.csv`), mit der Version der Zuordnung.

## 2.15 Prüferzugang (Z1)

Für eine Außenprüfung kann der Unternehmer dem Prüfer einen eigenen, nur lesenden Zugang geben
(unmittelbarer Datenzugriff, Rz. 165). Ablauf und Übergabe des Passworts: Teil 4.6.

**Zugang anlegen.** Backups → „Prüferzugänge verwalten“ (oder `invoices auditor-create`):

- **Benutzername:** je Prüfung ein neuer Name, z. B. `pruefer-2026`. Ein Name wird nie zweimal
  vergeben, auch nicht nach dem Widerruf.
- **Gültig bis:** Pflicht, der letzte Tag, an dem der Zugang gilt; höchstens 90 Tage im Voraus.
  Dauert die Prüfung länger, wird danach ein neuer Zugang angelegt.
- **Prüfungsjahre:** optional, z. B. `2024, 2025`. Leer heißt alle Jahre.

Nach dem Anlegen zeigt die Seite das vom Programm erzeugte Passwort genau einmal. Gespeichert wird
nur sein Hash; ein vergessenes Passwort lässt sich nicht anzeigen, dann Zugang widerrufen und neu
anlegen.

**Widerrufen.** In der Liste der Zugänge „Widerrufen“, optional mit Grund (oder
`invoices auditor-revoke`). Der Prüfer kann sich danach nicht mehr anmelden; eine offene Sitzung
endet mit seiner nächsten Anfrage. Nach „Gültig bis“ geschieht dasselbe von selbst. Anlegen,
Widerruf und Ablauf stehen im Protokoll unter der Liste; ein beendeter Zugang wird nicht wieder
aktiv.

**Was der Prüfer sieht.** Er meldet sich auf derselben Anmeldeseite an. Jede Seite zeigt oben
„Prüferzugang (nur lesen), gültig bis …“ mit den Prüfungsjahren. Er sieht:

- das Archiv mit Rechnungen und Stornorechnungen, mit Filtern, Suche, Summen und Lückenanalyse,
  die Detailseiten mit Verlauf und die PDFs, bei E-Rechnungen auch die archivierte XML,
- die Angebote mit Verlauf und PDFs,
- die Ausgaben mit Filtern und Summen, die Belege mit Buchungsdaten (gesperrte Felder), Verlauf
  und Originaldatei, bei E-Rechnungen die lesbare Ansicht,
- die Umsätze außerhalb des Programms (2.10),
- „Jahre“ mit Einnahmen, Ausgaben und Sperrstand sowie die Anlage EÜR mit den Belegen je Zeile,
- das Kontrollprotokoll und die vom Unternehmer erzeugten Datenexporte zum Herunterladen.

Mit Prüfungsjahren zeigen alle Listen, Summen und Auswertungen nur Datensätze dieser Jahre (Regel
in Teil 3.9); die Listen zeigen jeweils ein Prüfungsjahr, wählbar oben. Ein Datensatz eines anderen
Jahres ist auch über eine direkte Adresse nicht erreichbar. Datenexporte stehen nur für die
Prüfungsjahre bereit, nicht der Export aller Jahre. Den Export erzeugt der Unternehmer vorher auf
der Backups-Seite (2.11).

**Was der Prüfer nicht sieht und nicht kann.** Keine Änderung irgendeiner Art: keine Rechnung,
kein Angebot, kein Upload, kein Status, keine Notiz, keine Jahressperre, keine Vorschau. Nicht
sichtbar sind die Backups-Seite mit den Sicherungen, das Anmeldeprotokoll, die Prüferzugänge, die
Formulare für neue Rechnungen und Angebote und damit die Absenderdaten mit Bankverbindung über das
hinaus, was auf den Rechnungen steht. Versucht er eine gesperrte Seite, antwortet das Programm mit
„nur lesend“.

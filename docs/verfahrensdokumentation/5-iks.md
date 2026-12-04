# 5. Internes Kontrollsystem (Rz. 100–102)

Einzelunternehmen ohne Mitarbeiter: Funktionstrennung ist nicht möglich. Die Kontrollen sind
deshalb überwiegend technisch und werden, wo möglich, automatisch protokolliert. Umfang
entsprechend der Unternehmensgröße (Rz. 15).

## 5.1 Technische Kontrollen im Programm

| Kontrolle | Zweck | Wann | Nachweis |
|---|---|---|---|
| Zugangskontrolle | nur berechtigter Zugriff | jede Anfrage | Anmeldung erforderlich (Teil 4.2) |
| Prüferzugang nur lesend (Z1) | ein Prüfer sieht nur die freigegebenen Seiten und Jahre und kann nichts ändern; ein Zugang endet sicher | jede Anfrage eines Prüfers; beim Anlegen, Widerrufen und Ablauf | zentrale Rechteprüfung mit Freigabeliste (Teil 3.9), Test über alle Endpunkte; Ablaufdatum höchstens 90 Tage, Prüfung des Zugangs bei jeder Anfrage; `auditor_events` (nur anfügbar, Hash-Kette); Anmeldungen im Anmeldeprotokoll mit Rolle `auditor` |
| Anmeldeprotokoll | Zugriffe und Angriffsversuche bleiben nachvollziehbar | jede Anmeldung, jeder Fehlversuch, jede Abmeldung, jede abgewiesene Sitzung | `login_events` (nur anfügbar, Hash-Kette, Teil 3.2), Seite „Anmeldeprotokoll“ mit Filtern; Hinweis bei der Anmeldung und auf der Seite, wenn seit der vorherigen Anmeldung 10 oder mehr Versuche fehlgeschlagen sind |
| Eingabeprüfung | plausible Daten | bei jeder Eingabe | Fehlermeldung; ungültige Daten werden nicht gespeichert (Beträge > 0, max. 2 Nachkommastellen, gültige Daten, Pflichtfelder, Leistungszeitraum) |
| Storno mit Dokument | Der Kunde erhält ein Dokument, das eindeutig auf die Rechnung verweist (Rz. 64) | bei jedem Storno einer versandten Rechnung | Stornorechnung mit Nummer, Verweis und Grund; Verlaufseinträge in beiden Richtungen |
| Eindeutigkeit des Stornos | Keine doppelte oder widersprüchliche Stornierung | bei jedem Storno | Eindeutiger Index und Trigger in der Datenbank; Statusänderungen an stornierten Rechnungen gesperrt |
| Offene Erstattungen | Erstattungen werden ausgezahlt und erfasst | laufend in der Rechnungsliste | Summe „Erstattung offen“; Stand je Stornorechnung |
| Storno bezahlter Rechnungen | Zahlungseingänge bleiben erhalten | bei jeder Statusänderung; laufend in der Rechnungsliste | Sperre „bezahlt → storniert“ mit Meldung; Hinweis auf stornierte Rechnungen, die direkt vor dem Storno bezahlt waren (nur Anzeige) |
| Nummernkreis | Vollständigkeit, keine Doppelvergabe | beim Erstellen, laufend in der Rechnungsliste | Nummer eindeutig (Datenbank); abweichende Nummer nur mit Grund im Verlauf; Lückenanzeige |
| Nummernkreis der Angebote | Vollständigkeit, keine Verwechslung mit Rechnungen | beim Erstellen, laufend in der Angebotsliste | eigenes Schema `A-JJJJ-NNN`, Nummer eindeutig und nie zugleich Rechnungsnummer (in beide Richtungen geprüft); abweichende Nummer nur mit Grund im Verlauf; eigene Lückenanzeige |
| Rechnung aus Angebot | eine angenommene Leistung wird nicht zweimal berechnet; Angebot und Rechnung bleiben verbunden | beim Übernehmen und Erstellen, bei jeder Statusänderung einer solchen Rechnung oder ihres Angebots | nur aus einem angenommenen Angebot und nur an dessen Kunden; eine weitere Rechnung nur, wenn alle früheren aus demselben Angebot storniert sind; eine stornierte kann nicht neben ihrer Nachfolgerin wieder geöffnet werden; das Angebot bleibt angenommen, solange eine Rechnung daraus zählt (jeweils im Programm mit Meldung und als Trigger in der Datenbank); Verweis unveränderbar, Verlaufseinträge in beiden Richtungen; abweichende Summe als Hinweis (nicht blockierend), abweichende Summe oder Anschrift im Verlauf |
| Duplikaterkennung | keine Doppelerfassung von Belegen | beim Hochladen | identische Datei (SHA-256) wird abgelehnt |
| Eigene Rechnung als Ausgabe | keine Einnahme als Ausgabe | beim Hochladen; laufend in der Ausgabenliste; bei jeder Integritätsprüfung | Datei mit der Prüfsumme einer archivierten Ausgangsrechnung wird abgelehnt, Meldung mit Verweis auf die Rechnung; früher erfasste, nicht verworfene Fälle werden in der Ausgabenliste und als Hinweis im Kontrollprotokoll (`verify`) gemeldet |
| Mögliche Doppelerfassung | ein erneut heruntergeladener Beleg (andere Datei, gleicher Inhalt) zählt nicht doppelt | beim Hochladen mehrerer Dateien, bei jeder Anzeige eines Belegs, Filter in der Ausgabenliste | Hinweis bei gleichem Lieferanten und gleicher Rechnungsnummer oder gleichem Betrag und gleichem Rechnungsdatum unter nicht verworfenen Belegen (nur Anzeige); Entscheidung im Verlauf (`voided`) |
| Prüfpflicht | Richtigkeit automatisch gelesener Werte | jeder Beleg | Status „zu prüfen“ bis zum Speichern; Verlaufseintrag `reviewed` |
| Fristüberwachung | zeitgerechte Erfassung | laufend | Markierung „über 10 Tage ungeprüft“, überfällige Rechnungen |
| GWG-Hinweis | Anlagegüter nicht als sofort abziehbare Ausgabe erfassen | bei jeder Anzeige eines Belegs mit Betrag über 800 € ohne Markierung | Hinweis im Formular; Entscheidung im Verlauf (`Anlagegut (AfA)`); getrennte Summe in der Übersicht |
| § 13b-Hinweis | Erkennen von Eingangsleistungen mit Steuerschuldnerschaft des Leistungsempfängers, ohne Fehlalarm bei ausgewiesener Umsatzsteuer | beim Hochladen, Anzeige bei der Prüfung | Prüfung auf ausgewiesene Umsatzsteuer (Satz und Betrag über null); Hinweis mit Grund bzw. neutraler Hinweis auf die ausgewiesene Steuer in `suggestion_json`; Entscheidung im Verlauf (`Steuerschuldnerschaft § 13b UStG`) |
| § 13b-Übersicht | Vollständigkeit der zu meldenden § 13b-Beträge | laufend auf der Ausgabenseite | Summen je Quartal und Jahr; Abgleich mit der abgegebenen Meldung (5.2) |
| Pflichtangaben bei Storno/Verwerfen | Nachvollziehbarkeit | bei jeder Stornierung, jedem Verwerfen und jedem Aufheben eines Verwerfens | Grund im Verlauf; bei Belegen ein eigener Grund je Schritt, an die Notiz angehängt, Verlaufseinträge `voided` und `unvoided`; Verwerfen nur über den eigenen Abschnitt mit Bestätigung |
| Verwerfen ohne Datenverlust | verworfene Belege bleiben prüfbar | bei jedem Verwerfen | Datei, Buchungs- und Zahlungsdaten bleiben erhalten, Beleg im Export; Zahl „Verworfen“ in der Ausgabenliste |
| Unveränderbarkeit | Schutz vor Verfälschung | ständig | Trigger, Schreibschutz, Protokoll (Teil 3.3) |
| Integritätsprüfung | Erkennen von Verfälschung oder Verlust | bei jeder Detailansicht (Datei), Backups-Seite, jeder Sicherung, jedem Export, manuell | Prüfsummen aller Rechnungs-PDFs, Angebots-PDFs und Belege, Hash-Ketten und Trigger; Kontrollprotokoll (`verify`, `backup`, `export`) |
| Datensicherung | Schutz vor Verlust | täglich automatisch | Kontrollprotokoll (`backup`), Sicherungsdateien |
| Wiederherstellungstest | Nachweis der Wiederherstellbarkeit | mindestens jährlich, zusätzlich nach Programm- oder Serverwechsel | Kontrollprotokoll (`restore_test`) |
| Programmidentität | nur freigegebene, versionierte Programmstände | jede Auslieferung | `deploy.sh` (nur eingecheckte Stände, Tests), `system_events` (`version`) |
| Vollständigkeit der Umsatzgrenze | Auch Umsätze außerhalb des Programms werden berücksichtigt | bei jeder Erfassung, laufend in der Übersicht | Nur anfügbare Einträge mit Herkunft und Datum, Teil der Hash-Kette; Korrekturen als Gegenbuchung mit Begründung |
| Umsatzgrenzen § 19 UStG | Keine § 19-Rechnungen nach Verlust der Kleinunternehmerregelung | laufend (Rechnungsliste, Formular), bei jeder neuen Rechnung | Anzeige und Warnungen; Sperre mit protokolliertem Grund im Verlauf (`created`, „Umsatzgrenze § 19 UStG“) |
| Jahressperre (EÜR abgegeben) | Die Zahlen eines Jahres, dessen EÜR abgegeben ist, ändern sich nicht versehentlich; jede Ausnahme ist sichtbar | bei jeder Erfassung und Änderung von Rechnungen, Zahlungen, Belegen und externen Umsätzen; Anzeige auf jeder Seite, solange ein Jahr wieder geöffnet ist | Sperre mit Meldung im Programm und als Trigger in der Datenbank (Teil 3.3 Nr. 8); Abschließen und Wiederöffnen nur mit Grund in `locked_years` (Hash-Kette) und im Systemprotokoll (`year_locked`, `year_unlocked`); Abschließen abgelehnt, solange ungeprüfte Belege in das Jahr zählen; Stand je Jahr auf der Seite „Jahre“, in der Übersicht und im Export |
| Abstimmung Anlage EÜR (Rz. 97) | Die Beträge je Zeile der Anlage EÜR ergeben genau die Einnahmen, Ausgaben und den Überschuss der Übersicht; jeder Beleg ist genau einer Zeile zugeordnet | bei jeder Anzeige der Seite „Anlage EÜR“, bei jedem Datenexport | Ergebnis auf der Seite (Teil 2.14); bei einer Differenz Export ohne die Auswertungstabellen und mit Hinweis in README.txt; Kategorien ohne Zuordnung gekennzeichnet; Zuordnung mit Version und Quelle in `euer_zeilen.csv`/`euer_belege.csv` |
| Konfigurationshistorie | Nachvollziehbarkeit von Einstellungen | Start, vor jeder Rechnung | `system_events` (`config_changed`) |

Das Kontrollprotokoll (`control_runs`) ist nur anfügbar, Teil der Hash-Kette und auf der
Backups-Seite einsehbar, für einen Prüfer auf der Seite „Kontrollprotokoll“.

## 5.2 Organisatorische Kontrollen des Unternehmers

| Kontrolle | Häufigkeit | Nachweis |
|---|---|---|
| Belege hochladen und prüfen | laufend, spätestens 10 Tage nach Eingang | Erfassungs- und Prüfzeitpunkt im Verlauf |
| Zahlungseingänge und -ausgänge mit dem Kontoauszug abgleichen, Status und Zahlungsdatum pflegen | monatlich | Verlaufseinträge `status:paid` bzw. `updated` |
| Warnungen prüfen (Nummernkreis, ungeprüfte Belege, mögliche Doppelerfassungen über den Filter der Ausgabenliste, eigene Rechnungen unter den Belegen, überfällige Rechnungen, Integritätsprüfung) | monatlich | – |
| Verworfene Belege durchsehen: Grund nachvollziehbar, kein echter Beleg darunter | jährlich vor der EÜR | Filter „Verworfen“, Verlaufseinträge `voided` |
| Kontrollprotokoll auf fehlgeschlagene Sicherungen prüfen | monatlich | Einträge `backup` |
| Anmeldeprotokoll durchsehen: jede Anmeldung eine eigene (Zeit, Netz, Browser), keine Anmeldung zu einer Zeit, in der nicht gearbeitet wurde, Häufungen von Fehlversuchen; bei einer fremden Anmeldung Passwort und `INVOICES_SECRET_KEY` wechseln und den Vorfall in Teil 6 festhalten | monatlich; sofort, wenn der Hinweis auf viele Fehlversuche erscheint | Seite „Anmeldeprotokoll“; Vorfälle in Teil 6 |
| Wiederherstellungstest einer auswärtigen Sicherung | jährlich | Eintrag `restore_test` |
| Prüferzugänge: nach jeder Außenprüfung widerrufen; Liste durchsehen, dass kein Zugang länger aktiv ist als nötig; Anmeldungen des Prüfers im Anmeldeprotokoll durchsehen | nach jeder Prüfung; monatlich mit dem Anmeldeprotokoll | Seite „Prüferzugänge“ mit Verlauf, `invoices auditors`; Vermerk in Teil 6 |
| Verfahrensdokumentation mit dem eingesetzten Programm abgleichen (Rz. 101) | bei jeder Programmänderung und jährlich | git-Historie dieser Dokumentation |
| Nach dem Jahresende: Einnahmen und Ausgaben des Jahres exportieren und mit der EÜR abstimmen; auf der Seite „Anlage EÜR“ nicht zugeordnete Kategorien klären, bevor die Zeilen übertragen werden | jährlich | Export im Kontrollprotokoll, `euer_zeilen.csv` |
| Jahr nach Abgabe der EÜR abschließen (Teil 2.13); ein wieder geöffnetes Jahr nach der Korrektur wieder abschließen und die Änderung mit der Steuerberatung klären | jährlich nach der Abgabe; bei jedem Wiederöffnen | `locked_years`, Systemprotokoll `year_locked`/`year_unlocked` |
| Einnahmen der Tätigkeiten außerhalb des Programms erfassen und mit deren Aufzeichnungen abgleichen | vierteljährlich und zum Jahresende | Einträge unter „Extern“, Aufzeichnungen nach Teil 6 |
| Als Anlagegut markierte Belege mit dem Anlagenverzeichnis abgleichen | jährlich vor der EÜR | Filter „Nur Anlagegüter“, Anlagenverzeichnis (Teil 6) |
| Belege ausländischer Anbieter auf § 13b prüfen, § 13b-Summen mit der Umsatzsteuermeldung abstimmen | je Meldezeitraum, mindestens jährlich | Markierung und Verlauf je Beleg |

Die tatsächlich durchgeführten organisatorischen Kontrollen, soweit nicht automatisch
protokolliert, werden in Teil 6 festgehalten.

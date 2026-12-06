# GAT · v0.3.0 Safe & Sound

Gebruik een testinstallatie of testzone met normale, veilige doeltemperaturen.
Herhaal de verwarmings- en vertrekscenario's op Tado X en Classic. Noteer per
controle HA-versie, Hijack-versie, zone, tijdstip, verwacht resultaat,
werkelijk resultaat en geslaagd/mislukt. Leg waar mogelijk het HA-actiespoor
en de tado-kamerstatus vast.

| Nr. | Uitvoering | Geslaagd als |
|---|---|---|
| 1 | Installeer de draft via HACS met een schone HA-configuratie. Herhaal als update over 0.2.10 met een bestaande kamer en een toekomstige handmatige aanvraag. | Setup opent in EN/NL. De bestaande kamer, instelling en toekomstige aanvraag zijn behouden. Het leermodel start zonder overgenomen samples. |
| 2 | Laat de fallback leeg, schakel actieve sturing in en zet tado Home. Kies een koelere kamer, een doel met modelvoorspelling >25 min, maximale opwarmtijd 25 min en ready-by over circa 24 min. | De diagnose toont 25 min maximale lead. De getimede warmteaanvraag en tado-timer zijn langer dan 15 min en vallen binnen de ingestelde grens. |
| 3 | Herhaal vanuit Home. Zet tado Away terwijl de timer actief is, met standaard vertrekactie. | Zodra Away in HA verschijnt, volgt één `hvac_mode: auto` voor de zone. In tado hervat het reguliere programma. |
| 4 | Herhaal met **Timer laten aflopen**. Zet tado Away met HA aan, controleer het actiespoor en schakel HA daarna uit. | Geen auto-aanroep door Early Start bij Away. Na afloop hervat tado zelfstandig het programma. |
| 5 | Test tado Home/Away met een tegenstrijdige fallback. Maak daarna tado-aanwezigheid op de testinstallatie onbeschikbaar en gebruik de fallback achtereenvolgens op Home, Away en onbekend. | Tado wint indien bekend. De fallback bepaalt het gedrag indien nodig. Onbekend start niet. |
| 6 | Test een handmatige tado-override vóór de geplande start. Start daarna schoon opnieuw en probeer pauze, annuleren en dry run vóór verzending. | Geen automatische start bij de handmatige override of lokale blokkades. |
| 7 | Herstart HA na een aangeboden aanvraag. Test op de testinstallatie ook tijdelijk netwerkverlies en herstel rond een aanvraag. | Early Start biedt dezelfde aanvraag niet opnieuw aan. Leg eventueel door Hijack vertraagde uitvoering vast als bestaand Hijack-gedrag. |
| 8 | Laat de kamer enkele schone cycli doorlopen. Schakel desgewenst Recorder-import in en druk op **Retrain from history**. | De diagnose blijft plausibel, toont nieuwe observaties zodra beschikbaar en ondersteunt de fallback zolang gegevens ontbreken. |

Zet na afloop elke testzone terug op het reguliere programma en verwijder
overgebleven testaanvragen. Voer merge of release pas uit na PO-akkoord.

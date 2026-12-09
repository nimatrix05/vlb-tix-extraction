# VLB-TIX-Bilderfassung & Discovery-Pipeline (MVP)

Erfasst **freigegebene** Buchbilder, ordnet sie nach ISBN, bereitet kleine Batches für die **manuelle** Analyse in
Ihrem ChatGPT-Konto vor, importiert und prüft das von ChatGPT gelieferte JSON und baut eine von Menschen
freigegebene, versionierte **Bild-Taxonomie** sowie eine Merkmalstabelle pro ISBN.

Keine OpenAI-API, keine bezahlten Aufrufe, keine Cloud-Dienste. Python 3.12, SQLite, lokale Ordner.
Laufzeitabhängigkeiten: `httpx`, `Pillow`, `openpyxl` (+ optional `playwright`).

Sprache: Alle Texte für Menschen (Anleitungen, Hilfe, Meldungen, Laufbericht, Selbsttest) sind deutsch. Technische
Namen bleiben unverändert: Befehle, JSON-Felder, Attribute, Statuscodes, Endpunkte und Excel-Spaltennamen.

---

## 1. Was umgesetzt ist und was später kommt

| Modul | Stand |
|---|---|
| A — ISBN-Import (Prüfung, Prüfziffern, ISBN-10→13, Duplikate, inkrementell, CSVs mit `,`/`;`) | ✅ umgesetzt + getestet |
| B1 — Freigegebene Bild-URL-Liste + sicherer Downloader (Freigabeliste, SSRF-/Weiterleitungsprüfung, Wiederholungen, Ratenlimit, Parallelität, Fortsetzen, Größengrenzen) | ✅ umgesetzt + mit simuliertem HTTP getestet |
| B1b — Lokaler Import von Bilddateien, die VLB/Verlag liefern | ✅ umgesetzt + getestet |
| B2 — Angemeldeter VLB-TIX-Collector (Playwright mit dauerhaftem Profil, manuelle Anmeldung + MFA) | ⚠️ umgesetzt, **ausgeschaltet**, **nicht gegen die Live-Seite verifiziert** |
| C — Pillow-Prüfung, SHA-256-Duplikaterkennung, sichere Ablage | ✅ umgesetzt + getestet |
| D — Batch-Vorbereitung für den manuellen ChatGPT-Upload | ✅ umgesetzt + getestet |
| E — Wiederverwendbare Prompts (`prompts/`) | ✅ |
| F — Ergebnisimport & Prüfung (Abgleich mit dem Manifest, Korrekturen, Archiv der Rohausgabe) | ✅ umgesetzt + getestet |
| G — Befundexport + Prompts zur Kategoriensuche (mehrteilig + Abgleich) | ✅ umgesetzt + getestet |
| H — CSV-Prüfung (freigeben/umbenennen/zusammenführen/ablehnen/ergänzen), versionierte Taxonomie, endgültige Ausgaben | ✅ umgesetzt + getestet |
| Automatische Analyse per Vision-API | 🔜 nur Schnittstelle (`src/bild_service/analysis`) |
| S3-Speicher / PostgreSQL / verteilte Worker | 🔜 Schnittstellen schmal gehalten (`storage.py`, `db.py`); nicht gebaut |
| Zentrale MariaDB über den DB-Dienst (`send-db`, `db=send`, `/v1/db-send`) | ✅ umgesetzt + gegen einen simulierten Dienst getestet; erste echte Lieferung steht aus |

---

## 2. Einrichtung (Windows-CMD)

Ihr Ordner enthält bereits ein `.venv` (Python 3.12.10). Dort sind aus früheren Arbeiten auch `openai`, `httpx2` und
`playwright` installiert — **dieses Projekt nutzt weder `openai` noch `httpx2`**, und `httpx`/`Pillow` fehlen noch.
Die Anforderungen installieren:

```bat
cd /d %USERPROFILE%\Desktop\vlb.tix
.venv\Scripts\activate.bat
python -m pip install -r requirements.txt
python -m pip install -e .
```

(Wenn `pip install -e .` vom Firmen-Proxy blockiert wird, überspringen und stattdessen in jedem neuen CMD-Fenster
`set PYTHONPATH=src` ausführen.) Nach der Umstrukturierung des Codes (08.12.2026: aus `src\pipeline` wurden
`src\bild_service` und `src\api_service`) `pip install -e .` erneut ausführen, damit Python die neuen Pakete findet.

Der Code hat zwei Teile (Details in Abschnitt 9):

| Ordner | Was | Start |
|---|---|---|
| `src\bild_service` | der Workflow: VLB-TIX-Besuch, Bilder, OCR + Wortregeln, Gemini, Befunde, JSON-Export - kein HTTP-Code | `python -m bild_service <Befehl>` |
| `src\api_service` | alle HTTP-Endpunkte: `runs` (ein Buch starten, sein JSON bekommen) und `featurestore` (gemeinsamer Faktenspeicher) | `python -m api_service runs` / `python -m api_service featurestore …` |

Prüfen, ob alles funktioniert:

```bat
python -m pytest
```

Erwartet: alle bestanden (einige Faktenspeicher-Tests werden ohne Test-PostgreSQL übersprungen). Die Tests nutzen
nur synthetische Daten und simuliertes HTTP. Abnahmetest einer Installation: `python -m bild_service selftest`
(Browser, OCR, Wortliste, API; kein VLB-TIX-Besuch).

> Tipp: Der Desktop wird oft von OneDrive synchronisiert. SQLite-Datenbanken mögen es nicht, im geöffneten Zustand
> synchronisiert zu werden. Bei „database is locked" das Projekt z. B. nach `C:\work\vlb.tix` verschieben.

---

## 3. Mit synthetischen Demodaten ausprobieren (ohne Netzwerk)

```bat
python tools\make_demo_data.py
python -m bild_service init
python -m bild_service import-books input\demo_books.csv
python -m bild_service import-local-images input\demo_local_images.csv
python -m bild_service prepare-batch --books 3
python -m bild_service status
```

`batches\batch_001\` öffnen — dort liegen `images\`, `manifest.csv`, `extraction_prompt.txt` und
`UPLOAD_INSTRUCTIONS.txt`.

---

## 4. Echter Ablauf

### 4.1 Konfigurieren
`config.example.json` nach `config.json` kopieren und `allowed_domains` auf die Bild-Hosts setzen, von denen Sie
herunterladen **dürfen**. Mit einer leeren Liste wird nichts heruntergeladen (sichere Voreinstellung).

### 4.2 Bücher (Excel oder CSV)
Excel-Dateien werden direkt gelesen. Die Kopfzeile wird automatisch gefunden: Titelzeilen darüber und eine zweite
(z. B. deutsche) Kopfzeile darunter werden übersprungen. Erkannte Spalten (englisch oder deutsch):
`EAN`/`ISBN`, `ASIN`, `Title`/`Titel`, `Author`/`Autor`, `Brand`/`Marke`/`Publisher`/`Verlag`,
`Publication Date`/`Veröffentlichungsdatum`. **Alle anderen Spalten werden ignoriert** (Bestellmengen, Prognosen,
Kommentare, Ansprechpartner werden nie gelesen oder gespeichert).

```bat
python -m bild_service import-books "Weekly Book Release - 30.11.2026.xlsx" --dry-run
python -m bild_service import-books "Weekly Book Release - 30.11.2026.xlsx"
python -m bild_service status
```
- Nutzt das erste Tabellenblatt, außer Sie geben `--sheet "Overview"` an.
- Fehlt die EAN oder ist sie ungültig, die ASIN aber eine ISBN-10, wird sie in eine ISBN-13 umgerechnet.
- Übersprungene Zeilen (Nicht-Buch-EANs, falsche Prüfziffern, keine Kennung) stehen mit Zeilennummer und Grund in
  `outputs\import_books_skipped.csv`.
- Ein erneuter Import (z. B. die Datei der nächsten Woche) fügt nur neue Bücher hinzu und füllt leere Felder.

CSV funktioniert genauso (`,` oder `;`, UTF-8 oder Windows-Kodierung).

### 4.3 Bilder — eine freigegebene Quelle wählen
**a) Freigegebene URL-Liste** (`input\image_urls.csv`: `isbn13, image_url, source_page, rights_note`)
```bat
python -m bild_service import-image-urls input\image_urls.csv
python -m bild_service collect --limit 20 --dry-run
python -m bild_service collect --limit 20
python -m bild_service retry-failed
```
`--limit` = Anzahl Bücher. Jederzeit unterbrechen (Strg+C) und erneut starten; fertige Bilder werden übersprungen.

**b) Von VLB / Verlag gelieferte Dateien** (`isbn13, file_path, rights_note`)
```bat
python -m bild_service import-local-images input\delivered_images.csv
```

**c) Angemeldeter VLB-TIX-Collector** — siehe Abschnitt 6. Ausgeschaltet, bis die Freigaben bestätigt sind.

Bilder landen in `data\images\<ISBN>\img_001.jpg`; Metadaten in `data\pipeline.db`.

### 4.3b Verwandte Produkte, Reihen, Vorschauen und Bündel-Kandidaten
Beim Besuch jeder Buchseite scrollt `discover-vlbtix` die ganze Seite (Abschnitte laden spät) und speichert:
- **Verwandte Produkte** aus Abschnitten wie *Referenztitel*, *Produkte derselben Reihe*, *Ähnliche Produkte*,
  *Weitere Ausgabearten*: verwandte EAN, Titel, Autor*in, Verlag, Preis, Erscheinungstermin, Lieferbarkeit.
- **Reihen**: z. B. „The Scouring, Band 1" → Reihe + Band.
- **Vorschaukataloge** (*Enthalten in Vorschauen*): Name, Datum, Anzahl Produkte.
- **Specials** (*Enthalten in Specials*, z. B. „Lieblingsbuch der Unabhängigen 2026 | Nominierungen",
  Magazinbeiträge): als Daten gespeichert - starke Nachfragesignale - nie als Bilder des Buchs.
Deren Cover werden nie mit den eigenen Bildern des Buchs vermischt. Bereits fertige Bücher lassen sich für diese
Daten mit `--refresh` erneut besuchen (Bilder werden nicht doppelt heruntergeladen).

```bat
python -m bild_service discover-vlbtix --refresh --limit 20
python -m bild_service relations-report
```
→ `outputs\book_relations.xlsx` mit den Tabellenblättern **Bundle candidates** (Buchpaare aus unserer Liste,
bewertet: Reihe 3, Referenztitel 2, gleiche Autor*in 2, Ähnliche Produkte 1, gleiche Vorschau 0,5; dazu gleicher
Verlag, Preisunterschied, beide erschienen), **Links** (jedes verwandte Produkt, Kennzeichen „in unserer Liste"),
**Series**, **Previews**, **Clusters** (Gruppen verknüpfter Bücher) und **Book features** (Verknüpfungsmerkmale pro
EAN für das Vorhersagemodell). Verknüpfungen zu Büchern, die noch nicht in unserer Liste sind, werden automatisch
aktiv, sobald eine spätere Wochenliste mit ihnen importiert wird - einfach `relations-report` erneut ausführen.

### 4.3c Discovery-Stichprobe (Erstellung der Merkmalsliste)

Bevor die Merkmalsliste feststeht, soll ChatGPT eine ausgewogene Auswahl an Büchern sehen: Hits und Flops, viele
Verlage, alle Saisons und Preisstufen. `sample-books` zieht sie aus der wöchentlichen Excel-Liste.

```cmd
python -m bild_service sample-books "Weekly Book Release - 30.11.2026.xlsx" --dry-run
python -m bild_service sample-books "Weekly Book Release - 30.11.2026.xlsx"
python -m bild_service discover-vlbtix --sample
python -m bild_service prepare-batch --sample --per-book 3 --max-images 20 --books 50 --count 20
python -m bild_service sample-report
python -m bild_service build-features
```

- Quoten pro Verkaufsband (Spalte *Type of Release (Sales Rank)*): Top 35, Good 40, Normal 40, Bad 35.
  Ändern mit `--quota Top=30,Good=40,...` oder `--size 100`. Das Band dient **nur** der Auswahl.
- Bereits von ChatGPT analysierte Bücher zählen zur Quote ihres Bandes.
- Verteilt über Erscheinungsquartale, höchstens 3 Bücher pro Verlag (`--max-per-publisher`), Preisdrittel im Wechsel.
- Mit Startwert (`--seed 42`): gleicher Befehl, gleiche Liste. `--replace` zieht neu.
- Reservebücher ersetzen gewählte Bücher, die nicht auf VLB-TIX sind oder keine Bilder haben (automatisch während
  `discover-vlbtix --sample` und `sample-report`).
- `--per-book 3` = höchstens 3 Bilder pro Buch insgesamt, niedrigste Bildnummern (Cover) zuerst.
- `outputs\sample_books.xlsx`: Summary, Sample (Rolle, Band, Quartal, VLB-TIX-Status, Bilder, analysiert).

### 4.4 Manuelle ChatGPT-Analyse
```bat
python -m bild_service prepare-batch --books 10
```
`batches\batch_001\UPLOAD_INSTRUCTIONS.txt` folgen:
1. Neuer ChatGPT-Chat → `extraction_prompt.txt` einfügen → alle Dateien aus `images\` anhängen.
2. Die JSON-Antwort von ChatGPT als `chatgpt_results\batch_001.json` (UTF-8) speichern.
3. Importieren:
```bat
python -m bild_service import-results chatgpt_results\batch_001.json
```
Der Bericht listet angenommene, abgelehnte (falsche ISBN, falsche Bild-ID, Duplikate, erfundene Dateinamen) und
**fehlende** Bilder. Nur die fehlenden/abgelehnten in ChatGPT wiederholen und als Korrektur importieren — frühere
Ergebnisse bleiben erhalten, nie gelöscht:
```bat
python -m bild_service import-results chatgpt_results\batch_001_fix.json --batch batch_001 --correction
```
Mit 10–20 Bildern pro Batch beginnen (`batch_max_images` in der Konfiguration) und daran anpassen, was Ihr
ChatGPT-Tarif annimmt und wie genau die Antworten sind. Upload-Kopien werden auf 2048 px verkleinert; die Originale
bleiben unberührt.

### 4.4b Optional: automatische Analyse mit Google Gemini (statt manuellem Upload)
Standardmäßig aus. Gleicher Prompt, gleiches JSON-Format, gleiche Importprüfungen wie 4.4 - nur der
Kopieren-und-Einfügen-Schritt wird durch einen API-Aufruf ersetzt. **Vor dem Einschalten:** IT/Recht müssen das
Senden der Bilder an Google freigeben (bezahlte Stufe oder Vertex AI - nie die kostenlose Stufe, deren Inhalte Google
zur Verbesserung seiner Produkte nutzen darf), und die Freigabe muss das automatische Senden nennen, wenn die
Bestätigungsfrage entfallen soll.

1. Einmalig installieren: `pip install google-genai`
2. config.json:
```json
"gemini_enabled": true,
"gemini_permission_reference": "IT/Recht, <Name>, <Datum>, <Ticket>",
"gemini_model": "gemini-2.5-flash-lite"
```
3. API-Schlüssel nur für das aktuelle CMD-Fenster (nie in config.json oder Git):
```bat
set GEMINI_API_KEY=<Schlüssel aus Google AI Studio, Abrechnung aktiviert>
```
   Oder Vertex AI in einer freigegebenen EU-Region: `"gemini_backend": "vertex"`, `"gemini_vertex_project"`,
   `"gemini_vertex_location"`, dann `gcloud auth application-default login`.
4. Die Qualität zuerst an Batches testen, die ChatGPT/Claude schon bearbeitet haben (es wird nichts importiert):
```bat
python -m bild_service extract-gemini --trial --batch batch_010 --batch batch_011
python -m bild_service compare-extractions chatgpt_results\_trial\batch_010_gemini_<Zeit>.json
```
   Der Vergleich zeigt, wie viel des Referenztexts Gemini gelesen hat und ob es bei Prioritätslabels, Bestseller,
   Kanälen, POS-Material und Medien-Tie-ins übereinstimmt (Details in `outputs\`).
5. Echter Lauf mit den restlichen Büchern:
```bat
python -m bild_service prepare-batch --books 10 --count 50
python -m bild_service extract-gemini --all-prepared --dry-run      (zeigt Bilder, MB, Kostenschätzung)
python -m bild_service extract-gemini --all-prepared                (fragt einmal nach „ja", dann läuft es)
```
Jede Antwort wird als `chatgpt_results\batch_XXX_gemini_<Zeit>.json` (mit Modell und Freigabereferenz) gespeichert
und automatisch importiert. Bilder, die Gemini ausgelassen hat, werden einzeln wiederholt; was dann noch fehlt, bleibt
im Batch und wird beim nächsten Lauf erneut gesendet.

### 4.5 Kategoriensuche
**Aktualisierungsmodus (Standard, sobald es eine Taxonomie gibt):** `export-findings` baut auf der neuesten
freigegebenen Version auf (oder, falls keine, auf dem zuletzt importierten Vorschlag). ChatGPT bekommt die aktuellen
Kategorien plus die noch nicht eingeordneten Attribute, hält bestehende Kategorien stabil, ergänzt neue nur wo nötig
und kennzeichnet jede Änderung (`unchanged / extended / new / renamed / merged / split`).
`outputs\category_discovery\update_input.json` zusammen mit `outputs\category_discovery_prompt.txt` anhängen.
Die Prüfdatei zeigt dann eine Spalte `change`. Mit `export-findings --fresh` von vorn beginnen.

**Erste Runde (neu):**
```bat
python -m bild_service export-findings
```
Erstellt `outputs\all_image_findings.json` (alles) und `outputs\category_discovery\part_XX.json`
+ `part_XX_prompt.txt` (Attribute mit von Python berechneten Zahlen und je einigen Beispielen).
Den Prompt einfügen, die Teildatei anhängen, die Antwort als `outputs\proposed_taxonomy.json` speichern.
Bei mehreren Teilen jeden Teil bearbeiten, dann mit `reconciliation_prompt_template.txt` zusammenführen.

```bat
python -m bild_service import-taxonomy outputs\proposed_taxonomy.json
```

### 4.6 Prüfung durch Menschen
`outputs\category_review.csv` in Excel öffnen. Für jede Zeile `decision` setzen:

| decision | Bedeutung |
|---|---|
| `approve` | wie vorgeschlagen behalten |
| `rename` | `final_category` / `final_subcategory` ausfüllen |
| `merge` | `final_category` / `final_subcategory` mit einem vorhandenen Ziel ausfüllen |
| `reject` | Attribute bleiben unzugeordnet |
| `add` | neue Zeile: eigene Kategorie + `attributes` (getrennt durch `;`) |

Attribute lassen sich auch zwischen Zeilen verschieben, indem man `attributes` bearbeitet. Dann:
```bat
python -m bild_service apply-review outputs\category_review.csv
python -m bild_service export
```
Jedes `apply-review` legt eine neue Taxonomie-**Version** an; frühere Versionen bleiben in der Datenbank.

### 4.8 Merkmale (aus freigegebenen Kategorien)

```cmd
python -m bild_service build-features
```

Macht aus den Kategorien rund 65 Merkmale pro Buch (Definitionen in `src\bild_service\features.py`) und schreibt
`outputs\feature_dictionary.xlsx`:

- **Features**: Merkmal, Beschreibung, Typ, Stufen, aus Unterkategorie, genutzte Attribute, vor dem Erscheinen
  (ja / teilweise / Risiko), Bücher mit Wert, % Bücher, % pro Verkaufsband, Quelle, Aggregation.
- **Book features (wide)**: eine Zeile pro EAN, eine Spalte pro Merkmal (auch `model_features_wide.csv`).
- **Book features (long)**: eine Zeile pro EAN x Merkmal mit Zeitstempeln: zuerst gesehen (Bild erfasst), Bilder des
  Buchs zuletzt erfasst, extrahiert am, berechnet am, Tage vor dem Erscheinen erfasst (auch `model_features_long.csv`).
- **Subcategories without feature** und **How to read**.

Jeder Lauf wird als Momentaufnahme gespeichert (Tabellen `feature_runs`, `book_features`), sodass ein späterer Lauf
zeigt, wann Merkmale auftauchen oder sich ändern. Verkaufsbänder dienen nur den Abdeckungsspalten, nie als Merkmal.

### 4.9 Evidenz-Pipeline: alles aus allen Bildern extrahieren (ein Klick)
Einmal erfassen, mehrfach auswerten. Jedes gespeicherte Bild wird **einmal** per lokaler OCR gelesen (kein bezahlter
Dienst, nichts verlässt den Rechner); alles Gefundene bleibt als *Beobachtung* erhalten; Merkmale werden später in
`features/*.yaml` definiert und aus den gespeicherten Beobachtungen gefüllt, ohne Bilder erneut zu lesen.

```
captures -> hashes -> ocr -> similarity -> filter -> observe -> gemini (aus) -> features -> export
```

| Stufe | Was sie tut |
|---|---|
| captures | ein Datensatz pro Seitenbesuch; sein Datum ist das DATUM der NOVI-Datei (`discover-vlbtix` legt sie an; ältere Besuche werden nachgetragen) |
| hashes / similarity | Inhalts-Hash (exakte Duplikate werden einmal gelesen) und ein Differenz-Hash für ähnlich aussehende Bilder; ähnliche Bilder mit fast gleichem OCR-Text teilen sich eine Extraktion, alle anderen bleiben getrennt - nichts wird gelöscht |
| ocr | RapidOCR (PaddleOCR-Modelle) mit allen Textblöcken, Rahmen und Sicherheiten; Tesseract als Ersatz oder zweite Engine (`ocr_extra_engines`) |
| filter | `config/image_policy.yaml` (versioniert): Autorenfotos archiviert, Cover nur OCR, Bühne/Marketing/Werbemittel verarbeitet; Gründe werden gespeichert |
| observe | `config/ocr_lexicon.yaml` macht aus OCR-Text Beobachtungen (Prioritätslabels, Kanäle, POS, Bestseller-Aussagen, Film-/Serienbezüge, Follower, Veranstaltungen, Preise, ...), markiert mehrdeutige; dazu Seitenabschnitte, frühere ChatGPT-/Claude-Befunde und die Daten des Kollegen (`import-observations`, siehe `docs/data_contract.md`) |
| gemini | standardmäßig aus; `ambiguous_only` sendet nur Bilder mit offenen Fragen (auf wen sich eine „Bestseller"-Aussage bezieht, bezahlte Anzeige oder bloße Plattformnennung, Film-/Serienbezug, unsichere OCR); Budgetgrenze, Cache, Nutzungsprotokoll |
| features / export | `features/*.yaml` (Operatoren, Versionen, NULL-Regeln - siehe `features/README.md`); Export `outputs\novi\novi_features_<Datum>.csv` (DATE, ASIN, Merkmale), Evidenzdatei, Bericht; dazu aller OCR-Text und alle Beobachtungen in `outputs\evidence\` |

Einmalig installieren (im aktivierten venv): `pip install -r requirements.txt` (bringt RapidOCR, PyYAML, pydantic) und
`pip install streamlit` für die Startseite.

```bat
streamlit run app\streamlit_app.py                              (Startseite: starten, pausieren, Exporte, Prüfliste)
python -m bild_service extract-all --ocr-workers 3                     (dasselbe ohne die Seite)
python -m bild_service extract-all --stages features,export            (nach Hinzufügen/Ändern eines Merkmals)
python -m bild_service discover-vlbtix --revisit-upcoming --workers 3  (wöchentlich: neue Erfassungen noch nicht erschienener Titel)
python -m bild_service extraction-status
python -m bild_service review-queue
python -m bild_service import-observations <Datei_des_Kollegen.csv>
```
Pausieren: Schaltfläche „Nach dem aktuellen Element pausieren" oder `data\STOP_EXTRACTION` anlegen; zum Fortsetzen
erneut starten. Eine höhere `ocr_params_version`, Richtlinien-`version` oder Wortlisten-`version` lässt die passende
Stufe erneut laufen; ältere Ergebnisse bleiben in der Datenbank.

**Noch mit echtem Zugang zu prüfen:** Gemini-Antworten auf echte Bilder (braucht Google-Freigabe + Schlüssel),
OCR-Geschwindigkeit auf Ihrem PC, `--revisit-upcoming` auf Live-Seiten, das echte Dateiformat des Kollegen.

### 4.9b Gemini in der Evidenz-Pipeline: einrichten und testen
Nur nachdem IT/Recht das Senden von VLB-TIX-Bildern an Google freigegeben haben, mit einem **bezahlten** Schlüssel
(Abrechnung aktiviert).
```bat
pip install "google-genai>=3.6"
setx GEMINI_API_KEY "<Schlüssel>"      (dann ein NEUES CMD-Fenster öffnen; den Schlüssel nie in config.json, Git oder einen Chat)
```
config.json: `"gemini_enabled": true`, `"gemini_permission_reference": "<wer freigegeben hat, Datum, Ticket>"`,
`"gemini_mode": "ambiguous_only"`, `"gemini_spending_limit_usd": 0.25` (nach dem Test erhöhen).
```bat
python -m bild_service gemini-selftest        (EIN erfundenes Testbild, keine Buchdaten: Schlüssel, Modell, Antwortformat, Kosten)
python -m bild_service gemini-queue           (sendet nichts: welche Bilder gehen würden, geschätzte Kosten)
python -m bild_service extract-all --limit 10 (ganzer Workflow; Gemini beantwortet 10 Bilder gemischter Fragetypen)
python -m bild_service gemini-review          (outputs\evidence\gemini_review_<Datum>.xlsx: Antworten vs. OCR, Bildlinks)
python -m bild_service extraction-status      (Aufrufe, Tokens, Kosten)
```
Meldet der Selbsttest, dass das Modell nicht verfügbar ist (Google bietet 2.5-Modelle nur früheren Nutzern an),
`"gemini_model": "gemini-3.5-flash-lite"` mit `"gemini_price_in_per_mtok": 0.30, "gemini_price_out_per_mtok": 2.50`
setzen. Gemini-3-Modelle „denken" vor der Antwort und rechnen diese Tokens als Ausgabe ab;
`"gemini_thinking_level": "low"` (oder „minimal") macht Antworten billiger und schneller - vor einer Änderung einige
Antworten vergleichen. Antworten werden pro Bild, Buch und Modell zwischengespeichert: Ein wiederholter Lauf zahlt
nicht doppelt.

### 4.10 Autor*innen-Bericht: Autor*innen, Social-Media-Plattformen, mehrdeutige Zeilen
```bat
python -m bild_service author-report --list "Weekly Book Release - 30.11.2026.xlsx" --list Book_Prediction_ASINs_Train_Test_Validation_2026-11-24.xlsx
```
Schreibt `outputs\authors_social_<Datum>.xlsx` allein aus der Datenbank (es wird nichts online nachgeschlagen):

| Tabellenblatt | Inhalt |
|---|---|
| Authors | eine Zeile pro Autor*in: gezeigte Plattformen, Nutzername und Followerzahl pro Plattform (leer = keine Information), Web-Prüfung |
| Author_Books | jedes Buch unserer Listen mit Autor*in, sortiert nach Autor*in und Erscheinungstermin |
| Open_Usernames | Nutzernamen, die eine Prüfung brauchen (passt nicht zum Namen, nur auf einem Banner gesehen, andere Konten in der Bio, Plattform ohne lesbaren Nutzernamen, möglicher Lesefehler) mit Buch, Abschnitt, Umgebungstext, Profil- und Bildlinks |
| Notes | wie er entstanden ist, Zahlen, Regeln |

`--all-tabs` ergänzt die älteren Tabellenblätter Web_Check und Ambiguous_Lines.

Gemini-Nachfrage für die offenen Nutzernamen-Fälle (nur nach der Freigabe, gleicher Schlüssel und gleiche
Einstellungen wie 4.9b):
```bat
python -m bild_service gemini-usernames --dry-run        (wie viele Bilder, geschätzte Kosten; sendet nichts)
python -m bild_service gemini-usernames                  (fragt vor dem Senden; Pause mit data\STOP_EXTRACTION)
python -m bild_service author-report --list ... --list ...   (neu erstellen: von Gemini gelesene Nutzernamen füllen leere Zellen)
```
Es sendet nur die Bilder hinter offenen Fällen (keine reinen Logobilder) und fragt, welche Konten gezeigt werden, auf
welcher Plattform, wem sie gehören (aus dem Text auf dem Bild, nie aus einem Gesicht) und die gezeigte Followerzahl.
Antworten werden als Beobachtungen gespeichert (`social_account`, Methode `gemini`, Version `<Modell>|usr-v1`); im
Bericht füllen sie leere Nutzernamen-/Follower-Zellen („Read by Gemini"), und jeder offene Fall bekommt einen Status
und die Antwort von Gemini.

Plattformen kommen aus den VLB-TIX-Abschnittsnamen („Instagram 252K Follower*innen"), der OCR der Profil-Screenshots
und `config/social_logo_labels.yaml` (reine Logobilder, von Hand beschriftet, über den Inhalts-Hash zugeordnet).
`--list` ist optional und füllt nur fehlende Titel/Autor*innen. Nach weiteren OCR-Läufen erneut ausführen.

### 4.11 Den ganzen Workflow für ein Buch testen (`test-book`)
Vom Buchnamen bis zur extrahierten Evidenz, für EIN Buch, in einem eigenen Testordner:

```bat
python -m bild_service test-book "Die Mitternachtsbibliothek" --author "Matt Haig"
python -m bild_service test-book "Mitternachtsbibliothek Haig" --gemini-mode ambiguous_only
python -m bild_service test-book --isbn <EAN>                           (Titelsuche überspringen)
```

| Schritt | Was passiert |
|---|---|
| 1 Titelsuche | VLB-TIX „Produkte finden" mit Ihren Wörtern (aktuelle Titel, dann Backlist) im angemeldeten Profil; gibt eine nummerierte Liste aus (EAN, Titel, Autor*in, Verlag, Datum) |
| 2 Auswahl | Sie tippen die Nummer (Enter = 1, `q` = abbrechen); `--pick N` nimmt Treffer N ohne Nachfrage |
| 3 VLB-TIX-Seite + Bilder | das normale `discover-vlbtix` für diese EAN: Produktseite, Abschnitte, verwandte Produkte, Bilder |
| 4 Extraktion | alle Stufen von `extract-all`: Erfassungen, Hashes, OCR, Ähnlichkeit, Filter, OCR-Regeln (offene Fragen), Gemini, Merkmale, Export |
| Bericht | `outputs\test_runs\<Stempel>_<EAN>\test_book_<EAN>_<Stempel>.xlsx` |

Tabellenblätter des Berichts: Summary, Steps, Images (Filterentscheidung, OCR-Wörter, offene Fragen, an Gemini
gesendet?), OCR_Text, OCR_Findings, Gemini_Answers, Open_Questions (jede OCR-Frage mit der Antwort von Gemini oder
warum sie offen blieb), Features.

* **Eigener Testordner**: eigene Datenbank und Bilder in `data\test_runs\<Stempel>_<EAN>\`, Dateien in
  `outputs\test_runs\<Stempel>_<EAN>\`. Hauptdatenbank, Bilder und NOVI-Exporte bleiben unverändert, und nichts wird
  aus früheren Läufen übernommen, OCR und Gemini laufen also wirklich neu (ein Buch: etwa 1-2 Cent).
* **Gemini**: `--gemini-mode` ersetzt `gemini_mode` nur für diesen Lauf. `ambiguous_only` sendet nur Bilder, bei
  denen die OCR eine Frage offen gelassen hat; `all_relevant` (wie im Hauptlauf) sendet auch Marketingbilder ohne
  Frage. Beide zeigen Gemini die offenen Fragen. Vor dem Senden wird nachgefragt (`--gemini-confirmed` überspringt
  die Frage); `off` = nur OCR.
* **Gleiche Sperren** wie bei den normalen Befehlen: VLB-TIX-Freigabe + manuelle Anmeldung (`vlbtix-login`, wenn die
  Sitzung abgelaufen ist), Gemini-Freigabe + Schlüssel in `GEMINI_API_KEY`.
* Die NOVI-Datei im Testordner bleibt leer, wenn das Buch keine ASIN hat (eine Titelsuche liefert keine); das
  Tabellenblatt Features zeigt die Werte. Merkmale erscheinen erst, wenn es Definitionen in `features\` gibt.
* Einen Testordner löschen, wenn er nicht mehr gebraucht wird (`data\test_runs\...` enthält lizenzierte Bilder; von
  git ignoriert).

### 4.12 Gemeinsamer Faktenspeicher: Fakten an die Teamdatenbank senden (`push-observations`)
Der Bild- und der Text-Workflow speichern ihre Fakten in einer gemeinsamen PostgreSQL-Datenbank hinter einer REST-API
(Code `src/api_service/featurestore/`, Betrieb mit Docker aus `deploy/featurestore/`; siehe dessen README). Jeder
Fakt wird unter einer **Momentaufnahme** gespeichert = ein Buch (ISBN-13 + ASIN) an einem DATUM (dem
Erfassungsdatum). Neue Informationen überschreiben später nie etwas:

| Neue Information | Landet bei | Später für Merkmale |
|---|---|---|
| eine neue Erfassung des Buchs | einer neuen Momentaufnahme (neues DATUM) | eine neue Merkmalszeile für dieses DATUM |
| erneute Extraktion gespeicherter Bilder (neue Wortliste, neuer Gemini-Prompt) | dem URSPRÜNGLICHEN Datum der Momentaufnahme | alte DATUM-Zeilen lassen sich neu berechnen |
| Fakten des Text-Workflows | der eigenen Momentaufnahme des Text-Workflows | die bis zu einem DATUM sichtbaren Fakten beider Workflows werden genutzt |

Einmal einrichten (`config.json`) und das Token Ihres Teammitglieds als Umgebungsvariable:
```bat
"feature_store_url": "http://<teammate-pc>:8000",
"feature_store_allow_http": true,           (Pilot nur im Firmennetz)
"feature_store_auto_push": true             (Senden am Ende jedes extract-all und gemini-usernames)

setx FEATURE_STORE_TOKEN "fs_..."            (dann ein neues CMD-Fenster öffnen)
```
Ausführen:
```bat
python -m bild_service push-observations --dry-run      (zählt, was gesendet würde; sendet nichts)
python -m bild_service push-observations                (Bücher, Fakten, Abdeckung; nur Neues)
python -m bild_service push-observations --to-file      (JSONL-Dateien in outputs\store_push statt Senden)
```
* Gesendet werden: OCR-Regel-Fakten, Seitenfakten und Gemini-Fakten, jeweils in der neuesten Version pro Bild
  (ältere Wortlisten oder Test-Prompts bleiben zu Hause), dazu pro Erfassung, welche Abschnitte vollständig gelesen
  wurden (Abdeckung). Prozessmarker (`ocr_word_count`, `gemini_no_findings` …) und die früheren ChatGPT-/Claude-Fakten
  werden nicht gesendet.
* Mit `feature_store_auto_push` endet `extract-all` mit einer Stufe `push`, Sie müssen also nicht selbst senden. Ist
  der Speicher nicht erreichbar, läuft die Extraktion trotzdem zu Ende; die Fakten bleiben in der Warteschlange und
  gehen beim nächsten Lauf raus (`extract-all --stages push` sendet sie sofort). `test-book`-Läufe werden nie
  gesendet.
* Von Hand sendet es nur neue Zeilen, es kann also jederzeit laufen. Vom Speicher abgelehnte Zeilen stehen in
  `outputs\store_push_rejected_<Datum>.csv` und werden mit `--retry-rejected` erneut gesendet.
* Bilder, OCR-Text und Gemini-Antworten verlassen nie Ihren PC.

**Zuerst lokal testen (kein Server, kein Docker).** Einen privaten Speicher auf dem eigenen PC starten und die echten
Fakten dorthin senden:
```bat
pip install -r deploy\featurestore\requirements-local.txt       (einmalig)

Fenster A:  python -m api_service featurestore serve-local      (Repository-Ordner; zeigt das bild-local-Token einmal; Strg+C beendet ihn)

Fenster B:  set FEATURE_STORE_TOKEN=fs_...bild-local-Token...
            python -m bild_service push-observations --url http://127.0.0.1:8000
```
Dann `http://127.0.0.1:8000/docs` öffnen, auf **Authorize** klicken, das Token einfügen und
`GET /v1/books/{isbn oder asin}/evidence` ausprobieren. `--url` ändert die Adresse nur für diesen Lauf; an den lokalen
Speicher gesendete Fakten gelten für den gemeinsamen Server weiter als ungesendet. Nach `serve-local --reset` (leerer
Speicher) alles erneut senden mit `push-observations --url http://127.0.0.1:8000 --resend-all`. Details:
`deploy/featurestore/README.md`, „Lokaler Testmodus".

Was gesendet wird (Änderungen 04.12.2026):
* Wortliste `lex-v3`: auch Google-/Suchanzeigen (`search_ads`; „Google" allein = offene Frage), Pinterest,
  Community-Marketing, Content-Specials / Landingpages / Buchclub-Material (`content_marketing`), Stapelkreuz,
  Buchmesse, Live-Veranstaltungen. Ältere Wortlisten-Versionen bleiben zu Hause.
* Seitenfakten `pages-v2`: Der Name einer Vorschau/eines Magazins oder eines anderen Produkts wird nicht mehr als
  Seitenabschnitt gespeichert; stattdessen ist jede Vorschau oder Fachzeitschrift, in der das Buch gelistet ist, ein
  Fakt `preview_listing` (z. B. „KUDU 21. Ausgabe - Herbst 2026") mit dem eigenen Datum der Vorschau als
  `available_at`. Er wird nur unter einem Besuch desselben Tages gespeichert, also nie auf einen früheren Besuch
  zurückdatiert.
* Gemini-Fakten tragen jetzt die Bild-URL und die Downloadzeit des Bildes, wie die OCR-Fakten.
* Ein Titel, der Linktext der Seite ist (z. B. „Zum Premium-Zugang"), wird nie gesendet.

### 4.13 Ein Buch in die Datenbank (`run-book`)
Den Workflow mit EINEM Buch starten: ASIN, ISBN oder Titel angeben, dann besucht er VLB-TIX, speichert die Bilder
des Buchs, extrahiert die Fakten (OCR, Wortregeln, Gemini) und speichert sie im Faktenspeicher - in Ihrer
Hauptdatenbank, nicht in einem Testordner. Eine lesbare Zusammenfassung wird ausgegeben und in `outputs\run_book\`
gespeichert.
```bat
python -m bild_service run-book --asin 3498007122                 (ASIN eines gedruckten Buchs = seine ISBN-10)
python -m bild_service run-book --isbn 9783498007126
python -m bild_service run-book "Euch" --author Fallwickl         (Titelsuche; Sie wählen die richtige Ausgabe)
python -m bild_service run-book --asin 3498007122 --url http://127.0.0.1:8000   (lokaler Testspeicher)
```
| Schritt | Was passiert |
|---|---|
| Buch | ASIN/ISBN wird geprüft; ein neues Buch kommt auf Ihre Liste; die VLB-TIX-Ergebniskarte wird bei jedem Lauf gelesen und füllt leere Felder für Titel/Autor*in/Verlag/Erscheinungstermin (ein Titel aus Ihrer Buchliste wird nie überschrieben; ein falscher Titel, der Seitentext ist - „Zum Premium-Zugang", der Firmenname des Kontos, ein Kartenlabel wie „Sonderausgabe" - wird ersetzt, ebenso ein Verlag, der eigentlich die Reihenzeile ist). Eine E-Book-ASIN (B0...) funktioniert nur, wenn sie schon auf Ihrer Liste steht. |
| Besuch | Produktseite + Bilder = eine neue Momentaufnahme (DATUM) im Speicher. Heute schon besucht -> dieser Besuch wird wiederverwendet (`--force-visit` für einen weiteren); `--no-visit` nutzt die früher gespeicherten Bilder. |
| Extraktion | OCR und Gemini laufen **nur für die Bilder dieses Buchs**; offene Bilder anderer Bücher bleiben liegen. Gemini fragt vor dem Senden (überspringen mit `--gemini-confirmed`); `--gemini-mode off` für nur OCR. |
| Speichern | sendet die neuen Fakten + Abdeckung dieses Buchs (und alles andere noch Wartende). Speicheradresse und `FEATURE_STORE_TOKEN` werden **vor** jeder Erfassung geprüft; `--no-push` erfasst und extrahiert nur. Ist der Speicher nicht erreichbar, bleiben die Fakten in der Warteschlange. |

Die Zusammenfassung listet auch die Vorschauen / Fachzeitschriften, in denen das Buch steht, mit ihren Daten, und
das Hervorhebungslabel, das VLB-TIX auf der Ergebniskarte über dem Titel zeigt („Werbeschwerpunkt",
„Weltbestseller", „Trendthema", „Bestsellerautor*in", „Sonderausgabe" ...). Es wird als Fakt `vlbtix_highlight`
gespeichert und nie als Titel genommen. Stehen mehr als Titel und Untertitel vor „von <Autor*in>", gelten auch
unbekannte kurze Zeilen davor als Labels; weitere Labels lassen sich in `config.json` ergänzen
(`"vlbtix_card_badges": ["…"]`). Dieselben Wörter in Bildern findet die Wortliste als `marketing_buzzword`. Ein
falscher Titel aus früheren Läufen wird beim nächsten Lauf des Buchs ersetzt.
Die Zusammenfassung sagt, ob der Besuch vor oder nach dem Erscheinungstermin lag: Nach dem Erscheinen können Sticker
wie „SPIEGEL Bestseller" Folge der Verkäufe sein und dürfen keine Merkmale vor dem Erscheinen werden.
Stoppt sauber mit `NEEDS_LOGIN`, wenn die VLB-TIX-Sitzung abgelaufen ist (dann selbst `vlbtix-login` ausführen).

### 4.14 Rohdaten für die zentrale Datenbank (`export-katalog`)
Eine JSON-Datei pro Katalogprodukt (Buchausgabe) für die zentrale MariaDB-Buchdatenbank: Kennungen (ISBN-13 = EAN,
ISBN-10, ASIN, VLB-TIX-Produkt-ID), Besuche, jedes Bild mit seiner Archivreferenz und den OCR-Textblöcken, und unter
jedem Bild bzw. jeder Seite seine **Befunde**. Jeder Fakt steht einmal da:
- ein Befund pro Attribut und Wert; haben OCR und Gemini auf einem Bild dasselbe gefunden, ist es ein Befund mit
  beiden Methoden in `found_by` (jede mit eigenem Zitat, eigener Evidenz und Version)
- ein Befund wiederholt nicht, was sein Bild, sein Besuch oder sein Buch schon trägt (ISBN, ASIN, Hash, Bild-URL,
  Produktseite, Besuchszeit, OCR-Rahmen und -Sicherheit); leere Felder entfallen
- Verarbeitungsvermerke (`ocr_word_count`, `gemini_no_findings` ...) sind die `checks` des Bildes, keine Befunde
- nur die neueste Wortliste / der neueste Prompt pro Bild oder Seite; `--all-versions` nimmt die älteren dazu
  (`current_version`)

Werte, Zitate und Evidenz bleiben unverändert: `restore_observations()` baut die gespeicherten Zeilen aus einer Datei
wieder auf (an allen 2.299 Büchern getestet: 49.260 Zeilen identisch). Bilddateien kommen einmal pro SHA-256 nach
`data\bildarchiv` (fester Link, also kein zusätzlicher Speicherplatz auf demselben Laufwerk). Der Export liest nur
die lokale Datenbank: kein Netzwerk, keine API-Kosten. In die zentrale MariaDB kommen die Daten mit `send-db`
(Abschnitt 4.18), das dieselben Dateien über den DB-Dienst liefert.
```bat
python -m bild_service export-katalog --asin 3498007122
python -m bild_service export-katalog --since 2026-12-01
python -m bild_service export-katalog --all
python -m bild_service export-katalog --all --all-versions
```
Deutscher Datenvertrag und Feldliste: `docs/datenvertrag_katalogprodukt.md`; JSON-Schema:
`docs/schema/katalogprodukt-v2.schema.json`.

### 4.15 Ein Buch per GET-Anfrage starten (`api_service runs`)
Eine kleine lokale API auf Ihrem PC: Eine GET-Anfrage mit ASIN, ISBN oder Titel startet den Workflow für dieses Buch
(VLB-TIX-Besuch, Bilder, OCR + Wortregeln, Gemini nach Bestätigung), speichert die Fakten in der lokalen Datenbank
und liefert sie als JSON im Format für die zentrale Datenbank (`katalogprodukt-v2`, Abschnitt 4.14). An den
Faktenspeicher wird nichts gesendet. Mit `&db=send` geht das Buch nach dem Lauf über den DB-Dienst in die zentrale
MariaDB (Abschnitt 4.18).

Einmal einrichten (FastAPI und uvicorn sind schon da, wenn Sie `deploy\featurestore\requirements-local.txt`
installiert haben):
```bat
pip install "fastapi>=0.115,<1" "uvicorn[standard]>=0.30,<1"
python -c "import secrets; print(secrets.token_urlsafe(32))"
setx RUN_API_TOKEN <der ausgegebene Wert>                    (dann ein neues CMD-Fenster öffnen)
```
Starten (Fenster A, offen lassen; Strg+C beendet sie):
```bat
python -m api_service runs                                    (http://127.0.0.1:8001, --port zum Ändern)
```
Benutzen (Fenster B, ein Browser auf `http://127.0.0.1:8001/docs` -> Authorize, oder curl):
```bat
curl -H "Authorization: Bearer %RUN_API_TOKEN%" "http://127.0.0.1:8001/v1/run-book?asin=3498007122&wait=true" > run.json
curl -H "Authorization: Bearer %RUN_API_TOKEN%" "http://127.0.0.1:8001/v1/run-book?asin=3498007122&gemini=confirmed&wait=true" > run.json
curl -H "Authorization: Bearer %RUN_API_TOKEN%" "http://127.0.0.1:8001/v1/run-book?title=Euch&author=Fallwickl"
curl -H "Authorization: Bearer %RUN_API_TOKEN%" "http://127.0.0.1:8001/v1/runs/<run_id>"
```

| Endpunkt | Liefert |
|---|---|
| `GET /v1/run-book?asin=…` (oder `isbn=…` oder `title=…&author=…`) | startet den Lauf. Sofort: `{run_id, status: "running", poll}` (HTTP 202). Mit `&wait=true`: das Ergebnis, wenn der Lauf fertig ist |
| `GET /v1/runs/{run_id}` | `running` oder das Ergebnis (auch nach einem Neustart des Servers) |
| `GET /v1/runs` | die Läufe seit dem Serverstart |
| `GET /v1/db-send?isbn=…` (oder `asin=…`) | ein Buch aus der lokalen Datenbank über den DB-Dienst in die zentrale MariaDB schreiben, ohne neuen Lauf (Abschnitt 4.18); `force=true`, `wait=false`, `images=false` |
| `GET /v1/health` | `{status, running}`, ohne Token |

Optionen von `run-book`: `gemini=confirmed` (auch Gemini; Standard nur OCR, weil niemand die Frage „Bilder senden?"
beantworten kann), `wait=true`, `pick=N` (Titelsuche mit mehreren Treffern), `force=true` (erneut laufen, obwohl das
Buch heute schon erfolgreich lief), `new_visit=true` (neuer VLB-TIX-Besuch, obwohl heute schon besucht), `timeout`
(Sekunden für wait), `db=send` (danach in die zentrale MariaDB schreiben; Ergebnis unter `db_service` in der Antwort;
Standard `db_service_auto_send` in config.json, normalerweise aus).

Das Ergebnis: `status` (`extracted` = fertig; `choose` = mehrere Bücher gefunden, mit der Liste `hits` - mit
`&pick=N` wiederholen; `needs_login` = mit `vlbtix-login` anmelden; `not_found`, `failed` mit `error`), `isbn13`,
`asin`, `steps` (Besuch, OCR, Gemini), `summary_text` (die run-book-Zusammenfassung), `new_in_this_run` (Anzahl und
`obs_key` der Fakten, die dieser Lauf ergänzt hat), `katalogprodukt` (alle aktuellen Fakten des Buchs, jeder einmal
mit jeder Methode, die ihn gefunden hat) und `files` (`outputs\run_book\<run_id>\run.json` und das JSON des Buchs).

Sicherheit: nur vom eigenen PC erreichbar (127.0.0.1); jeder Aufruf außer health braucht das Token im Header (nie in
der URL); immer nur ein Lauf - ein zweites Buch bekommt HTTP 409, dasselbe Buch erneut bekommt den laufenden Lauf
(oder den heutigen erfolgreichen). Nicht gleichzeitig `run-book` in einem CMD-Fenster starten: Beide brauchen das
VLB-TIX-Browserprofil.

### 4.16 Beschreibung aller Rohdaten (`export-transfer`)
Zur Planung der Tabellen und Spalten der zentralen Datenbank: eine Excel-Beschreibung von allem, was der
Bild-Workflow speichert, und wie. Liest nur die lokale Datenbank (kein Netzwerk, keine API-Kosten) und folgt dem
Exportformat aus Abschnitt 4.14 (neueste Versionen; `--all-versions` für alle).
```bat
python -m bild_service export-transfer                         (Beispielbuch: Fallwickl, falls vorhanden)
python -m bild_service export-transfer --example 3498007122
```
Schreibt `outputs\datentransfer\<Zeitstempel>\bild_rohdaten_beschreibung.xlsx` und `beispiel_<isbn13>.json`:

| Tabellenblatt | Inhalt |
|---|---|
| Übersicht | wo Daten gespeichert sind (Datenbank, Export, Bilddateien), die Datenebenen, Regeln, Summen |
| Struktur | die Blöcke (Buch, Besuche, Bilder, OCR, Checks, Befunde, Rohbeobachtungen …), wie viele, woran sie hängen |
| Felder | jedes Feld: Bedeutung, beobachteter Typ, Füllgrad, Anzahl verschiedener Werte, max. Länge, Min/Max, Beispiele |
| Attribute | jedes Attribut: Bedeutung, Herkunft (Wortliste, Gemini, Seite, manuelle Batches), Methoden, Werttyp, Anzahl, häufigste Werte, Beispielzitat |
| Werte | jedes Paar aus Attribut + Wert mit Anzahl und einem Beispielzitat |
| Evidenz | die Evidenz-Schlüssel pro Methode |
| Checks | welche Analysen die Bilder durchlaufen haben und wie oft sie nichts fanden |
| Lokale Tabellen | alle Tabellen und Spalten von `data\pipeline.db` mit Zeilenzahl, Rolle und wo sie im Export erscheinen |
| Beispiel … | ein Buch, eine Zeile pro Rohbeobachtung |

### 4.17 Docker: der Bild-Workflow für ein Teammitglied (`deploy/bild`)
Der ganze Workflow (bild_service + Lauf-Endpunkte) als ein Image; Konfiguration, Schlüssel, Browserprofil und alle
Daten bleiben in einem Host-Ordner (`BILD_HOME`). Die VLB-TIX-Anmeldung macht die Person selbst in einer
Browseransicht (`http://127.0.0.1:6080/vnc.html`). Schritt-für-Schritt-Anleitung: `deploy/bild/README.md`.
```bash
cd deploy/bild
cp .env.example .env                                   (RUN_API_TOKEN, VNC_PASSWORD, GEMINI_API_KEY eintragen)
docker compose build
docker compose run --rm --service-ports login          (einmalig: selbst bei VLB-TIX anmelden)
docker compose up -d api                               (Lauf-Endpunkte auf http://127.0.0.1:8001)
docker compose run --rm cli run-book --asin 3498007122 --no-push
docker compose run --rm cli selftest --require-api     (Abnahmetest: Browser, OCR, Wortliste, API; kein VLB-TIX-Besuch)
```
Die Paketversionen sind auf den getesteten Build festgelegt (`deploy/bild/constraints.txt`). Betrieb auf einem
Linux-Server (SSH-Tunnel, eigene VLB-TIX-Anmeldung, leerer Start): Abschnitt „Betrieb auf einem Linux-Server" in
`deploy/bild/README.md`. `python -m bild_service selftest` funktioniert auch in einer PC-Installation (dann sind
Versionsabweichungen nur WARNUNGEN).

### 4.18 In die zentrale MariaDB schreiben (`send-db`)
Der Bild-Workflow verbindet sich nie selbst mit MariaDB. Er schickt HTTP-Anfragen an den **DB-Dienst** (BAI), der als
Einziger schreibt (Anleitung „Bild-Extraktion → MariaDB: DB service integration guide"). Pro Buchausgabe drei Schritte:

| Schritt | Aufruf | Was passiert |
|---|---|---|
| 1. Bilder hochladen | `POST /api/v1/files` | nur Bilder mit Freigabe (`rights_note` enthält `basis: approved`), jede Datei einmal pro SHA-256; Bilder mit `basis: Testing …` werden **nie** hochgeladen und gehen mit `archive_allowed: false` in die Lieferung |
| 2. Lieferung senden | `POST /api/v1/ingestions` | Umschlag `1.0` + `katalogprodukt-v2` (die Datei aus Abschnitt 4.14), Schlüssel `bild_<run_id>_<isbn13>` |
| 3. Ergebnis abwarten | `GET /api/v1/ingestions/{submission_id}` | alle 2 Sekunden, bis `IMPORTED`, `PARTIAL`, `QUARANTINED` oder `FAILED` (höchstens `db_service_wait_s`, Standard 120 s) |

Die Lieferung ist die Exportdatei, in der die Felder wieder stehen, die der Dienst pro Eintrag liest (`collected_at`,
die vollständige Evidenz, `evidence_type`, der OCR-Volltext); dazu `ean` (= ISBN-13). Werte, Zitate und Evidenz
bleiben unverändert, nichts wird erfunden; Autor*innen gehen so, wie VLB-TIX sie zeigt (meist schon „Nachname, Vorname";
der Dienst markiert unklare Namen mit `AUTHOR_FIELD_AMBIGUOUS`). Lokale Felder (Archivpfad, Exportzeit) entfallen.

Einmal einrichten: den Schlüssel des Bild-Workflows (beim DB-Dienst in `secrets\client_keys.env`, Eintrag
`BAI_KEY_BILD_EXTRAKTION`) als Umgebungsvariable setzen - nie in config.json, Code, Chat oder Log:
```bat
setx BAI_KEY_BILD_EXTRAKTION <Schlüssel>                       (dann ein neues CMD-Fenster öffnen)
python -m bild_service selftest                                (Zeile „DB-Dienst … erreichbar, Schlüssel angenommen")
```
Senden:
```bat
python -m bild_service send-db --isbn 9783498007126 --dry-run   (nur bauen + prüfen, nach outputs\db_service\<Lauf>\lieferungen)
python -m bild_service send-db --isbn 9783498007126             (ein Buch; zuerst so testen und processing_summary prüfen)
python -m bild_service send-db --since 2026-12-01               (alles mit neuen Besuchen/Fakten seit diesem Datum)
python -m bild_service send-db --all                            (alles; schon Importiertes ohne Änderung wird übersprungen)
python -m bild_service send-db --check-open                     (was aus Lieferungen mit RECEIVED/PROCESSING wurde)
```
Optionen: `--asin`, `--no-images` (keine Bilder hochladen), `--no-wait`, `--force` (auch unveränderte Bücher),
`--save-json` (jede gesendete Lieferung ablegen), `--limit N`, `--url` (Standard: `BAI_URL`, sonst `db_service_url`
in config.json, sonst `http://127.0.0.1:8000`; im Container `http://host.docker.internal:8000`).

Ergebnis pro Buch (Zusammenfassung und `outputs\db_service\<Lauf>\report.json`; lokal in der Tabelle
`db_service_deliveries`): `IMPORTED` (alles drin), `PARTIAL` (Buch drin, Teile zurückgestellt: `processing_summary.
deferred_items` lesen und an der Quelle korrigieren), `QUARANTINED` (Struktur ungültig: `errors` lesen, korrigieren,
neu senden), `FAILED` (technischer Fehler beim Dienst: dem Betreiber die `submission_id` melden), `UNCHANGED` (dieselben
Daten schon importiert, nichts gesendet), `ERROR` (Dienst antwortete nicht, z. B. beim Bild-Upload; beim nächsten
Mal erneut), `CONFLICT` (Lieferschlüssel mit anderem Inhalt schon benutzt). Ein erneutes Senden nach einer
Zeitüberschreitung ist sicher (der Dienst antwortet mit `replay`). Antwortet der Dienst bei drei Büchern hintereinander
nicht, bricht der Lauf ab.

Freigabe der Bilder: Die `rights_note` jedes Bildes hält die Grundlage zum Zeitpunkt des Downloads fest (der Text aus
`vlbtix_permission_reference`); ein erneuter Besuch ändert sie nicht. Gilt die Freigabe auch für früher gespeicherte
Bilder (z. B. „basis: Testing only … approval pending"), setzt `approve-images` sie auf `basis: approved` (Abschnitt
bleibt; alte Notiz, Referenz und Zeitpunkt je Zeile in der Tabelle `image_rights_changes`). Danach lädt `send-db` sie
mit hoch; schon gelieferte Bücher werden neu geliefert, weil sich ihre Daten geändert haben.
```bat
python -m bild_service approve-images --reference "<wer, wann, Ticket/E-Mail>" --dry-run
python -m bild_service approve-images --reference "<wer, wann, Ticket/E-Mail>"
```

Sicherheit: Der Schlüssel kommt nur aus der Umgebungsvariablen und steht in keiner Ausgabe; http nur zu diesem Rechner
bzw. dem Docker-Host (andere Rechner nur mit `db_service_allow_http` oder `BAI_ALLOW_HTTP=1`, sonst https);
Weiterleitungen werden nicht verfolgt. Automatisch wird nichts gesendet: nur mit `send-db`, `db=send` oder
`"db_service_auto_send": true`.

### 4.7 Ausgaben (`outputs\`)
Tabellen für Menschen werden als formatierte **Excel-Dateien (.xlsx)** geschrieben; die passenden `.csv`-Dateien
nutzen `;` als Trennzeichen, damit deutsches Excel sie in Spalten öffnet (`"csv_delimiter": ","` in `config.json`
für englisches Excel oder andere Werkzeuge). Die Prüfung in `outputs\category_review.xlsx` bearbeiten und
`apply-review` ohne Argumente ausführen.

| Datei | Inhalt |
|---|---|
| `image_manifest.csv` | jedes Bild: ISBN, Bild-ID, Quell-URL/-Seite, Hash, Größe, Rechtehinweis, Status |
| `image_findings.jsonl` | ein Befund pro Zeile mit ISBN, Bild-ID, Evidenz, Evidenztyp, Kategorie |
| `category_candidates.json` | ChatGPT-Vorschlag + aus den Daten berechnete Zahlen + Lücken/Konflikte |
| `image_taxonomy.json` | freigegebene, versionierte Taxonomie mit Attributzuordnung und Prüfentscheidungen |
| `book_image_features.csv` | eine Zeile pro ISBN; Anzahl pro freigegebener (Unter-)Kategorie — bereit zum Zusammenführen |
| `processing_report.json` | Fortschritt & Statuszahlen |

Die Bild-Taxonomie steht für sich, sodass sie später über `attribute_mapping` / Kategorieschlüssel mit der
Text-Taxonomie des Kollegen zusammengeführt werden kann.

---

## 5. Alle Befehle

```bat
python -m bild_service init
python -m bild_service import-books "Weekly Book Release - 30.11.2026.xlsx" [--sheet Overview] [--dry-run]
python -m bild_service import-image-urls input\image_urls.csv [--dry-run]
python -m bild_service import-local-images input\delivered_images.csv [--dry-run]
python -m bild_service collect --limit 20 [--concurrency 2] [--dry-run]
python -m bild_service retry-failed [--include-rejected]
python -m bild_service vlbtix-login [--url https://...]        (optional, standardmäßig aus)
python -m bild_service discover-vlbtix [--limit 20] [--isbn EAN] [--dry-run] [--debug] [--retry-not-found] [--refresh]
python -m bild_service discover-vlbtix --isbn-file <eans.txt> [--workers 3] [--limit N]
python -m bild_service collection-report
python -m bild_service relations-report
python -m bild_service remove-demo-books
python -m bild_service prune-icons [--dry-run]
python -m bild_service prune-card-images [--dry-run]
python -m bild_service remove-images --isbn EAN --ids img_002 img_003
python -m bild_service vlbtix-logout
python -m bild_service prepare-batch --books 10 [--max-images 20] [--dry-run] [--sample] [--per-book 3] [--count 20]
python -m bild_service sample-books <weekly.xlsx> [--size 150 | --quota Top=35,...] [--seed 42] [--replace] [--dry-run]
python -m bild_service sample-report
python -m bild_service discover-vlbtix --sample
python -m bild_service release-batch batch_001
python -m bild_service import-results chatgpt_results\batch_001.json [--batch batch_001] [--correction]
python -m bild_service push-observations [--dry-run] [--to-file] [--limit N] [--retry-rejected] [--url http://127.0.0.1:8000] [--resend-all]
python -m bild_service export-katalog (--asin ASIN | --isbn EAN | --since JJJJ-MM-TT | --all) [--out ORDNER] [--no-images] [--all-versions]
python -m bild_service export-transfer [--example ISBN_ODER_ASIN] [--out ORDNER] [--all-versions]
python -m bild_service send-db (--asin ASIN | --isbn EAN | --since JJJJ-MM-TT | --all) [--dry-run] [--no-images] [--no-wait] [--force] [--save-json] [--limit N] [--url URL]
python -m bild_service send-db --check-open                (Schlüssel BAI_KEY_BILD_EXTRAKTION; Abschnitt 4.18)
python -m bild_service approve-images --reference "<wer, wann, Ticket>" [--isbn EAN] [--dry-run]   (Abschnitt 4.18)
python -m bild_service run-book (--asin ASIN | --isbn EAN | "<Titel>" [--author NAME] [--pick N]) [--force-visit | --no-visit] [--gemini-mode ...] [--gemini-confirmed] [--no-push] [--url URL]
python -m bild_service selftest [--api URL] [--require-api]        (Abnahmetest; Exit-Code 1 bei FEHLER)
python -m api_service runs [--port 8001]                   (GET /v1/run-book?asin=... ; Token RUN_API_TOKEN)
python -m api_service featurestore serve-local [--port 8000] [--reset] | create-token --local … | list-tokens --local
python -m bild_service test-book "<Titel>" [--author NAME] [--isbn EAN] [--pick N] [--gemini-mode off|ambiguous_only|all_relevant] [--gemini-confirmed] [--debug]
python -m bild_service extract-gemini (--batch batch_001 | --all-prepared) [--limit N] [--dry-run] [--trial] [--yes]   (optional, standardmäßig aus)
python -m bild_service compare-extractions chatgpt_results\_trial\<Datei>.json
python -m bild_service export-findings
python -m bild_service import-taxonomy outputs\proposed_taxonomy.json
python -m bild_service apply-review outputs\category_review.csv [--approve-pending]
python -m bild_service export
python -m bild_service status
```
Mit `-v` gibt es eine ausführliche Konsolenausgabe. Vollständiges Protokoll: `logs\pipeline.log`.

---

## 6. Optionaler angemeldeter VLB-TIX-Collector

**Stand: umgesetzt, aber nicht gegen die echte VLB-TIX-Seite getestet; es werden keine VLB-TIX-Endpunkte oder
Seitenstrukturen vorausgesetzt.** Er funktioniert nur, wenn *beides* in `config.json` gesetzt ist:

```json
"vlbtix_live_enabled": true,
"vlbtix_permission_reference": "Freigegeben von <Name>, <Datum>, Ticket/E-Mail <Ref>",
"vlbtix_allowed_page_domains": ["<VLB-TIX-Host>"],
"vlbtix_login_url": "https://<VLB-TIX-Host>/<Anmeldeseite>",
"allowed_domains": ["<Bild-Host(s) der Produktseiten>"]
```

Erst setzen, wenn die Freigaben für die VLB-TIX-Automatisierung **und** die Datennutzung schriftlich bestätigt sind.

So funktioniert die Anmeldung — keine Passwörter in Code, Konfiguration oder Logs:
```bat
python -m pip install playwright
python -m playwright install chromium
python -m bild_service vlbtix-login
```
1. Ein **sichtbares** Chromium-Fenster öffnet sich mit einem eigenen Profil (`.auth\vlbtix_profile`).
2. **Sie** melden sich an, inklusive MFA. Das Programm tippt und klickt nichts.
3. Zurück in CMD und Enter drücken. Die Sitzung bleibt in diesem Profil.

Spätere Läufe nutzen das Profil ohne sichtbares Fenster:
```bat
python -m bild_service discover-vlbtix --limit 20
python -m bild_service collect --limit 20
```
**Jedes Buch finden (per EAN) — VLB-TIX:** VLB-TIX kodiert seine Suche „Produkte finden" im `qp=`-Teil der Adresse
(Suchbegriff, ein Backlist-Kennzeichen und die Seitengröße, komprimiert). Die Pipeline baut diese Adresse für jede EAN
selbst, also verwenden:
```json
"vlbtix_search_url_template": "https://www.vlbtix.de/app/products?qp={qp}"
```
Sie sucht zuerst unter den aktuellen Titeln und, wenn das Buch dort nicht ist, in der Backlist
(`vlbtix_search_backlist_fallback`). Sie öffnet das Ergebnis mit dieser EAN (Link oder Klick) und prüft die EAN auf
der Buchseite. ASINs sind in VLB-TIX nicht suchbar; jedes Buch wird über seine EAN gesucht (ISBN-10-ASINs wurden
schon beim Import in EANs umgerechnet).

Andere Seiten: EINES davon setzen
- `vlbtix_search_url_template` — die VLB-TIX-Suchadresse mit der EAN ersetzt durch `{isbn}` (einmal von Hand suchen,
  Adresszeile kopieren, EAN ersetzen). Der Collector sucht jede EAN und folgt dem Ergebnis, dessen Link/Ergebnisfeld
  diese EAN enthält, oder
- `vlbtix_product_url_template` — wenn Buchseiten die ISBN in ihrer Adresse haben.

Bevor ein Bild genommen wird, prüft der Collector, dass die Buchseite **dieselbe EAN/ISBN zeigt**; sonst wird das
Buch übersprungen und unter `not_found` gelistet (nie falsch zugeordnet). Bilder werden nie von der
Suchergebnisseite selbst genommen. ASINs sind Amazon-Codes und werden für VLB-TIX nicht verwendet (ISBN-10-ASINs sind
beim Import schon in EANs umgerechnet).

**Herunterladen:** `discover-vlbtix` lädt die gewählten Bilder sofort innerhalb der angemeldeten Sitzung herunter
(VLB-Bildadressen tragen ein kurzlebiges `access_token`). Tokens werden aus jeder Adresse entfernt, bevor sie
gespeichert, protokolliert oder exportiert wird. Bilder im Block eines anderen Produkts (z. B. „Referenztitel"),
Social-Media-Linksymbole (Instagram-/TikTok-/…-Logos, siehe `vlbtix_skip_icon_names`) und Vorschaubilder kleiner als
`vlbtix_min_image_edge` (200 px) werden übersprungen. `python -m bild_service prune-icons` entfernt Symbole, die eine
frühere Version gespeichert hat (verschoben nach `data\_removed`). Fertige Bücher werden beim nächsten Lauf
übersprungen; Bücher mit fehlgeschlagenen Downloads werden automatisch wiederholt; `--retry-not-found` prüft nicht
gefundene Bücher erneut.

Prüfen, was gespeichert wurde:
```bat
python -m bild_service collection-report
```
→ `outputs\collection_report.xlsx` mit den Tabellenblättern **Summary**, **Books** (eine Zeile pro Buch:
VLB-TIX-Status, gespeicherte/fehlgeschlagene/abgelehnte Bilder, Buchseite), **Images** (eine Zeile pro gespeichertem
Bild: Datei, Größe, Seitenabschnitt, Quell-URL ohne Token) und **Problems** (fehlgeschlagene/abgelehnte Downloads).
Die Bilder liegen in `data\images\<EAN>\`.

`discover-vlbtix` öffnet die Seite jedes Buchs (aus `source_ref` oder den Vorlagen oben), sammelt allgemeine
Bildverweise, behält nur freigegebene Bild-Hosts und registriert sie. `collect` lädt sie mit denselben
Sicherheitsprüfungen herunter und nutzt die Sitzungs-Cookies nur für freigegebene Hosts.

Läuft die Sitzung ab (Anmeldeseite oder Passwortfeld erkannt) oder erscheint eine Zugriff-verweigert-/CAPTCHA-Seite,
**stoppt** die Erfassung und fordert Sie auf, `vlbtix-login` erneut auszuführen. Sie füllt nie Anmeldeformulare aus,
umgeht nie MFA/CAPTCHAs und versucht nie, Sperren zu umgehen. Seiten werden höchstens alle 3 s besucht.

**Parallele Erfassung (schneller):** `--workers 3` lässt 3 Worker gleichzeitig laufen (2-4 erlaubt,
`vlbtix_max_workers`). Sie melden sich weiterhin einmal selbst an (`vlbtix-login`). Der Lauf öffnet Ihr Profil in
EINEM Browser ohne Fenster und prüft zuerst, ob die Sitzung noch gültig ist (sonst stoppt er vor dem ersten Buch:
`vlbtix-login` ausführen). Jeder Worker bekommt einen eigenen Tab in diesem Browser, alle teilen sich also eine
Anmeldesitzung, und eine von der Website erneuerte Sitzung bleibt in Ihrem Profil erhalten. Die Tabs werden über einen
lokalen DevTools-Port auf 127.0.0.1 erreicht, den es nur während des Laufs gibt. Jeder Worker hält die 3-s-Pause
zwischen Seiten und dieselben Stoppregeln ein: Trifft ein Worker auf eine abgelaufene Sitzung, eine
Zugriff-verweigert- oder CAPTCHA-Seite, stoppen alle Worker nach ihrem aktuellen Buch - nichts wird umgangen - und
„nicht gefunden"-Ergebnisse der 10 Minuten vor so einem Stopp werden zurückgesetzt, damit sie erneut geprüft werden.
Strg+C stoppt alle Worker sauber. Der Fortschritt (Bücher, gefunden, Bilder, verbleibende Minuten) wird jede Minute
ausgegeben; die Worker-Logs liegen in `logs\vlbtix_parallel_<Zeit>\`. Derselbe Befehl erneut macht mit den noch
nicht erledigten Büchern weiter.
```bat
python -m bild_service discover-vlbtix --isbn-file outputs\remaining_eans_2026-11-26.txt --workers 3
```
`--isbn-file` nimmt eine EAN pro Zeile; bereits geprüfte Bücher werden übersprungen. `--dry-run` funktioniert nur
ohne `--workers`. Massenläufe starten nicht, solange `vlbtix_permission_reference` noch „testing" oder „pending"
sagt: zuerst die bestätigte Freigabe eintragen, die diese Bücher abdeckt.

Der Profilordner enthält Sitzungs-Cookies — wie ein Passwort behandeln. Er wird von git ignoriert; nicht kopieren
oder weitergeben. Am Projektende mit `python -m bild_service vlbtix-logout` löschen. Den Ort ändern mit
`set VLBTIX_PROFILE_DIR=C:\secure\vlbtix_profile`.

---

## 7. Sicherheit & Compliance

Umgesetzt:
- Nur HTTPS; Freigabeliste für Domains (standardmäßig leer); keine IP-Adressen, localhost, `.internal` oder
  Metadaten-Hosts; jedes DNS-Ergebnis muss öffentlich sein (blockiert 10.x, 192.168.x, 169.254.169.254, private
  IPv6-Bereiche); jede Weiterleitung wird erneut geprüft; höchstens 3 Weiterleitungen; nur Standardports.
- Größengrenze für Downloads (Header + gestreamte Byteanzahl), Prüfung des Content-Type, Zeitlimits, Ratenlimit pro
  Host, Wiederholungen mit Backoff und `Retry-After`, einstellbare Parallelität (max. 16).
- Pillow-Prüfung: Formatfreigabeliste (JPEG/PNG/WEBP/GIF), Mindest-/Höchstmaße, Schutz vor Dekompressionsbomben,
  Erkennung abgeschnittener/beschädigter Dateien. Heruntergeladene Inhalte werden nie ausgeführt.
- Dateinamen werden erzeugt (`img_001.jpg`), nie aus dem Web übernommen; Prüfungen gegen Pfadausbrüche; reservierte
  Windows-Namen gesperrt.
- ChatGPT-Rohausgaben werden schreibgeschützt archiviert und in SQLite gespeichert; Korrekturen ersetzen, löschen nie.
- CSV-Exporte entschärfen Excel-Formeleinschleusung (`=`, `+`, `-`, `@`).
- Prompts weisen ChatGPT an, Text in Bildern als Daten zu behandeln, nicht als Anweisungen; keine
  Gesichtserkennung; keine Ableitung sensibler Merkmale; Fakten und Deutungen getrennt.
- Geheimnisse nie in der Konfiguration; ein Logfilter maskiert `token=`, `password=` usw.; `.gitignore` schließt
  `.auth/`, `.env`, Bilder, DB, Batches, Ergebnisse und Ausgaben aus.

Ihre Verantwortung vor echten Daten:
- [ ] Lizenz-/Nutzungsrechte für das Herunterladen und Aufbewahren von VLB-TIX-/Verlagsbildern bestätigen.
- [ ] Bestätigen, dass VLB-TIX den automatisierten Zugriff mit Ihrem Konto erlaubt (bei Nutzung von Abschnitt 6).
- [ ] Freigabe von IT/Recht für das Hochladen lizenzierter Bilder zu ChatGPT; den von der Firma freigegebenen
      Arbeitsbereich mit ausgeschaltetem Training auf Ihren Daten nutzen.
- [ ] Aufbewahrung festlegen: z. B. `data\images` und `batches\` nach dem Projekt löschen; nur `outputs\` und die DB
      behalten, wenn erlaubt.
- [ ] Den Projektordner an einem Ort halten, auf den nur Sie (oder das Team) zugreifen können.

---

## 8. Hinweise zur Skalierung (Richtung 100.000 Bücher)

- Schon vorhanden: inkrementelle Importe (100.000 ISBNs in wenigen Sekunden importiert — getestet), Downloads direkt
  auf die Festplatte, dauerhafter Status pro Element, fortsetzbare Stufen, Duplikaterkennung, Ratenlimits,
  Wiederholungen.
- Der manuelle ChatGPT-Upload skaliert **nicht** auf 100.000 Bücher (~5–10.000 Batches). Der nächste Schritt ist ein
  automatischer Analysator nach `bild_service.analysis.ImageAnalyzer`, der dasselbe JSON schreibt, das
  `import-results` schon prüft.
- Austauschpunkte: `storage.LocalStorage` → S3-kompatible Klasse; `db.connect` → PostgreSQL;
  `collector.collect` → Worker-Warteschlange. Im MVP nicht gebaut.

## 9. Ordnerstruktur
```
vlb.tix\
  src\bild_service\    der Workflow (kein HTTP-Code): cli, books, collector, images, security, storage, selftest,
                       sources\ (VLB-TIX), evidence\ (OCR, Wortregeln, Gemini, Befunde, run-book, export-katalog),
                       batches, results, taxonomy, export, analysis\
  src\api_service\     alle Endpunkte: runs.py (GET /v1/run-book …), featurestore\ (Faktenspeicher-API + SQL-Migrationen)
  deploy\featurestore\ Betrieb des Faktenspeichers auf einem Server: Dockerfile, docker-compose.yml, Anforderungen, Beispiele, README
  deploy\bild\         der Bild-Workflow in Docker: Dockerfile, docker-compose.yml, Startskript, Konfigurationsbeispiel, constraints.txt, README
  prompts\             image_extraction.txt, category_discovery.txt, category_reconciliation.txt
  input\               books.csv, image_urls.csv (Vorlagen)
  data\                pipeline.db, images\<ISBN>\..., image_manifest.csv   (von git ignoriert)
  data\test_runs\      ein Ordner pro test-book-Lauf (eigene Datenbank + Bilder) (von git ignoriert)
  batches\             batch_001\ ...                                       (von git ignoriert)
  chatgpt_results\     Ihre gespeicherten JSONs + _archive\ + _reports\     (von git ignoriert)
  outputs\             endgültige Dateien                                   (von git ignoriert)
  tests\               pytest-Suite (synthetisch, offline)
  tools\               make_demo_data.py
```

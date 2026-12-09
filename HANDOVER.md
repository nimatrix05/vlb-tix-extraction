# Übergabe für Teammitglieder (Stand: 18.11.2026)

Dieses Repository enthält den **Bild**-Teil des VLB-TIX-Merkmalsprojekts. Die Textextraktion (Klappentexte,
Beschreibungen, Metadatentexte) ist ein eigener Teil, der an dasselbe Datenmodell andocken soll, damit das
Merkmalsverzeichnis beides verbinden kann. Vollständige Befehlsreferenz: `README.md`.

## Was NICHT in git ist (und warum)

| Nicht in git | Grund | Wie man es bekommt |
|---|---|---|
| `data/` (SQLite-DB, heruntergeladene Bilder) | lizenzierte VLB-TIX-Bilder, groß | Kopie von `data/pipeline.db` auf dem gemeinsamen Laufwerk (Bilder nur bei Bedarf und mit Freigabe) |
| `outputs/`, `batches/`, `chatgpt_results/` | erzeugte Dateien / Extraktionsergebnisse | gemeinsames Laufwerk (Excel-Berichte) |
| `*.xlsx` (z. B. Weekly Book Release) | interne Bestell- und Prognosedaten | bei der Projektverantwortlichen anfragen |
| `config.json` | lokale Einstellungen inkl. Freigabereferenz | `config.example.json` -> `config.json` kopieren |
| `.auth/` | persönliche VLB-TIX-Browsersitzung | nie weitergeben - selbst anmelden (`vlbtix-login`) |

## Einrichtung (Windows-CMD)

```cmd
git clone <repo-url> vlb.tix
cd vlb.tix
py -3.12 -m venv .venv
.venv\Scripts\activate.bat
python -m pip install -r requirements.txt
copy config.example.json config.json
python -m pytest -q
```

Die gemeinsame `pipeline.db` nach `data\` legen, um mit den echten Büchern, Befunden und Merkmalen zu arbeiten.
Den Bild-Workflow als Docker-Container betreiben: `deploy/bild/README.md`.
In die zentrale MariaDB schreibt der Workflow nur über den DB-Dienst (`send-db`, README Abschnitt 4.18); dafür
braucht jede Person den Schlüssel `BAI_KEY_BILD_EXTRAKTION` als Umgebungsvariable (nie in git oder `config.json`).

## Wie der Bild-Teil funktioniert

```
Wöchentliche Excel-Liste -> import-books -> books
sample-books (geschichtet, 500) -> discover-vlbtix --sample -> Bilder (+ VLB-TIX-Verknüpfungen, Reihen, Vorschauen)
prepare-batch -> LLM-Extraktion (ChatGPT / Claude) -> import-results -> extractions + findings
export-findings / import-taxonomy / apply-review -> Kategorien (Taxonomie v3.6: 15 Kategorien, 59 Unterkategorien)
build-features -> feature_dictionary.xlsx + model_features_*.csv (65 Merkmale pro Buch, mit Zeitstempeln)
```

Wichtige Tabellen (`src/bild_service/db.py`):

- `books` (isbn13 = EAN ist überall der Schlüssel), `book_vlbtix_info`, `product_relations`, `preview_memberships`
- `images`, `extractions` (eine pro Bild und Import), `findings` (isbn13, image_id, attribute, value, evidence,
  evidence_type)
- `taxonomy_versions`, `attribute_mappings` (Attribut -> Kategorie/Unterkategorie)
- `feature_runs`, `book_features` (Wert + first_seen_at / observed_at / extracted_at / computed_at pro Buch und
  Merkmal)
- `sample_books` (die Discovery-Stichprobe; das Verkaufsband dient nur der Stichprobe und dem Abdeckungsbericht)

## Wo die Textextraktion andocken kann (Vorschlag)

1. **Textbefunde in derselben Form speichern** wie Bildbefunde: `isbn13, source, attribute, value, evidence,
   evidence_type`. Vorgeschlagen werden neue Tabellen `text_sources` (woher der Text kam, wann er erfasst wurde) und
   `text_findings`, statt sie in `findings` zu zwängen (dort ist eine image_id Pflicht).
2. **Den Attributwortschatz wiederverwenden**, wo sich Bedeutungen überschneiden (z. B. `bestseller_label`,
   `award_name`, `review_quote`, `genre_label`, `target_audience_signal`, `series_label`) - siehe
   `outputs/category_list_v3.6.xlsx` (Tabellenblatt „Attribute map") oder `outputs/proposed_taxonomy_v3.json`.
3. **Merkmale**: Jedes Merkmal in `src/bild_service/features.py` nennt die Attribute, die es liest. Textbefunde können
   dieselben Merkmale speisen (z. B. `priority_level`, `is_debut`, `has_media_tie_in`) oder neue, reine Textmerkmale.
   Dieselben Regeln beibehalten: Wert pro Buch, Bewertung `before_release`, Zeitstempel, wann die Quelle erfasst
   wurde.
4. **Vor dem Erscheinen**: festhalten, wann der Text erfasst und, falls bekannt, wann er veröffentlicht wurde - erst
   das macht ein Merkmal für Vorhersagen nutzbar.
5. Tests neben den vorhandenen ergänzen (`tests/`), ohne Netzwerk und ohne bezahlte API-Aufrufe in Tests.

## Konventionen

- Python 3.12, Standardbibliothek + httpx, Pillow, openpyxl (Playwright nur für den optionalen VLB-TIX-Collector).
- Alle Texte für Menschen (Anleitungen, Hilfe, Meldungen, Berichte) auf Deutsch; technische Namen (JSON-Felder,
  Attribute, Statuscodes, Befehle, Endpunkte) und Code-Kommentare auf Englisch.
- Keine Geheimnisse in Code oder git; Geheimnisse nur über Umgebungsvariablen. Tokens nie in Logs ausgeben.
- CSV-Dateien nutzen `;`. Excel-Ausgabe über `util.write_xlsx` (formatiert, keine Formeln).
- Auf einem Branch arbeiten (`feature/text-extraction`) und einen Pull Request nach `main` stellen.

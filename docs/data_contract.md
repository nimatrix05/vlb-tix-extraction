# Gemeinsamer Beobachtungsvertrag (Bild-Extraktor <-> Seiten-Snapshot-Workflow)

Beide Workflows bleiben getrennt. Sie tauschen Fakten als **Beobachtungen** aus, eine Zeile pro Fakt, in CSV (`;`
oder `,`) oder JSON (eine Liste oder `{"observations": [...]}`). Import mit:

    python -m bild_service import-observations <Datei>

| Spalte | Pflicht | Bedeutung |
|---|---|---|
| asin | asin oder isbn | ASIN als Text (führende Nullen / abschließendes X behalten) |
| isbn | asin oder isbn | EAN/ISBN-13 oder ISBN-10 als Text |
| source_type | ja | vlbtix_page_text, vlbtix_page_snapshot, vlbtix_structured_field (vlbtix_image für Bilder) |
| source_id | nein | Kennung des Snapshots / Datensatzes im anderen Workflow |
| source_url | nein | Seite, von der der Fakt gelesen wurde |
| collected_at | nein | wann die Quelle heruntergeladen wurde (ISO 8601, UTC) |
| source_available_at | nein | frühester belastbarer Zeitpunkt, an dem der Fakt öffentlich war; bestimmt die DATUM-Grenze |
| attribute | ja | snake_case-Name des Fakts, z. B. `publisher_priority_label`, `reading_motive_main` |
| value | ja | Text, Zahl, true/false oder JSON |
| evidence_text | nein | genauer Text, aus dem der Fakt stammt |
| reference_level | nein | current_book, author, earlier_book, series, comparison_title, publisher, other, unknown |
| extraction_method | nein | wie der andere Workflow ihn gewonnen hat (z. B. `page_parser`) |
| review_status | nein | candidate (Standard), verified, rejected |
| schema_version | nein | `obs-contract-v1` |

Regeln beim Import:

- Zeilen, deren ASIN/ISBN nicht in der Buchliste steht, landen in `outputs/observations_unresolved_ids.csv`;
  ungültige Zeilen in `outputs/observations_invalid_rows.csv`. Dieselbe Datei zweimal zu importieren fügt nichts hinzu.
- Derselbe Fakt aus dem Bild und von der Seite (gleiches Buch, Attribut und Wert) bekommt denselben `logical_key`:
  beide Quellen bleiben erhalten, Merkmale zählen ihn einmal.
- Verschiedene Werte für ein einwertiges Attribut aus verschiedenen Quellen werden als Konflikte gelistet, nie
  stillschweigend überschrieben.
- Ein Fakt wird für ein DATUM nur verwendet, wenn `source_available_at` (sonst `collected_at`) an oder vor diesem
  Datum liegt.

Beispiel (erfunden):

```csv
asin;isbn;source_type;source_id;source_url;collected_at;source_available_at;attribute;value;evidence_text;reference_level;extraction_method;review_status;schema_version
3999910006;;vlbtix_page_text;snap1;https://www.vlbtix.de/app/products/x;2026-11-17T08:00:00Z;2026-11-17;reading_motive_main;Entspannen;Haupt-Lesemotiv: Entspannen;current_book;page_parser;candidate;obs-contract-v1
```

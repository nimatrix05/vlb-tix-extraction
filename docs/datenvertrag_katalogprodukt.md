# Datenvertrag: Katalogprodukt-JSON (`katalogprodukt-v2`)

Der Bild-Workflow übergibt seine Rohdaten als **eine JSON-Datei je Katalogprodukt (Buchausgabe)**. Der DB-Dienst
(BAI) prüft sie, ordnet sie den Produkten der zentralen MariaDB-Datenbank zu, dedupliziert und speichert sie. Der
Workflow selbst enthält keinen Datenbankcode: `send-db` (README, Abschnitt 4.18) schickt jede Datei als Lieferung an
den DB-Dienst, mit den hier ausgelassenen Wiederholungen wieder eingesetzt, wo der Dienst sie pro Eintrag liest
(`collected_at`, vollständige Evidenz, `evidence_type`, OCR-`full_text`), ohne lokale Felder (`storage_ref`,
`archive_status`, `export`) und mit `archive_allowed` je Bild (nur `basis: approved` = freigegeben).

```bat
python -m bild_service export-katalog --asin 3498007122            (eine oder mehrere Buchausgaben, --asin/--isbn wiederholbar)
python -m bild_service export-katalog --since 2026-12-01           (neue Besuche oder Beobachtungen seit Datum)
python -m bild_service export-katalog --all                        (alle Buchausgaben mit Besuch oder Beobachtung)
python -m bild_service export-katalog --all --all-versions         (dazu ältere Wortlisten- und Prompt-Versionen)
```

Optionen: `--out <Ordner>` (Standard `outputs\katalog_export\<Zeitstempel>`), `--no-images` (keine Bilder ins Archiv),
`--all-versions` (siehe Versionen). Der Export liest nur die lokale Datenbank: keine Netzwerkzugriffe, keine
API-Kosten, keine Änderung an den Daten.

## Grundsatz: jede Angabe genau einmal

- **Ein Befund je Quelle, Attribut und Wert.** Haben mehrere Methoden dasselbe gefunden (z. B. OCR und Gemini
  „newsletter“ auf demselben Bild), ist es ein Befund mit mehreren Einträgen in `found_by`, jeder mit eigenem
  Rohtext, eigener Evidenz und Version. Gleich heißt: gleiches Attribut und gleicher Wert (Groß-/Kleinschreibung
  egal); weicht die Schreibweise eines Eintrags ab, steht sein eigener `value` im Eintrag.
- **Keine Wiederholung der übergeordneten Ebene.** Fehlt ein Feld in einem Eintrag, gilt der Wert der Quelle bzw.
  des Befunds (Tabelle unten). Steht es da, weicht es ab – auch ein ausdrückliches `null`.
- **Leere Felder entfallen** (`null`, leerer Text, leere Liste). Fehlend heißt „kein Wert gespeichert“.
- **Verarbeitungsvermerke sind keine Befunde.** `ocr_word_count`, `gemini_no_findings`, `gemini_no_accounts`,
  `image_unreadable` stehen als `checks` beim Bild.
- **Werte, Rohtexte und Evidenzen bleiben unverändert.** `restore_observations()` (in
  `src/bild_service/evidence/katalog_export.py`) stellt aus einer Datei die gespeicherten Rohzeilen wieder her; geprüft
  an allen 2.299 Buchausgaben: 49.260 Zeilen identisch (zwei leere Rohtexte `""` kommen als `null` zurück).

## Dateien

| Datei | Inhalt |
|---|---|
| `produkte/<isbn13>.json` | eine Buchausgabe mit ihren Quellen und Befunden |
| `manifest.json` | Zeitpunkt, Erzeuger, Versionen, Bildarchiv-Wurzel, Muster der Produktseite, Auswahl, Summen, SHA-256 jeder JSON-Datei |
| `katalogprodukt-v2.schema.json` | JSON-Schema zur Prüfung (Quelle: `docs/schema/`) |
| Bildarchiv `data/bildarchiv/<sha[:2]>/<sha256>.<format>` | jede Bilddatei genau einmal (Einstellung `image_archive_dir`) |

## Aufbau einer Datei und Zieltabellen

| Block | Inhalt | Zieltabelle |
|---|---|---|
| `export` | `created_at`, `all_versions` (alles Weitere im Manifest) | – |
| `product` | Buchausgabe: Felder aus `books`, dazu `isbn10`, `vlbtix_product_id`, `vlbtix_info` (Preis, Erscheinungstermin, Lieferbarkeit), `vlbtix_lookup` | `books` |
| `captures` | VLB-TIX-Besuche: `capture_id`, `captured_at`, `method` | `book_sources` (Seitenbesuch) |
| `sources` | je Bild bzw. Seite eine Quelle, darunter `checks` und `findings` | `book_sources` |
| `sources[].findings[].found_by[]` | je Eintrag eine gespeicherte Rohbeobachtung | `book_feature_observations` |
| `page_data` | ähnliche Produkte (`related_products`) und Vorschauen, die noch kein Befund sind (`previews`) | Fachtabellen |

**Bildquelle** (`source_type = vlbtix_image`): `image_id`, `source_url`, `local_path`, `sha256`, `width`, `height`,
`format`, `bytes`, `downloaded_at`, `rights_note`, `analysis_status`, Abschnitt (`section`), Archivreferenz
(`storage_ref`, `archive_status`), Besuche, in denen das Bild zu sehen war (`captures`), die Filterentscheidung
(`filter_decisions`), das OCR-Ergebnis (`ocr[]` mit Textblöcken `blocks`: Text, Score, Box), die durchlaufenen
Auswertungen (`checks`) und die Befunde.

**Seitenquelle** (`source_type = vlbtix_structured_field`): ein Besuch (`seite:<isbn13>:<capture_id>`) oder
`seite:<isbn13>:buchdaten` für Angaben ohne Besuch (Reihe, Band). Befunde: Abschnitte (`page_section_present`),
Vorschauen (`preview_listing`), Hervorhebungen der VLB-TIX-Ergebniskarte (`vlbtix_highlight`, Wert wie angezeigt,
z. B. „Werbeschwerpunkt“), Reihe (`series_name`, `series_volume`). Dieselben Schlagwörter im Bildtext erfasst die
Wortliste als `marketing_buzzword`.

**checks** (je Bild): jede Auswertung, die das Bild durchlaufen hat (`extraction_method`, `method_version`). Dazu
`result`, wenn sie nichts ergeben hat: `no_findings` (Gemini hat geprüft, nichts gefunden), `unreadable`,
`no_accounts` (Benutzernamen-Prüfung ohne Treffer, mit den gestellten Fragen `questions`). Bei Gemini steht hier
einmal der Bildtyp (`image_type`), den Gemini für das Bild angegeben hat. Fehlt eine Auswertung, wurde das Bild
damit nicht geprüft.

## Was nur an einer Stelle steht

| Angabe | steht nur in | gilt für |
|---|---|---|
| ISBN-13 (= EAN), ASIN | `product` | alle Quellen und Befunde |
| Produktseite | `manifest.product_page` mit `product.vlbtix_product_id` | Besuche, Bilder, Seitenbefunde (abweichende URL bleibt am Ort stehen) |
| Bild-ID, Hash, Bild-URL, Downloadzeit, `source_id` (`<isbn13>_<image_id>`) | Bildquelle | ihre Befunde (`sha256`, `source_url`, `collected_at`, `source_id`) |
| Besuch und Besuchszeit | `captures` / Seitenquelle (`capture_id`) | ihre Befunde (`capture_id`, `collected_at`) |
| Besuchsdatum | `captured_at` | `capture_date` = erste 10 Zeichen |
| Abschnitte eines Besuchs | Befunde `page_section_present` | `captures[].sections` nur für Namen ohne Befund (Besuch noch nicht ausgewertet) |
| Reihe und Band | Befunde `series_name`, `series_volume` | `vlbtix_info` nur bei Abweichung |
| Vorschau (Name, Verlag, Datum, Anzahl, URL, Art, gesehen) | Befund `preview_listing` (`value`, `evidence`, `collected_at`) | `page_data.previews` nur für Vorschauen ohne Befund; `raw_text` = „Name (Verlag, Datum, N Produkte)“ |
| OCR-Engine, Abschnitt, Box und Score eines Textblocks | Bildquelle bzw. `ocr[].blocks[block]` | `evidence` der OCR-Befunde (dort bleibt `block`) |
| OCR-Volltext und Wortzahl | `ocr[].blocks` | `full_text` = Blocktexte zeilenweise, `word_count` = Wörter darin |
| Evidenztyp | `ocr_rule` = `visible_text`, `page_structure` = `structured_field` | bei `gemini` und `llm_manual` steht `evidence_type` im Eintrag |
| Bildtyp laut Gemini | `checks[].image_type` | `evidence.image_type` der Gemini-Befunde dieser Version |

Nicht übernommen, weil lokal und nicht aussagekräftig: `observation_id`, `book_id` (`bk_<isbn13>`), `source_id` der
Bildliste (lokale Zeilennummer); `logical_key` lässt sich aus ISBN, Attribut und Wert neu bilden.

## Versionen

Standard: je Bild bzw. Seite und Methode nur die jüngste Version (Wortliste, Prompt, Seitenleser) – ältere
Beobachtungen werden ausgelassen und im Manifest gezählt. Mit `--all-versions` sind alle Versionen enthalten;
dieselbe Aussage aus mehreren Versionen bleibt ein Befund, jeder Eintrag und jeder Check trägt dann
`current_version` (`true` = jüngste).

## Regeln

- **Fehlend ist nicht negativ:** Ein fehlender Befund heißt „nicht gesehen“, nie „nicht vorhanden“. Welche
  Auswertungen ein Bild durchlaufen hat, steht in `checks`.
- **Datum:** Ein Befund gilt ab dem Besuch, an dem seine Quelle sichtbar war; `source_available_at` (z. B. Datum
  einer Vorschau) kann ihn nur später, nie früher gelten lassen.
- **Deduplizierung:** Jede Bilddatei liegt einmal im Archiv; ein Bild, das bei mehreren Buchausgaben vorkommt,
  erscheint in jeder Datei als eigene Quelle mit demselben `sha256` und derselben `storage_ref`.
- **Idempotenter Import:** `obs_key` jedes Eintrags ist eindeutig und stabil (gleiche Beobachtung = gleicher
  Schlüssel).
- **Nutzungsgrundlage:** `rights_note` je Bild nennt die Grundlage der Speicherung. Vor einer zentralen Archivierung
  ist sie zu prüfen (u. a. Bilder mit dem Vermerk „basis: Testing …“).

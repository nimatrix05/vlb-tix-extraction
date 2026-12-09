# Merkmalsdefinitionen

Jede `*.yaml`-Datei in diesem Ordner definiert ein oder mehrere Merkmale (eine Liste ist erlaubt). Dateien in
Unterordnern (wie `_examples/`) werden ignoriert. Merkmale werden aus Beobachtungen berechnet (siehe
`config/ocr_lexicon.yaml` und die Evidenztabellen); eine neue Datei hier erfordert nie erneutes Erfassen oder OCR:

    python -m bild_service extract-all --stages features,export

Felder: `name` (snake_case, wird zur CSV-Spalte), `label`, `type` (boolean | category | integer | number | text),
`version` (bei jeder Änderung der Definition erhöhen), `active`, `order` (Spaltenreihenfolge), `values` (erlaubte
Kategorien), `rule` und `negative_requires`.

Regeloperatoren (`rule.op`):

| op | Ergebnis |
|---|---|
| observation_exists | true, wenn eine passende Beobachtung existiert |
| first_value | bester passender Wert (nach `priority`, optional `map` Rohwert -> Kategorie, `default_if_none`) |
| count_distinct | Anzahl der `groups` mit mindestens einem passenden Wert |
| max_value | größter Zahlenwert |
| structured_value | neuester Wert eines strukturierten Seitenfelds |
| custom | eine geprüfte Python-Funktion, registriert in `bild_service/evidence/features.py` |

Filter: `attribute`, `values`, `methods` (ocr_rule, gemini, page_structure, llm_manual, colleague_import),
`reference_levels` / `exclude_reference_levels`, `exclude_ambiguous`.

Fehlende Werte: Keine Evidenz ist nicht „false". `false`/`0`/`default_if_none` gibt es nur, wenn alle Bilder der
Abschnitte in `negative_requires.sections_read` gelesen wurden; sonst bleibt der Wert leer (unbekannt).

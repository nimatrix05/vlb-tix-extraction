"""Command-line interface: python -m bild_service <command> [options]  (run from the project folder)."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from . import db as dbm
from .config import load_settings
from .util import log, setup_logging


def _print(obj) -> None:
    print(json.dumps(obj, ensure_ascii=False, indent=2, default=str))


def _file(p: str) -> Path:
    path = Path(p)
    if not path.is_file():
        raise FileNotFoundError(f"Datei nicht gefunden: {p}")
    return path


def build_parser() -> argparse.ArgumentParser:
    from .util import german_argparse
    german_argparse()
    ap = argparse.ArgumentParser(prog="python -m bild_service", description="Bild-Workflow: VLB-TIX-Bilder -> OCR-/Gemini-Befunde -> JSON (bild_service)")
    ap.add_argument("-v", "--verbose", action="store_true")
    ap.add_argument("--root", default=".", help="Projektordner (Standard: aktueller Ordner)")
    sp = ap.add_subparsers(dest="cmd", required=True)

    sp.add_parser("init", help="Ordner und SQLite-Datenbank anlegen")
    p = sp.add_parser("import-books", help="Bücher aus CSV oder Excel (.xlsx) importieren/zusammenführen")
    p.add_argument("csv", metavar="file"); p.add_argument("--sheet", help="Name des Excel-Tabellenblatts (Standard: erstes Blatt)")
    p.add_argument("--dry-run", action="store_true")
    p = sp.add_parser("import-image-urls", help="freigegebene Bild-URLs registrieren (CSV)"); p.add_argument("csv"); p.add_argument("--dry-run", action="store_true")
    p = sp.add_parser("import-local-images", help="von einer berechtigten Stelle gelieferte Bilddateien übernehmen"); p.add_argument("csv"); p.add_argument("--dry-run", action="store_true")
    p = sp.add_parser("collect", help="ausstehende Bild-URLs herunterladen")
    p.add_argument("--limit", type=int, help="höchstens so viele Bücher"); p.add_argument("--concurrency", type=int)
    p.add_argument("--dry-run", action="store_true")
    p = sp.add_parser("retry-failed", help="fehlgeschlagene Quellen wieder auf ausstehend setzen"); p.add_argument("--include-rejected", action="store_true")
    p = sp.add_parser("vlbtix-login", help="[optional, standardmäßig aus] manuelle Anmeldung in einem sichtbaren Browser"); p.add_argument("--url")
    sp.add_parser("vlbtix-logout", help="das gespeicherte VLB-TIX-Browserprofil löschen")
    p = sp.add_parser("discover-vlbtix", help="[optional, standardmäßig aus] Bild-URLs auf freigegebenen VLB-TIX-Seiten finden")
    p.add_argument("--limit", type=int); p.add_argument("--dry-run", action="store_true")
    p.add_argument("--isbn", action="append", help="nur diese EAN/ISBN (mehrfach möglich)")
    p.add_argument("--isbn-file", metavar="FILE", help="nur die EANs aus dieser Textdatei (eine pro Zeile); bereits "
                   "geprüfte Bücher werden übersprungen, ein erneuter Aufruf macht dort weiter, wo er aufgehört hat")
    p.add_argument("--revisit-upcoming", action="store_true",
                   help="noch nicht erschienene Bücher erneut besuchen (letzte Erfassung 6+ Tage alt) für die datierte Historie")
    p.add_argument("--workers", type=int, default=1, metavar="N",
                   help="parallele Worker (2-4), die sich einen angemeldeten Browser teilen (je ein Tab)")
    p.add_argument("--debug", action="store_true", help="Screenshots + Seitentext in logs\\vlbtix_debug speichern")
    p.add_argument("--retry-not-found", action="store_true", help="Bücher erneut prüfen, die vorher nicht gefunden wurden")
    p.add_argument("--refresh", action="store_true",
                   help="bereits fertige Bücher erneut besuchen (z. B. um verwandte Produkte zu lesen); Bilder werden nicht erneut gespeichert")
    p.add_argument("--sample", nargs="?", const="discovery", metavar="NAME",
                   help="nur die gewählten Bücher der Discovery-Stichprobe; fehlgeschlagene Bücher werden durch Reserven ersetzt")
    sp.add_parser("relations-report", help="Verknüpfungen zwischen Büchern, Reihen, Vorschauen und Bündel-Kandidaten (Excel)")
    sp.add_parser("collection-report", help="Übersicht pro Buch: auf VLB-TIX gefunden? wie viele Bilder gespeichert?")
    p = sp.add_parser("prepare-batch", help="Bilder für den manuellen ChatGPT-Upload in einen Batch-Ordner kopieren")
    p.add_argument("--books", type=int, default=10); p.add_argument("--max-images", type=int); p.add_argument("--dry-run", action="store_true")
    p.add_argument("--sample", nargs="?", const="discovery", metavar="NAME",
                   help="nur Bücher der Discovery-Stichprobe (Standardname: discovery)")
    p.add_argument("--per-book", type=int, metavar="N", help="höchstens N Bilder pro Buch insgesamt (Cover zuerst)")
    p.add_argument("--count", type=int, default=1, metavar="N", help="bis zu N Batches auf einmal anlegen")
    p = sp.add_parser("sample-books", help="geschichtete Stichprobe von Büchern für die Merkmalssuche ziehen (aus der wöchentlichen Excel-Liste)")
    p.add_argument("file", help="die wöchentliche Buchliste (.xlsx) mit der Spalte 'Type of Release (Sales Rank)'")
    p.add_argument("--sheet", help="Name des Excel-Tabellenblatts (Standard: erstes Blatt)")
    p.add_argument("--size", type=int, help="Gesamtgröße der Stichprobe (Standard 150; Standardquoten werden skaliert)")
    p.add_argument("--quota", help="feste Quoten, z. B. Top=35,Good=40,Normal=40,Bad=35")
    p.add_argument("--seed", type=int, default=42, help="Zufallsstartwert - gleicher Wert, gleiche Stichprobe")
    p.add_argument("--max-per-publisher", type=int, default=3)
    p.add_argument("--reserve-share", type=float, default=0.25, help="Reservebücher pro Schicht (Anteil der gewählten)")
    p.add_argument("--name", default="discovery"); p.add_argument("--replace", action="store_true",
                                                                  help="eine bestehende Stichprobe neu ziehen")
    p.add_argument("--dry-run", action="store_true")
    p = sp.add_parser("sample-report", help="Fortschritt der Discovery-Stichprobe (Excel) - setzt auch Reserven ein")
    p.add_argument("--name", default="discovery")
    p = sp.add_parser("release-batch", help="nicht analysierte Bilder eines Batches in den Pool zurückgeben"); p.add_argument("batch_id")
    p = sp.add_parser("rebuild-batch", help="einen versehentlich gelöschten Batch-Ordner neu anlegen (gleiche Bilder, gleiche ID)")
    p.add_argument("batch_id")
    sp.add_parser("refresh-prompts", help="Prompts noch nicht gesendeter Batches mit den neuesten Attributnamen aktualisieren")
    p = sp.add_parser("reopen-batch", help="release-batch rückgängig machen, damit die ChatGPT-Antwort eines Batches importiert werden kann")
    p.add_argument("batch_id")
    p = sp.add_parser("import-results", help="ChatGPT-JSON-Ergebnisse für einen Batch importieren")
    p.add_argument("json_file"); p.add_argument("--batch"); p.add_argument("--correction", action="store_true",
                                                                           help="frühere Ergebnisse ersetzen (die alten bleiben erhalten)")
    p = sp.add_parser("extract-all", help="alles aus allen gespeicherten Bildern extrahieren: Erfassungen, OCR, "
                      "Duplikate, Relevanzfilter, Beobachtungen, optional Gemini, Merkmale, Exporte (fortsetzbar)")
    p.add_argument("--stages", help="kommagetrennte Auswahl: "
                   "captures,hashes,ocr,similarity,filter,observe,gemini,features,export,push (Standard: alle; push läuft nur mit feature_store_auto_push oder wenn aufgeführt)")
    p.add_argument("--limit", type=int, metavar="N", help="höchstens N Bilder für OCR / Gemini (zum Testen)")
    p.add_argument("--ocr-workers", type=int, metavar="N", help="parallele OCR-Prozesse (Standard: ocr_workers)")
    p.add_argument("--gemini-confirmed", action="store_true",
                   help="Sie bestätigen, dass die ausgewählten Bilder in diesem Lauf an Gemini gesendet werden (nur wenn gemini_mode nicht off ist)")
    sp.add_parser("extraction-status", help="Zahlen der Evidenz-Pipeline (Bilder, OCR, Beobachtungen, Gemini)")
    p = sp.add_parser("gemini-queue", help="die Bilder auflisten, die ein späterer Gemini-Lauf bekäme (offene Fragen + "
                      "OCR-Text); sendet nichts")
    p.add_argument("--mode", choices=["ambiguous_only", "all_relevant"], default="ambiguous_only")
    sp.add_parser("gemini-selftest", help="Schlüssel + Modell mit EINEM erfundenen Testbild prüfen (es werden keine Buchdaten gesendet)")
    sp.add_parser("gemini-review", help="Excel mit den Gemini-Antworten samt OCR-Text, offenen Fragen und Bildlinks "
                  "zur Prüfung von Hand (outputs/evidence/gemini_review_<Datum>.xlsx)")
    p = sp.add_parser("review-queue", help="Fälle für einen Menschen: OCR-Fehler, unlesbare Bilder, offene Mehrdeutigkeiten")
    p.add_argument("--limit", type=int, default=50)
    p = sp.add_parser("author-report", help="Excel: Bücher mit Autor*innen, deren "
                      "Social-Media-Plattformen/Nutzernamen/Follower aus den Bildern und mehrdeutige OCR-Zeilen (outputs/authors_social_<Datum>.xlsx)")
    p.add_argument("--list", action="append", default=[], metavar="FILE",
                   help="Buchliste (Wochenbericht, NOVI-Liste ...) für Titel und Autor*innen, die in der Datenbank "
                        "fehlen; mehrfach angebbar")
    p.add_argument("--all-tabs", action="store_true", help="auch die älteren Tabellenblätter Books, Web_Check, Ambiguous_Lines")
    p = sp.add_parser("gemini-usernames", help="Gemini-Nachfrage für offene Nutzernamen-Fälle des "
                      "Autor*innen-Berichts: sendet nur diese Bilder, fragt nach Konten/Plattform/wessen (danach author-report neu erstellen)")
    p.add_argument("--limit", type=int)
    p.add_argument("--dry-run", action="store_true", help="nur Bilder zählen und Kosten schätzen; sendet nichts")
    p.add_argument("--gemini-confirmed", action="store_true", help="vor dem Senden nicht nachfragen")
    p.add_argument("--list", action="append", default=[], metavar="FILE", help="Buchliste für Titel (optional)")
    p = sp.add_parser("push-observations", help="Fakten + Abdeckung an den gemeinsamen Faktenspeicher senden (nur Neues); Token aus "
                      "der Umgebungsvariablen FEATURE_STORE_TOKEN")
    p.add_argument("--dry-run", action="store_true", help="zählen, was gesendet würde; sendet nichts")
    p.add_argument("--to-file", action="store_true", help="die Zeilen stattdessen als JSONL nach outputs\\store_push schreiben")
    p.add_argument("--limit", type=int, metavar="N", help="höchstens N Fakten (Test)")
    p.add_argument("--retry-rejected", action="store_true", help="vom Speicher früher abgelehnte Zeilen erneut senden")
    p.add_argument("--url", help="an diesen Speicher statt an feature_store_url senden, z. B. http://127.0.0.1:8000 für den "
                   "lokalen Testspeicher (serve-local); für jeden Speicher wird getrennt festgehalten, was gesendet wurde")
    p.add_argument("--resend-all", action="store_true", help="alles erneut senden, z. B. nachdem serve-local --reset den "
                   "lokalen Speicher geleert hat (der Speicher hält jeden Fakt nur einmal, es wird also nichts verdoppelt)")
    p = sp.add_parser("test-book", help="den ganzen Workflow für EIN Buch testen: VLB-TIX-Titelsuche -> Bilder -> OCR -> "
                      "Gemini für offene Fragen -> Merkmale -> Schrittbericht (eigener Testordner; Hauptdaten bleiben "
                      "unberührt)")
    p.add_argument("title", nargs="?", help='Buchtitel, optional mit Autor*in, z. B. "Mitternachtsbibliothek Haig"')
    p.add_argument("--author", help="Name der Autorin / des Autors (wird an den Suchtext angehängt)")
    p.add_argument("--isbn", help="Titelsuche überspringen und diese EAN/ISBN verwenden")
    p.add_argument("--pick", type=int, metavar="N", help="Treffer Nummer N ohne Nachfrage nehmen")
    p.add_argument("--gemini-mode", choices=["off", "ambiguous_only", "all_relevant"],
                   help="Standard: gemini_mode aus config.json (ambiguous_only = nur Bilder mit offenen OCR-Fragen)")
    p.add_argument("--gemini-confirmed", action="store_true", help="vor dem Senden von Bildern an Gemini nicht nachfragen")
    p.add_argument("--debug", action="store_true", help="Screenshots + Seitentext in logs\\vlbtix_debug speichern")
    p = sp.add_parser("import-observations", help="die Seitendaten des Kollegen importieren (CSV/JSON, gemeinsamer Datenvertrag)")
    p.add_argument("file")
    p = sp.add_parser("extract-gemini", help="[optional, standardmäßig aus] vorbereitete Batches an Google Gemini "
                      "senden und das JSON automatisch importieren (braucht IT-/Rechtsfreigabe, siehe README)")
    p.add_argument("--batch", action="append", metavar="batch_XXX", help="dieser Batch (mehrfach möglich)")
    p.add_argument("--all-prepared", action="store_true", help="jeder vorbereitete oder teilweise importierte Batch")
    p.add_argument("--limit", type=int, metavar="N", help="höchstens N Batches")
    p.add_argument("--dry-run", action="store_true", help="zeigen, was gesendet würde, und die Kostenschätzung; nichts senden")
    p.add_argument("--yes", action="store_true", help="keine Bestätigungsfrage (nur wenn gemini_allow_unattended)")
    p.add_argument("--trial", action="store_true", help="Test an bereits importierten Batches: Ergebnisse landen "
                   "in chatgpt_results\\_trial und werden NICHT importiert (mit compare-extractions vergleichen)")
    p = sp.add_parser("compare-extractions", help="eine Gemini-Testdatei mit den aktuellen Extraktionen vergleichen")
    p.add_argument("json_file")
    p = sp.add_parser("export-findings", help="Befunde + Prompt für die Kategoriensuche exportieren")
    p.add_argument("--attributes-per-part", type=int, default=150); p.add_argument("--examples-per-attribute", type=int, default=8)
    p.add_argument("--fresh", action="store_true", help="Kategorien neu ableiten, statt die aktuellen zu aktualisieren")
    p = sp.add_parser("import-taxonomy", help="ChatGPT-Taxonomievorschlag importieren, Prüf-CSV erstellen"); p.add_argument("json_file")
    p = sp.add_parser("apply-review", help="die bearbeitete Prüf-CSV anwenden -> neue Taxonomieversion")
    p.add_argument("csv", nargs="?", default="outputs/category_review.xlsx", metavar="file",
                   help="die von Ihnen bearbeitete Prüfdatei (.xlsx oder .csv)")
    p.add_argument("--approve-pending", action="store_true", help="Zeilen ohne Entscheidung als 'approve' behandeln")
    sp.add_parser("export", help="alle endgültigen Ausgaben schreiben")
    p = sp.add_parser("quality-v2", help="den Übergabe-Datensatz prüfen + korrigieren (verändert nie die Eingabe)")
    p.add_argument("--input", default="outputs/dataset_handover.xlsx"); p.add_argument("--out", default="outputs/quality_v2")
    p = sp.add_parser("run-book", help="EIN Buch per ASIN, ISBN oder Titel: VLB-TIX-Besuch -> Bilder -> OCR-/Gemini-Fakten -> "
                      "gemeinsamer Faktenspeicher (Hauptdatenbank; nur die Bilder dieses Buchs gehen an OCR/Gemini)")
    p.add_argument("title", nargs="?", help='Titel (+ Autor*in), wenn keine ASIN/ISBN vorliegt, z. B. "Euch Fallwickl"')
    p.add_argument("--asin", help="Amazon-ASIN; bei gedruckten Büchern ist das die ISBN-10, z. B. 3498007122")
    p.add_argument("--isbn", help="ISBN-13 / EAN (oder ISBN-10)")
    p.add_argument("--author", help="Name der Autorin / des Autors (wird an die Titelsuche angehängt)")
    p.add_argument("--pick", type=int, metavar="N", help="Titelsuche: Treffer Nummer N ohne Nachfrage nehmen")
    p.add_argument("--force-visit", action="store_true", help="VLB-TIX erneut besuchen, auch wenn heute schon besucht")
    p.add_argument("--no-visit", action="store_true", help="kein VLB-TIX-Besuch: die früher gespeicherten Bilder verwenden")
    p.add_argument("--gemini-mode", choices=["off", "ambiguous_only", "all_relevant"],
                   help="Standard: gemini_mode aus config.json")
    p.add_argument("--gemini-confirmed", action="store_true", help="vor dem Senden von Bildern an Gemini nicht nachfragen")
    p.add_argument("--no-push", action="store_true", help="nur erfassen und extrahieren; push-observations sendet es später")
    p.add_argument("--url", help="Speicheradresse für diesen Lauf, z. B. http://127.0.0.1:8000 (serve-local)")
    p.add_argument("--ocr-workers", type=int, metavar="N")
    p.add_argument("--debug", action="store_true", help="Screenshots + Seitentext in logs\\vlbtix_debug speichern")
    p = sp.add_parser("export-katalog", help="Rohdaten als strukturiertes JSON pro Katalogprodukt (Buchausgabe) für "
                      "die zentrale Datenbank: Kennungen, Besuche, Bilder mit ihrem OCR-Text, Befunde (jeder nur einmal, "
                      "mit jeder Methode, die ihn gefunden hat); Bilddateien einmal pro SHA-256 archiviert")
    p.add_argument("--asin", action="append", help="diese ASIN (mehrfach möglich)")
    p.add_argument("--isbn", action="append", help="diese ISBN-13/EAN (mehrfach möglich)")
    p.add_argument("--since", metavar="YYYY-MM-DD", help="Bücher mit neuen Besuchen oder Beobachtungen seit diesem Datum")
    p.add_argument("--all", action="store_true", help="jedes Buch mit einem Besuch oder einer Beobachtung")
    p.add_argument("--out", metavar="FOLDER", help="Standard: outputs\\katalog_export\\<Zeitstempel>")
    p.add_argument("--no-images", action="store_true", help="keine Bilddateien ins Archiv legen")
    p.add_argument("--all-versions", action="store_true",
                   help="auch ältere Wortlisten-/Prompt-Versionen (Standard: nur die neueste pro Bild oder Seite)")
    p = sp.add_parser("send-db", help="Bücher über den DB-Dienst in die zentrale MariaDB schreiben: freigegebene Bilder "
                      "hochladen, je Buchausgabe eine Lieferung (katalogprodukt-v2) senden, auf das Importergebnis warten; "
                      "Schlüssel aus der Umgebungsvariablen BAI_KEY_BILD_EXTRAKTION")
    p.add_argument("--asin", action="append", help="diese ASIN (mehrfach möglich)")
    p.add_argument("--isbn", action="append", help="diese ISBN-13/EAN (mehrfach möglich)")
    p.add_argument("--since", metavar="YYYY-MM-DD", help="Bücher mit neuen Besuchen oder Beobachtungen seit diesem Datum")
    p.add_argument("--all", action="store_true", help="jedes Buch mit einem Besuch oder einer Beobachtung")
    p.add_argument("--dry-run", action="store_true", help="Lieferungen bauen, prüfen und nach outputs\\db_service schreiben; "
                   "sendet nichts (kein Schlüssel nötig)")
    p.add_argument("--no-images", action="store_true", help="keine Bilder hochladen (die Quellen bleiben NOT_ARCHIVED)")
    p.add_argument("--no-wait", action="store_true", help="nicht auf das Importergebnis warten (später --check-open)")
    p.add_argument("--force", action="store_true", help="auch Bücher senden, deren Daten unverändert schon importiert sind")
    p.add_argument("--save-json", action="store_true", help="jede gesendete Lieferung auch unter outputs\\db_service ablegen")
    p.add_argument("--limit", type=int, metavar="N", help="höchstens N Bücher (Test)")
    p.add_argument("--url", help="Adresse des DB-Dienstes (Standard: BAI_URL, sonst db_service_url, sonst "
                   "http://127.0.0.1:8000)")
    p.add_argument("--check-open", action="store_true", help="nur nachfragen, was aus noch offenen Lieferungen wurde")
    p = sp.add_parser("export-transfer", help="alle Rohdaten beschreiben, die der Bild-Workflow speichert, und "
                      "wie (Excel: Übersicht, Struktur, Felder mit Füllgrad/Typ/Länge, Attribute, Werte, Evidenz, lokale "
                      "Tabellen, ein Beispielbuch) - zur Planung der zentralen Datenbanktabellen")
    p.add_argument("--out", metavar="FOLDER", help="Standard: outputs\\datentransfer\\<Zeitstempel>")
    p.add_argument("--example", metavar="ISBN_OR_ASIN", help="Beispielbuch (Standard: Fallwickl, falls vorhanden, sonst "
                   "das Buch mit den meisten Bildbefunden)")
    p.add_argument("--all-versions", action="store_true", help="auch ältere Wortlisten-/Prompt-Versionen")
    sp.add_parser("export-dataset", help="Datensatz hinter den Merkmalen für Teammitglieder (dataset_handover.xlsx + CSVs)")
    sp.add_parser("build-features", help="freigegebene Kategorien in Merkmale pro Buch umwandeln "
                                         "(feature_dictionary.xlsx, model_features_*.csv) mit Zeitstempeln")
    p = sp.add_parser("remove-images", help="bestimmte gespeicherte Bilder herausnehmen (verschoben nach data\\_removed)")
    p.add_argument("--isbn", required=True); p.add_argument("--ids", nargs="+", required=True, metavar="img_00X")
    p = sp.add_parser("approve-images", help="gespeicherte VLB-TIX-Bilder auf \"basis: approved\" setzen, wenn die Freigabe "
                      "auch für sie vorliegt (alte Notiz + Referenz bleiben in image_rights_changes)")
    p.add_argument("--reference", required=True, help="wer hat freigegeben, wann, Ticket oder E-Mail")
    p.add_argument("--isbn", action="append", help="nur diese ISBN-13/EAN (mehrfach möglich); Standard: alle VLB-TIX-Bilder")
    p.add_argument("--dry-run", action="store_true", help="nur zählen; nichts ändern")
    p = sp.add_parser("prune-card-images", help="gespeicherte Listen-Vorschaubilder entfernen (Magazine, Vorschauen, Preise)")
    p.add_argument("--dry-run", action="store_true")
    p = sp.add_parser("prune-icons", help="gespeicherte Social-Media-Logos entfernen (Instagram-/TikTok-Symbole)")
    p.add_argument("--dry-run", action="store_true")
    sp.add_parser("remove-demo-books", help="die synthetischen Demobücher löschen (Titel beginnen mit SYNTHETIC)")
    sp.add_parser("status", help="Fortschritt anzeigen")
    p = sp.add_parser("selftest", help="Abnahmetest dieser Installation: Browser, OCR, Wortliste, API (kein "
                      "VLB-TIX-Besuch, nichts wird irgendwohin gesendet); Exit-Code 1 bei jedem FEHLER")
    p.add_argument("--api", help="Adresse der Lauf-API (Standard: http://api:8001 im "
                   "Container, sonst http://127.0.0.1:8001)")
    p.add_argument("--require-api", action="store_true", help="FEHLER statt ÜBERSPRUNGEN, wenn die API nicht läuft")
    return ap


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    settings = load_settings(Path(args.root))
    setup_logging(settings.path(settings.log_dir), args.verbose)
    from . import util
    util.CSV_DELIMITER = settings.csv_delimiter
    for d in (settings.images_dir, settings.batches_dir, settings.results_dir, settings.outputs_dir, "input"):
        settings.path(d).mkdir(parents=True, exist_ok=True)
    conn = dbm.connect(settings.db_path)
    dbm.init_db(conn)
    try:
        result = dispatch(args, settings, conn)
        if isinstance(result, dict) and isinstance(result.get("summary_text"), str):
            print(result["summary_text"])          # commands with a readable summary (run-book)
        elif result is not None:
            _print(result)
        dbm.log_event(conn, args.cmd, json.dumps(result, default=str)[:2000] if result else "")
        return 0
    except Exception as e:  # concise message for users; full trace in logs/pipeline.log
        log.debug("Befehl fehlgeschlagen", exc_info=True)
        log.error("%s: %s", type(e).__name__, e)
        return 1
    finally:
        conn.close()


def _discover_sample(args, settings, conn):
    """Discover the chosen sample books; books not on VLB-TIX are swapped for reserves, which are then
    looked up too (a few rounds at most)."""
    from .sampling import books_to_discover, refresh_sample, sample_report
    from .sources.vlbtix_playwright import VlbTixPlaywrightSource
    src = VlbTixPlaywrightSource(settings, debug=args.debug)
    total = {"rounds": 0, "books_checked": 0, "found": 0, "images_saved": 0, "not_found": [], "replaced": []}
    for _ in range(4):
        refresh = refresh_sample(conn, args.sample)
        total["replaced"] += refresh["promoted"]
        todo = books_to_discover(conn, args.sample)
        if not todo:
            break
        if args.limit:
            todo = todo[:args.limit]
        rep = src.discover(conn, None, args.dry_run, todo, False, False)
        total["rounds"] += 1
        total["books_checked"] += len(todo)
        for k in ("found", "images_saved"):
            total[k] += rep.get(k, 0)
        total["not_found"] += rep.get("not_found", [])
        if args.dry_run or args.limit:
            break
    return total | {"progress": sample_report(conn, settings, args.sample)}


def dispatch(args, settings, conn):
    c = args.cmd
    if c == "init":
        return {"database": str(settings.db_path), "allowed_domains": settings.allowed_domains,
                "vlbtix_live_enabled": settings.vlbtix_live_enabled}
    if c == "import-books":
        from .books import import_books
        from .util import write_csv
        rep = import_books(conn, _file(args.csv), args.dry_run, args.sheet)
        out = {"summary": rep.summary(), "skipped_by_reason": rep.invalid_by_reason()}
        if rep.invalid:
            f = settings.path(settings.outputs_dir) / "import_books_skipped.csv"
            write_csv(f, ["line", "ean", "asin", "reason"], rep.invalid)
            out["skipped_rows_file"] = str(f)
        return out
    if c == "import-image-urls":
        from .sources.url_manifest import import_url_manifest
        return import_url_manifest(conn, _file(args.csv), args.dry_run)
    if c == "import-local-images":
        from .collector import import_local_images
        return import_local_images(conn, settings, _file(args.csv), args.dry_run)
    if c == "collect":
        from .collector import collect
        return collect(conn, settings, args.limit, args.dry_run, args.concurrency)
    if c == "retry-failed":
        from .collector import reset_failed
        return {"reset_to_pending": reset_failed(conn, args.include_rejected)}
    if c == "vlbtix-login":
        from .sources.vlbtix_playwright import interactive_login
        return {"profile": str(interactive_login(settings, args.url))}
    if c == "vlbtix-logout":
        from .sources.vlbtix_playwright import logout
        return {"profile_deleted": logout(settings)}
    if c == "discover-vlbtix" and args.sample:
        if args.workers > 1 or args.isbn_file:
            raise ValueError("--sample lässt sich nicht mit --workers oder --isbn-file kombinieren")
        return _discover_sample(args, settings, conn)
    if c == "discover-vlbtix":
        from .sources.vlbtix_playwright import VlbTixPlaywrightSource
        from .isbn import to_isbn13
        isbns = [to_isbn13(x) or x for x in (args.isbn or [])] or None
        if args.revisit_upcoming:
            from .evidence.captures import upcoming_for_revisit
            isbns = (isbns or []) + upcoming_for_revisit(conn)
            args.refresh = True
            log.info("Wiederbesuch: %d kommende(s) Buch/Bücher fällig für eine neue Erfassung", len(isbns))
            if not isbns:
                return {"message": "kein kommendes Buch ist für einen Wiederbesuch fällig"}
        if args.isbn_file:
            from .sources.vlbtix_parallel import pending_isbns, read_isbn_file
            listed, bad = read_isbn_file(_file(args.isbn_file))
            if bad:
                log.warning("%d Zeile(n) in %s sind keine Buch-EANs (978/979) und werden übersprungen: %s",
                            len(bad), args.isbn_file, bad[:10])
            if args.workers <= 1:
                todo, missing, done = pending_isbns(conn, settings, listed, args.retry_not_found, args.refresh)
                if missing:
                    log.warning("%d EAN(s) nicht in der Buchliste - zuerst import-books ausführen: %s", len(missing), missing[:10])
                log.info("%s: %d Bücher gelistet, %d bereits geprüft, %d zu besuchen", args.isbn_file, len(listed), done,
                         len(todo))
                if not todo:
                    return {"books_listed": len(listed), "already_done": done, "message": "nichts zu tun"}
                isbns = (isbns or []) + todo
            else:
                isbns = (isbns or []) + listed
        if args.workers > 1:
            if args.dry_run:
                raise ValueError("--dry-run funktioniert ohne --workers (es wird nur geschaut, nichts gespeichert)")
            from .sources.vlbtix_parallel import discover_parallel
            return discover_parallel(conn, settings, isbns, args.workers, args.limit, args.retry_not_found,
                                     args.refresh, args.debug)
        rep = VlbTixPlaywrightSource(settings, debug=args.debug).discover(conn, args.limit, args.dry_run, isbns,
                                                                          args.retry_not_found, args.refresh)
        if len(rep["images"]) > 30:   # keep the console readable on big runs; full list via collection-report
            rep["images"] = rep["images"][:30] + [f"... {len(rep['images']) - 30} more (see collection-report)"]
        if len(rep["relations"]) > 10:
            rep["relations"] = rep["relations"][:10] + [f"... {len(rep['relations']) - 10} more (see relations-report)"]
        return rep
    if c == "relations-report":
        from .relations import relations_report
        return relations_report(conn, settings)
    if c == "collection-report":
        from .export import collection_report
        return collection_report(conn, settings)
    if c == "prepare-batch":
        from .batches import prepare_batch
        only = None
        if args.sample:
            from .sampling import sample_isbns
            only = sample_isbns(conn, args.sample)
        reps = []
        for _ in range(max(1, args.count)):
            rep = prepare_batch(conn, settings, args.books, args.max_images, args.dry_run, only, args.per_book)
            reps.append(rep)
            if rep.get("batch_id") is None or args.dry_run:
                break
        return reps[0] if len(reps) == 1 else {"batches": [r for r in reps if r.get("batch_id")],
                                               "images": sum(r.get("images", 0) for r in reps),
                                               "note": reps[-1].get("message", "")}
    if c == "sample-books":
        from .sampling import build_sample, parse_quotas
        return build_sample(conn, settings, _file(args.file), args.sheet, args.name,
                            parse_quotas(args.quota, args.size), args.seed, args.max_per_publisher,
                            args.reserve_share, args.replace, args.dry_run)
    if c == "sample-report":
        from .sampling import sample_report
        return sample_report(conn, settings, args.name)
    if c == "release-batch":
        from .batches import release_batch
        return {"released_images": release_batch(conn, args.batch_id)}
    if c == "rebuild-batch":
        from .batches import rebuild_batch
        return rebuild_batch(conn, settings, args.batch_id)
    if c == "refresh-prompts":
        from .batches import refresh_prompts
        return {"prompts_updated": refresh_prompts(conn, settings)}
    if c == "reopen-batch":
        from .batches import reopen_batch
        return reopen_batch(conn, args.batch_id)
    if c == "import-results":
        from .results import import_results
        rep = import_results(conn, settings, _file(args.json_file), args.batch, args.correction)
        return {k: v for k, v in rep.items() if k != "issues"} | {"issue_count": len(rep["issues"]),
                                                                  "issues": rep["issues"][:15]}
    if c == "extract-all":
        from .evidence.runner import run_extraction
        stages = [x.strip() for x in args.stages.split(",")] if args.stages else None
        return run_extraction(conn, settings, stages, args.limit, args.ocr_workers, args.gemini_confirmed)
    if c == "gemini-queue":
        from .evidence.gemini_observe import export_queue
        return export_queue(conn, settings, args.mode)
    if c == "gemini-selftest":
        from .evidence.gemini_observe import selftest
        return selftest(settings)
    if c == "gemini-review":
        from .evidence.gemini_observe import review_export
        return review_export(conn, settings)
    if c == "extraction-status":
        from .evidence.runner import extraction_status
        return extraction_status(conn, settings)
    if c == "review-queue":
        from .evidence.runner import review_queue
        return review_queue(conn, settings, args.limit)
    if c == "author-report":
        from .evidence.authors import author_report
        return author_report(conn, settings, [_file(f) for f in args.list], all_tabs=args.all_tabs)
    if c == "gemini-usernames":
        from .evidence.authors import _read_lists
        from .evidence.gemini_accounts import run_username_check
        from .evidence.runner import stop_file
        sf = stop_file(settings)
        sf.unlink(missing_ok=True)
        lists = _read_lists([_file(f) for f in args.list])[0] if args.list else None
        run_id = "usr_" + dbm.now().replace(":", "").replace("-", "")[:15]
        rep = run_username_check(conn, settings, run_id, confirmed=args.gemini_confirmed, limit=args.limit,
                                 dry_run=args.dry_run, should_stop=sf.exists, lists=lists)
        if settings.feature_store_auto_push and not args.dry_run and rep.get("sent"):
            from .evidence.runner import push_stage
            rep["push"] = push_stage(conn, settings)
        return rep
    if c == "push-observations":
        from .evidence.push_store import push
        return push(conn, settings, dry_run=args.dry_run, limit=args.limit, retry_rejected=args.retry_rejected,
                    to_file=args.to_file, url=args.url, resend_all=args.resend_all)
    if c == "test-book":
        from .evidence.testbook import run_test_book
        query = " ".join(x for x in (args.title, args.author) if x) or None
        return run_test_book(conn, settings, query=query, isbn=args.isbn, pick=args.pick,
                             gemini_mode=args.gemini_mode, gemini_confirmed=args.gemini_confirmed, debug=args.debug)
    if c == "run-book":
        from .evidence.runbook import run_book
        query = " ".join(x for x in (args.title, args.author) if x) or None
        return run_book(conn, settings, asin=args.asin, isbn=args.isbn, query=query, pick=args.pick,
                        force_visit=args.force_visit, no_visit=args.no_visit, gemini_mode=args.gemini_mode,
                        gemini_confirmed=args.gemini_confirmed, push_enabled=not args.no_push, url=args.url,
                        ocr_workers=args.ocr_workers, debug=args.debug)
    if c == "export-transfer":
        from .evidence.transfer import export_transfer
        return export_transfer(conn, settings, out_dir=args.out, example=args.example, all_versions=args.all_versions)
    if c == "export-katalog":
        from .evidence.katalog_export import export_katalog
        return export_katalog(conn, settings, asins=args.asin, isbns=args.isbn, all_books=args.all, since=args.since,
                              out_dir=args.out, archive=not args.no_images, all_versions=args.all_versions)
    if c == "send-db":
        from .evidence import db_service
        if args.check_open:
            return db_service.refresh_open(conn, settings, url=args.url)
        return db_service.send_books(conn, settings, asins=args.asin, isbns=args.isbn, all_books=args.all,
                                     since=args.since, dry_run=args.dry_run, wait=not args.no_wait,
                                     images=False if args.no_images else None, force=args.force, url=args.url,
                                     limit=args.limit, save_json=args.save_json)
    if c == "import-observations":
        from .evidence.colleague import import_observations
        return import_observations(conn, settings, _file(args.file))
    if c == "extract-gemini":
        from .gemini_extract import run_extract
        return run_extract(conn, settings, batches=args.batch, all_prepared=args.all_prepared, limit=args.limit,
                           dry_run=args.dry_run, yes=args.yes, trial=args.trial)
    if c == "compare-extractions":
        from .gemini_extract import compare_extractions
        return compare_extractions(conn, settings, _file(args.json_file))
    if c == "export-findings":
        from .taxonomy import export_findings
        return export_findings(conn, settings, args.attributes_per_part, args.examples_per_attribute, args.fresh)
    if c == "import-taxonomy":
        from .taxonomy import import_taxonomy
        return import_taxonomy(conn, settings, _file(args.json_file))
    if c == "apply-review":
        from .taxonomy import apply_review
        return apply_review(conn, settings, _file(args.csv), args.approve_pending)
    if c == "quality-v2":
        from .quality import quality_v2
        return quality_v2(settings.path(args.input), settings.path(args.out))
    if c == "export-dataset":
        from .dataset import export_dataset
        return export_dataset(conn, settings)
    if c == "build-features":
        from .features import build_features
        return build_features(conn, settings)
    if c == "export":
        from .export import export_all
        return export_all(conn, settings)
    if c == "remove-images":
        from .collector import remove_images
        from .isbn import to_isbn13
        return remove_images(conn, settings, to_isbn13(args.isbn) or args.isbn, args.ids)
    if c == "approve-images":
        from .isbn import to_isbn13
        from .rights import approve_images
        return approve_images(conn, settings, args.reference, dry_run=args.dry_run,
                              isbns=[to_isbn13(i) or i for i in args.isbn] if args.isbn else None)
    if c == "prune-card-images":
        from .collector import prune_card_thumbnails
        return prune_card_thumbnails(conn, settings, args.dry_run)
    if c == "prune-icons":
        from .collector import prune_icon_images
        return prune_icon_images(conn, settings, args.dry_run)
    if c == "remove-demo-books":
        from .books import remove_demo_books
        return remove_demo_books(conn)
    if c == "status":
        from .export import status
        return status(conn)
    if c == "selftest":
        from .selftest import run_selftest
        return run_selftest(conn, settings, api=args.api, require_api=args.require_api)
    raise SystemExit(f"unbekannter Befehl {c}")


if __name__ == "__main__":
    sys.exit(main())

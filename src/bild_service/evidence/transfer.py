"""export-transfer: Beschreibung aller Rohdaten des Bild-Workflows - was gespeichert wird und wie.

Fuer die Planung der Tabellen und Spalten der zentralen Datenbank. Erzeugt in outputs/datentransfer/<Zeitstempel>/:
    bild_rohdaten_beschreibung.xlsx   Uebersicht, Struktur, Felder (mit Fuellgrad, Typen, Laengen, Beispielen),
                                      Attribute, Werte, Evidenz, Checks, lokale Tabellen, ein Beispielbuch
    beispiel_<isbn13>.json            dasselbe Beispielbuch im Exportformat (katalogprodukt-v2)

Grundlage ist export-katalog (jede Angabe einmal, Standard: juengste Versionen); die Statistik laeuft ueber alle
Buchausgaben. Nur lesend: keine Netzwerkzugriffe, keine API-Kosten, keine Aenderung an den Daten.
"""
from __future__ import annotations

import json
import re
import sqlite3
import tempfile
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path

from ..config import Settings
from ..util import log, write_xlsx

OUT_DIR = "datentransfer"
WORKBOOK = "bild_rohdaten_beschreibung.xlsx"
DISTINCT_CAP = 5000
METHOD_LABEL = {"ocr_rule": "OCR + Wortliste", "gemini": "Gemini", "page_structure": "VLB-TIX-Seite",
                "llm_manual": "manuell (ChatGPT/Claude)"}

# ------------------------------------------------------------------------------------------------ bedeutungen
FIELD_DOC = {
    "product.isbn13": "ISBN-13 der Buchausgabe (= EAN). Schluessel jeder Datei.",
    "product.isbn10": "ISBN-10, aus der ISBN-13 umgerechnet (nur bei Praefix 978).",
    "product.vlbtix_product_id": "Produkt-ID auf VLB-TIX. Produktseite = https://www.vlbtix.de/app/products/<ID>.",
    "product.asin": "Amazon-ASIN (bei gedruckten Buechern = ISBN-10), aus der Buchliste oder dem Aufruf.",
    "product.title": "Titel (Buchliste bzw. VLB-TIX-Ergebniskarte).",
    "product.author": "Autor:in (Buchliste bzw. VLB-TIX-Ergebniskarte).",
    "product.publisher": "Verlag.",
    "product.publication_date": "Erscheinungstermin laut Buchliste (JJJJ-MM-TT).",
    "product.source_ref": "Herkunft des Eintrags in der Buchliste.",
    "product.status": "Bearbeitungsstand in der lokalen Buchliste (z. B. images_collected).",
    "product.created_at": "Anlage in der lokalen Buchliste (UTC).",
    "product.updated_at": "Letzte Aenderung in der lokalen Buchliste (UTC).",
    "product.book_id": "Lokale Buch-ID; steht nur, wenn sie nicht bk_<isbn13> ist.",
    "product.vlbtix_info.price_eur": "Preis in EUR laut VLB-TIX-Seite.",
    "product.vlbtix_info.release_date": "Erscheinungstermin laut VLB-TIX (TT.MM.JJJJ).",
    "product.vlbtix_info.availability": "Lieferbarkeit laut VLB-TIX.",
    "product.vlbtix_info.seen_at": "Zeitpunkt, an dem diese Angaben gelesen wurden (UTC).",
    "product.vlbtix_info.series_name": "Reihe - steht nur, wenn kein Befund series_name sie nennt.",
    "product.vlbtix_info.volume": "Band - steht nur, wenn kein Befund series_volume ihn nennt.",
    "product.vlbtix_lookup.status": "Ergebnis der VLB-TIX-Suche (found, not_found ...).",
    "product.vlbtix_lookup.images_saved": "Zahl der gespeicherten Bilder bei dieser Suche.",
    "product.vlbtix_lookup.checked_at": "Zeitpunkt der Suche (UTC).",
    "product.vlbtix_lookup.note": "Hinweis zur Suche.",
    "product.vlbtix_lookup.product_page": "Produktseite - steht nur, wenn sie nicht dem Muster aus vlbtix_product_id folgt.",
    "captures.capture_id": "Nummer des VLB-TIX-Besuchs (lokal eindeutig).",
    "captures.captured_at": "Zeitpunkt des Besuchs (UTC) = Stichtag der dort gesehenen Befunde.",
    "captures.method": "vlbtix_visit = Besuch; backfill_from_lookup = aus einer frueheren Suche nachgetragen.",
    "captures.capture_date": "Besuchsdatum - steht nur, wenn es nicht den ersten 10 Zeichen von captured_at entspricht.",
    "captures.product_page": "Produktseite - steht nur, wenn sie abweicht.",
    "captures.sections": "Abschnittsnamen der Seite, die noch keinen Befund page_section_present haben.",
    "bild.source_key": "bild:<isbn13>:<image_id> - eindeutige Quelle je Buchausgabe.",
    "bild.source_type": "vlbtix_image.",
    "bild.image_id": "Bildnummer (img_001 ...), je Buchausgabe eindeutig.",
    "bild.source_url": "Bildadresse auf VLB-TIX (api.vlb.de).",
    "bild.local_path": "Pfad der Bilddatei unter data/images.",
    "bild.sha256": "Inhalts-Hash der Datei; dieselbe Datei hat bei jeder Buchausgabe denselben Hash.",
    "bild.width": "Breite in Pixeln.",
    "bild.height": "Hoehe in Pixeln.",
    "bild.format": "Dateiformat (JPEG, PNG, WEBP ...).",
    "bild.bytes": "Dateigroesse in Bytes.",
    "bild.downloaded_at": "Zeitpunkt des Downloads (UTC).",
    "bild.rights_note": "Abschnitt und Nutzungsgrundlage, z. B. \"basis: approved\" oder \"basis: Testing ...\".",
    "bild.analysis_status": "Stand im aelteren ChatGPT-Batch-Ablauf (pending, extracted ...).",
    "bild.section": "VLB-TIX-Abschnitt, in dem das Bild stand (Buehne, Cover & Inhalt, Marketing ...).",
    "bild.storage_ref": "Pfad im Bildarchiv (<sha[:2]>/<sha>.<ext>); nur wenn archiviert.",
    "bild.archive_status": "archived, present, missing, hash_mismatch oder not_archived.",
    "bild.captures": "Besuche (capture_id), in denen das Bild zu sehen war.",
    "bild.image_key": "Lokaler Bildschluessel - steht nur, wenn er nicht <isbn13>_<image_id> ist.",
    "bild.source_page": "Seite des Bildes - steht nur, wenn sie von der Produktseite abweicht.",
    "bild.image_missing": "true: Befunde zu einem Bild, das nicht mehr in der Bildliste steht.",
    "seite.source_key": "seite:<isbn13>:<capture_id> (ein Besuch) oder seite:<isbn13>:buchdaten (ohne Besuch).",
    "seite.source_type": "vlbtix_structured_field.",
    "seite.capture_id": "Besuch, zu dem die Seitenbefunde gehoeren.",
    "filter_decisions.policy_version": "Version der Bildfilter-Richtlinie.",
    "filter_decisions.decision": "Entscheidung (process = auswerten, skip ...).",
    "filter_decisions.reasons": "Gruende der Entscheidung.",
    "filter_decisions.created_at": "Zeitpunkt der Entscheidung (UTC).",
    "ocr.engine": "OCR-Programm (rapidocr ...).",
    "ocr.engine_version": "Version des OCR-Programms.",
    "ocr.params_version": "Version der OCR-Einstellungen (ocr-v1 ...).",
    "ocr.status": "completed, failed ...",
    "ocr.mean_score": "Mittlere Erkennungssicherheit 0-1.",
    "ocr.duration_ms": "Dauer der Texterkennung in ms.",
    "ocr.error": "Fehlermeldung, falls die Erkennung scheiterte.",
    "ocr.created_at": "Zeitpunkt der Texterkennung (UTC).",
    "ocr.full_text": "Volltext - steht nur, wenn er nicht den Blocktexten (zeilenweise) entspricht.",
    "ocr.word_count": "Wortzahl - steht nur, wenn sie nicht aus dem Volltext folgt.",
    "blocks.text": "Erkannter Text eines Blocks (meist eine Zeile). Volltext = alle Blocktexte zeilenweise.",
    "blocks.score": "Erkennungssicherheit 0-1.",
    "blocks.box": "Position im Bild [x1, y1, x2, y2] in Pixeln.",
    "checks.extraction_method": "Auswertung, die das Bild durchlaufen hat.",
    "checks.method_version": "Version der Auswertung (Wortliste, Prompt).",
    "checks.current_version": "true = juengste Version (nur mit --all-versions).",
    "checks.result": "Nur wenn die Auswertung nichts ergab: no_findings, unreadable, no_accounts.",
    "checks.image_type": "Bildtyp laut Gemini (einmal je Bild und Version).",
    "checks.questions": "Gestellte Fragen der Benutzernamen-Pruefung (welche @Konten).",
    "checks.word_count": "OCR-Wortzahl - steht nur, wenn sie vom OCR-Ergebnis abweicht.",
    "checks.value": "Wert des Vermerks - steht nur, wenn er nicht true ist.",
    "findings.attribute": "Merkmal, z. B. pos_material (siehe Blatt Attribute).",
    "findings.value": "Wert, z. B. plakat: Text, Zahl, ja/nein oder Objekt (siehe Blatt Werte).",
    "found_by.extraction_method": "Methode: ocr_rule, gemini, page_structure oder llm_manual.",
    "found_by.method_version": "Version der Methode, z. B. lex-v4|ocr-v1 oder gemini-3.5-flash-lite|obs-v3.",
    "found_by.current_version": "true = juengste Version (nur mit --all-versions).",
    "found_by.value": "Eigene Schreibweise - steht nur, wenn sie vom Wert des Befunds abweicht.",
    "found_by.raw_text": "Zitat bzw. Evidenztext aus dem Bild oder von der Seite.",
    "found_by.evidence": "Details der Evidenz, je Methode verschieden (siehe Blatt Evidenz).",
    "found_by.evidence_type": "Nur Gemini/manuell: visible_text, visual_observation, interpretation. "
                              "OCR = visible_text, Seite = structured_field.",
    "found_by.reference_level": "Wen der Befund betrifft: current_book, author, series, earlier_book, "
                                "comparison_title, publisher, other, unknown.",
    "found_by.applies_to_current_book": "1/0 laut Gemini: gilt fuer diese Buchausgabe.",
    "found_by.ambiguity": "Grund fuer Unklarheit (z. B. reference_level).",
    "found_by.source_available_at": "Fruehestes Datum der Quelle (z. B. Datum einer Vorschau); "
                                    "kann den Befund nur spaeter, nie frueher gelten lassen.",
    "found_by.collected_at": "Erfassungszeit - steht nur, wenn sie von Bild-Download bzw. Besuch abweicht.",
    "found_by.review_status": "candidate = ungeprueft.",
    "found_by.created_at": "Zeitpunkt der Auswertung (UTC).",
    "found_by.obs_key": "Eindeutiger, stabiler Schluessel der Rohbeobachtung (idempotenter Import).",
    "found_by.source_id": "Quellen-ID - steht nur, wenn sie abweicht (z. B. <isbn13>_card_<datum>).",
    "found_by.sha256": "Datei-Hash - steht nur, wenn er von der Bildquelle abweicht.",
    "found_by.source_url": "Adresse - steht nur, wenn sie von der Quelle abweicht.",
    "found_by.source_type": "Quellentyp - steht nur, wenn er von der Quelle abweicht.",
    "found_by.capture_id": "Besuch - steht nur, wenn er von der Quelle abweicht.",
    "previews.preview_name": "Name der Vorschau / des Magazins.",
    "previews.preview_publisher": "Herausgeber der Vorschau.",
    "previews.preview_date": "Datum der Vorschau (TT.MM.JJJJ).",
    "previews.product_count": "Zahl der Produkte in der Vorschau.",
    "previews.preview_url": "Adresse der Vorschau auf VLB-TIX.",
    "previews.seen_at": "Zeitpunkt, an dem die Liste gelesen wurde (UTC).",
    "previews.kind": "preview oder special.",
    "related_products.relation": "Art der Beziehung (z. B. Aehnliches Produkt).",
    "related_products.related_ean": "EAN des anderen Produkts.",
    "related_products.title": "Titel des anderen Produkts.",
    "related_products.author": "Autor:in des anderen Produkts.",
    "related_products.publisher": "Verlag des anderen Produkts.",
    "related_products.format": "Format/Umfang laut Karte.",
    "related_products.price_eur": "Preis in EUR.",
    "related_products.release_date": "Erscheinungstermin (TT.MM.JJJJ).",
    "related_products.availability": "Lieferbarkeit.",
    "related_products.related_url": "Produktseite des anderen Produkts.",
    "related_products.card_text": "Vollstaendiger Text der Produktkarte (Rohtext).",
    "related_products.seen_at": "Zeitpunkt, an dem die Karte gelesen wurde (UTC).",
}
ENTITY_DOC = [
    ("product", "Buchausgabe", "1 je Datei", "-", "Kennungen und Buchdaten"),
    ("product.vlbtix_info", "VLB-TIX-Angaben", "0-1 je Buch", "product", "Preis, Termin, Lieferbarkeit"),
    ("product.vlbtix_lookup", "VLB-TIX-Suche", "0-1 je Buch", "product", "Ergebnis der Suche"),
    ("captures", "Besuche", "0-n je Buch", "product (isbn13)", "Zeitpunkt jedes VLB-TIX-Besuchs"),
    ("bild", "Bildquellen (sources[], source_type vlbtix_image)", "0-n je Buch", "product (isbn13)",
     "jedes Bild: Datei, Hash, URL, Abschnitt, Rechte"),
    ("seite", "Seitenquellen (sources[], source_type vlbtix_structured_field)", "0-n je Buch", "captures (capture_id)",
     "je Besuch die Seitenbefunde; seite:<isbn>:buchdaten fuer Angaben ohne Besuch"),
    ("filter_decisions", "Filterentscheidung", "0-1 je Bild", "bild (source_key)", "auswerten oder ueberspringen"),
    ("ocr", "OCR-Ergebnis", "0-1 je Bild", "bild (source_key / sha256)", "Programm, Version, Sicherheit"),
    ("blocks", "OCR-Textbloecke", "0-n je OCR-Ergebnis", "ocr", "Text, Sicherheit, Position"),
    ("checks", "Durchlaufene Auswertungen", "0-n je Bild", "bild (source_key)",
     "je Methode und Version; Ergebnis, wenn nichts gefunden"),
    ("findings", "Befunde", "0-n je Quelle", "bild oder seite (source_key)", "Attribut + Wert, einmal je Quelle"),
    ("found_by", "Rohbeobachtungen", "1-n je Befund", "findings", "je Methode: Zitat, Evidenz, Version, Datum, obs_key"),
    ("evidence", "Evidenz-Details", "0-1 je Rohbeobachtung", "found_by", "Schluessel je Methode (Blatt Evidenz)"),
    ("previews", "Vorschauen ohne Befund", "0-n je Buch", "product (isbn13)", "page_data.previews"),
    ("related_products", "Aehnliche Produkte", "0-n je Buch", "product (isbn13)", "page_data.related_products"),
]
EVIDENCE_DOC = {
    ("ocr_rule", "block"): "Nummer des OCR-Textblocks (ocr[].blocks[n]); Box und Score stehen dort.",
    ("ocr_rule", "platform"): "Plattform eines erkannten Logos.",
    ("ocr_rule", "box"): "Position - steht nur, wenn sie vom Textblock abweicht.",
    ("ocr_rule", "score"): "Sicherheit - steht nur, wenn sie vom Textblock abweicht.",
    ("ocr_rule", "engine"): "OCR-Programm - steht nur, wenn es vom OCR-Ergebnis abweicht.",
    ("ocr_rule", "section"): "Abschnitt - steht nur, wenn er vom Bild abweicht.",
    ("gemini", "image_type"): "Bildtyp laut Gemini - nur, wenn er nicht einmal in checks steht.",
    ("gemini", "questions"): "Gestellte Fragen (Benutzernamen-Pruefung).",
    ("page_structure", "preview_publisher"): "Herausgeber der Vorschau.",
    ("page_structure", "preview_date"): "Datum der Vorschau (TT.MM.JJJJ).",
    ("page_structure", "product_count"): "Zahl der Produkte in der Vorschau.",
    ("page_structure", "preview_url"): "Adresse der Vorschau.",
    ("page_structure", "kind"): "preview oder special.",
    ("page_structure", "origin"): "search_result_card = Hervorhebung auf der VLB-TIX-Ergebniskarte.",
    ("llm_manual", "evidence_type"): "Evidenztyp - nur, wenn er vom Feld evidence_type abweicht.",
}
ATTR_DOC = {
    "publisher_priority_label": "Prioritaetslabel des Verlags (Spitzentitel, Schwerpunkttitel, Toptitel, Empfehlungstitel).",
    "advertising_channel": "Geplante Werbung fuer das Buch, Wert = Kanal (paid_social_online, print, newsletter, "
                           "influencer, out_of_home, radio_podcast, reader_platform, search_ads, community).",
    "social_platform_mention": "Plattform genannt oder gezeigt, ohne Werbeformulierung (instagram, tiktok ...).",
    "social_media_follower_count": "Follower-Zahl (Zahl); wessen Konto steht in reference_level.",
    "social_account": "Social-Media-Konto aus der Benutzernamen-Pruefung (Objekt: username, platform, owner, "
                      "owner_name, followers).",
    "pos_material": "Material fuer den Buchhandel (plakat, aufsteller, tower, paket, postkarte, lesezeichen, "
                    "stapelkreuz, display).",
    "bestseller_claim": "Bestseller-Aussage (spiegel, new_york_times, bestseller); reference_level sagt, wen sie "
                        "betrifft (Buch, Autor:in, Reihe ...).",
    "media_tie_in_mention": "Buch gehoert zu Film, Serie, Spiel oder Podcast.",
    "reading_copy": "Leseexemplar angeboten.",
    "event_mention": "Veranstaltung (lesung, buchmesse, live_event, talkshow, interview).",
    "giveaway": "Gewinnspiel.",
    "award_mention": "Preis oder Auszeichnung erwaehnt.",
    "comparison_title": "Vergleichstitel (\"Fuer Fans von ...\"); Wert = verglichene Autoren/Titel.",
    "series_info": "Hinweis auf Reihe, Band oder Fortsetzung im Bild.",
    "marketing_buzzword": "Werbe-Schlagwort im Bildtext (werbeschwerpunkt, weltbestseller, trendthema, geheimtipp, "
                          "pageturner, must_read).",
    "content_marketing": "Content-Marketing (book_club_material, content_special).",
    "campaign_mention": "Kampagne erwaehnt.",
    "page_section_present": "Abschnitt auf der VLB-TIX-Produktseite bei diesem Besuch (Wert = Ueberschrift).",
    "preview_listing": "Buch steht in einer Vorschau bzw. einem Magazin (Wert = Name; Details in evidence).",
    "series_name": "Reihe laut VLB-TIX.",
    "series_volume": "Band laut VLB-TIX.",
    "vlbtix_highlight": "Hervorhebung auf der VLB-TIX-Ergebniskarte (z. B. Werbeschwerpunkt).",
}
TABLE_DOC = {
    "books": ("Rohdaten", "Buchliste: eine Zeile je Buchausgabe (ISBN-13) mit ASIN, Titel, Autor:in, Verlag, Termin.",
              "product"),
    "image_sources": ("Rohdaten", "Gefundene Bildadressen je Buch (vor dem Download), mit Abschnitt und Rechten.",
                      "- (Download-Vorstufe)"),
    "images": ("Rohdaten", "Heruntergeladene Bilder: Datei, Hash, Groesse, Format, Downloadzeit, rights_note.",
               "sources[] (Bild)"),
    "vlbtix_lookups": ("Rohdaten", "Ergebnis der VLB-TIX-Suche je Buch (Produktseite, Zahl der Bilder).",
                       "product.vlbtix_lookup"),
    "book_vlbtix_info": ("Rohdaten", "Angaben der VLB-TIX-Seite (Reihe, Band, Preis, Termin, Lieferbarkeit).",
                         "product.vlbtix_info / Befunde series_name, series_volume"),
    "product_relations": ("Rohdaten", "Auf der Seite gelistete aehnliche Produkte.", "page_data.related_products"),
    "preview_memberships": ("Rohdaten", "Vorschauen/Magazine, in denen das Buch steht.",
                            "Befunde preview_listing / page_data.previews"),
    "captures": ("Rohdaten", "VLB-TIX-Besuche (Zeitpunkt, Abschnitte der Seite).", "captures[]"),
    "capture_images": ("Rohdaten", "Welche Bilder bei welchem Besuch zu sehen waren (mit Abschnitt).",
                       "sources[].captures, sources[].section"),
    "ocr_results": ("Rohdaten", "OCR-Ergebnis je Bilddatei (Hash): Volltext, Textbloecke mit Box und Score.",
                    "sources[].ocr[]"),
    "observations": ("Rohdaten", "Rohbeobachtungen aller Methoden: Attribut, Wert, Zitat, Evidenz, Methode, Version, "
                     "Bezug, Datum - die zentrale Tabelle.", "sources[].findings[].found_by[] (Vermerke: checks[])"),
    "image_filter_decisions": ("Verarbeitung", "Filterentscheidung je Bild und Richtlinienversion.",
                               "sources[].filter_decisions[]"),
    "image_hashes": ("Verarbeitung", "Wahrnehmungs-Hashes je Bild (Aehnlichkeitssuche).", "-"),
    "image_similarity": ("Verarbeitung", "Aehnliche Bilder (Kandidaten zur Wiederverwendung von Ergebnissen).", "-"),
    "gemini_cache": ("Verarbeitung", "Gespeicherte Gemini-Antworten je Bild und Prompt (kein zweites Bezahlen).", "-"),
    "api_usage": ("Verarbeitung", "Jede bezahlte API-Anfrage mit Tokens und Kosten.", "-"),
    "extraction_runs": ("Verarbeitung", "Protokoll der Auswertungslaeufe.", "-"),
    "events": ("Verarbeitung", "Protokoll der ausgefuehrten Befehle.", "-"),
    "meta": ("Verarbeitung", "Schema-Version der lokalen Datenbank.", "-"),
    "feature_definitions": ("Merkmale", "Merkmalsdefinitionen (NOVI-Vorstufe).", "-"),
    "feature_values": ("Merkmale", "Berechnete Merkmalswerte je Buch und Stichtag.", "-"),
    "feature_runs": ("Merkmale", "Aeltere Merkmalsberechnung: Laeufe.", "-"),
    "book_features": ("Merkmale", "Aeltere Merkmalsberechnung: Werte.", "-"),
    "batches": ("Aelterer Ablauf", "Manuelle ChatGPT/Claude-Batches.", "-"),
    "batch_items": ("Aelterer Ablauf", "Bilder je Batch.", "-"),
    "result_imports": ("Aelterer Ablauf", "Importierte Antwortdateien der Batches (Rohtext).", "-"),
    "import_issues": ("Aelterer Ablauf", "Probleme beim Import der Batch-Antworten.", "-"),
    "extractions": ("Aelterer Ablauf", "Bildauswertungen aus den Batches.", "-"),
    "findings": ("Aelterer Ablauf", "Befunde aus den Batches (heute zusaetzlich als observations, llm_manual).", "-"),
    "taxonomy_proposals": ("Aelterer Ablauf", "Kategorienvorschlaege.", "-"),
    "taxonomy_versions": ("Aelterer Ablauf", "Versionen der Kategorienliste.", "-"),
    "category_reviews": ("Aelterer Ablauf", "Pruefung der Kategorien.", "-"),
    "attribute_mappings": ("Aelterer Ablauf", "Zuordnung von Attributen zu Kategorien.", "-"),
    "sample_books": ("Sonstiges", "Stichprobe der Buecher.", "-"),
    "store_push_facts": ("Fact Store", "Welche Beobachtungen an den Fact Store gesendet wurden.", "-"),
    "store_push_coverage": ("Fact Store", "Gesendete Abdeckung je Besuch.", "-"),
    "store_push_books": ("Fact Store", "Gesendete Buchdaten.", "-"),
}
ROLE_ORDER = ["Rohdaten", "Verarbeitung", "Merkmale", "Fact Store", "Aelterer Ablauf", "Sonstiges"]


# ------------------------------------------------------------------------------------------------ statistik
def _jtype(v) -> str:
    if v is None:
        return "null"
    if isinstance(v, bool):
        return "ja/nein"
    if isinstance(v, int):
        return "Ganzzahl"
    if isinstance(v, float):
        return "Dezimalzahl"
    if isinstance(v, str):
        return "Datum/Zeit" if re.fullmatch(r"\d{4}-\d{2}-\d{2}(T[\d:.]+([+-]\d{2}:\d{2}|Z)?)?", v) else "Text"
    if isinstance(v, list):
        return "Liste"
    return "Objekt"


def _short(v, n: int = 80) -> str:
    s = v if isinstance(v, str) else json.dumps(v, ensure_ascii=False, default=str)
    s = s.replace("\n", " | ")
    return s if len(s) <= n else s[:n - 1] + "…"


class _Field:
    __slots__ = ("present", "types", "maxlen", "lo", "hi", "distinct", "examples")

    def __init__(self):
        self.present, self.types, self.maxlen, self.lo, self.hi = 0, Counter(), 0, None, None
        self.distinct, self.examples = set(), []

    def add(self, v):
        self.present += 1
        self.types[_jtype(v)] += 1
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            self.lo = v if self.lo is None else min(self.lo, v)
            self.hi = v if self.hi is None else max(self.hi, v)
        s = v if isinstance(v, str) else json.dumps(v, ensure_ascii=False, sort_keys=True, default=str)
        self.maxlen = max(self.maxlen, len(s))
        if len(self.distinct) < DISTINCT_CAP:
            self.distinct.add(s)
        if len(self.examples) < 3 and _short(v) not in self.examples and v not in (None, "", [], {}):
            self.examples.append(_short(v))


class _Stats:
    def __init__(self):
        self.rows: Counter = Counter()
        self.fields: dict[str, dict[str, _Field]] = defaultdict(dict)

    def add(self, entity: str, row: dict, skip=()):
        self.rows[entity] += 1
        for k, v in row.items():
            if k in skip:
                continue
            self.fields[entity].setdefault(k, _Field()).add(v)


def _walk(doc: dict, st: _Stats, ev: dict, attrs: dict, values: dict, checks: Counter) -> None:
    p = doc["product"]
    isbn = p["isbn13"]
    st.add("product", p, skip=("vlbtix_info", "vlbtix_lookup"))
    for k in ("vlbtix_info", "vlbtix_lookup"):
        if isinstance(p.get(k), dict):
            st.add(f"product.{k}", p[k])
    for c in doc.get("captures", []):
        st.add("captures", c)
    for s in doc.get("sources", []):
        kind = "bild" if s.get("source_type") == "vlbtix_image" else "seite"
        st.add(kind, s, skip=("findings", "checks", "ocr", "filter_decisions"))
        for f in s.get("filter_decisions", []):
            st.add("filter_decisions", f)
        for o in s.get("ocr", []):
            st.add("ocr", o, skip=("blocks",))
            for b in o.get("blocks", []):
                if isinstance(b, dict):
                    st.add("blocks", b)
        for c in s.get("checks", []):
            st.add("checks", c)
            mv = "import-<n> (je manuellem Batch eine Version)" if c["extraction_method"] == "llm_manual" \
                else c["method_version"]
            checks[(c["extraction_method"], mv, c.get("result") or "-")] += 1
        for f in s.get("findings", []):
            st.add("findings", f, skip=("found_by",))
            a = attrs.setdefault(f["attribute"], {"n": 0, "books": set(), "methods": Counter(), "types": Counter(),
                                                  "values": Counter(), "refs": Counter(), "quote": None,
                                                  "evkeys": Counter(), "kinds": Counter()})
            a["n"] += 1
            a["books"].add(isbn)
            a["types"][_jtype(f["value"])] += 1
            a["kinds"][kind] += 1
            vkey = _short(f["value"], 200)
            a["values"][vkey] += 1
            v = values.setdefault((f["attribute"], vkey), {"n": 0, "books": set(), "methods": Counter(), "quote": None})
            v["n"] += 1
            v["books"].add(isbn)
            for e in f.get("found_by", []):
                st.add("found_by", e, skip=("evidence",))
                m = e["extraction_method"]
                a["methods"][m] += 1
                v["methods"][m] += 1
                a["refs"][e.get("reference_level") or "-"] += 1
                q = e.get("raw_text")
                if q and not a["quote"]:
                    a["quote"] = _short(q, 120)
                if q and not v["quote"]:
                    v["quote"] = _short(q, 120)
                evd = e.get("evidence")
                if isinstance(evd, dict):
                    st.add("evidence", evd)
                    for k, x in evd.items():
                        a["evkeys"][k] += 1
                        slot = ev.setdefault((m, k), {"n": 0, "examples": []})
                        slot["n"] += 1
                        if len(slot["examples"]) < 2 and _short(x) not in slot["examples"]:
                            slot["examples"].append(_short(x))
    pd = doc.get("page_data") or {}
    for r in pd.get("previews", []):
        st.add("previews", r)
    for r in pd.get("related_products", []):
        st.add("related_products", r)


def _attr_origin(attr: str, methods: Counter, lexicon_attrs: set) -> str:
    if attr in lexicon_attrs:
        return "Wortliste (OCR) und Gemini-Vorgabe"
    if attr in ATTR_DOC and set(methods) <= {"page_structure"}:
        return "VLB-TIX-Seite"
    if attr.startswith("other_"):
        return "Gemini, frei benannt (other_<name>)"
    if set(methods) == {"llm_manual"}:
        return "manuelle Batches (ChatGPT/Claude), frei benannt"
    if "gemini" in methods:
        return "Gemini-Vorgabe"
    return ", ".join(METHOD_LABEL.get(m, m) for m in methods)


# ------------------------------------------------------------------------------------------------ lokale tabellen
def _column_comments(sql: str) -> dict[str, str]:
    out = {}
    for line in (sql or "").splitlines():
        m = re.match(r"\s*([a-z_][a-z0-9_]*)\s+[A-Za-z].*?--\s*(.+)$", line)
        if m and m.group(1).upper() not in ("PRIMARY", "UNIQUE", "FOREIGN", "CHECK", "CONSTRAINT"):
            out[m.group(1)] = m.group(2).strip()
    return out


def _local_tables(conn: sqlite3.Connection) -> list[list]:
    rows = []
    tables = [(r[0], r[1]) for r in conn.execute("SELECT name, sql FROM sqlite_master WHERE type='table' AND name NOT "
                                                 "LIKE 'sqlite_%'")]
    tables.sort(key=lambda t: (ROLE_ORDER.index(TABLE_DOC.get(t[0], ("Sonstiges",))[0]), t[0]))
    for name, sql in tables:
        role, doc, json_as = TABLE_DOC.get(name, ("Sonstiges", "", "-"))
        n = conn.execute(f'SELECT COUNT(*) FROM "{name}"').fetchone()[0]
        comments = _column_comments(sql)
        for i, c in enumerate(conn.execute(f'PRAGMA table_info("{name}")')):
            rows.append([role, name, n if i == 0 else None, doc if i == 0 else None, json_as if i == 0 else None,
                         c[1], c[2] or "", "ja" if c[3] else "", "ja" if c[5] else "", comments.get(c[1], "")])
    return rows


# ------------------------------------------------------------------------------------------------ hauptfunktion
def export_transfer(conn: sqlite3.Connection, settings: Settings, out_dir: str | None = None,
                    example: str | None = None, all_versions: bool = False, created_at: str | None = None) -> dict:
    from .katalog_export import SCHEMA_VERSION, export_katalog
    from .observations import load_lexicon
    created_at = created_at or datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    out = Path(out_dir) if out_dir else settings.path(settings.outputs_dir) / OUT_DIR / \
        created_at[:19].replace(":", "").replace("-", "")
    out.mkdir(parents=True, exist_ok=True)
    st, ev, attrs, values, checks = _Stats(), {}, {}, {}, Counter()
    with tempfile.TemporaryDirectory() as tmp:
        kx = export_katalog(conn, settings, all_books=True, out_dir=tmp, archive=False, all_versions=all_versions,
                            created_at=created_at)
        files = sorted((Path(tmp) / "produkte").glob("*.json"))
        best, best_n = None, -1
        for f in files:
            doc = json.loads(f.read_text(encoding="utf-8"))
            _walk(doc, st, ev, attrs, values, checks)
            n = sum(len(s["findings"]) for s in doc["sources"] if s.get("source_type") == "vlbtix_image")
            if n > best_n:
                best, best_n = f.stem, n
        ex = _example_isbn(conn, example) if example else ("9783498007126" if (Path(tmp) / "produkte" /
                                                                               "9783498007126.json").is_file() else best)
        ex_doc = None
        if ex and (Path(tmp) / "produkte" / f"{ex}.json").is_file():
            ex_doc = json.loads((Path(tmp) / "produkte" / f"{ex}.json").read_text(encoding="utf-8"))
            (out / f"beispiel_{ex}.json").write_text(json.dumps(ex_doc, ensure_ascii=False, indent=2) + "\n",
                                                     encoding="utf-8")
        elif example:
            raise ValueError(f"kein Export für {example}: das Buch hat noch keinen Besuch und keine Beobachtung")

    lexicon_attrs = set(load_lexicon(settings).attrs)
    sheets = [
        ("Übersicht", ["Thema", "Inhalt"], _overview(kx, st, attrs, values, all_versions, created_at, SCHEMA_VERSION, ex)),
        ("Struktur", ["Block", "Was", "Anzahl", "Kardinalität", "hängt an", "Inhalt"],
         [[e, w, st.rows.get(e, 0), k, p, i] for e, w, k, p, i in ENTITY_DOC]),
        ("Felder", ["Block", "Feld", "Bedeutung", "Typ (beobachtet)", "gefüllt %", "Anzahl", "verschiedene Werte",
                    "max. Länge", "min", "max", "Beispiele"], _field_rows(st)),
        ("Attribute", ["Attribut", "Bedeutung", "Herkunft", "Quelle", "Methoden", "Werttyp", "Befunde", "Bücher",
                       "verschiedene Werte", "häufigste Werte", "Bezug (reference_level)", "Evidenz-Schlüssel",
                       "Beispiel-Zitat"], _attr_rows(attrs, lexicon_attrs)),
        ("Werte", ["Attribut", "Wert", "Befunde", "Bücher", "Methoden", "Beispiel-Zitat"],
         [[a, v, d["n"], len(d["books"]), _counts(d["methods"]), d["quote"]]
          for (a, v), d in sorted(values.items(), key=lambda x: (-attrs[x[0][0]]["n"], x[0][0], -x[1]["n"], x[0][1]))]),
        ("Evidenz", ["Methode", "Schlüssel", "Bedeutung", "Anzahl", "Beispiele"],
         [[m, k, EVIDENCE_DOC.get((m, k), ""), d["n"], " ; ".join(d["examples"])]
          for (m, k), d in sorted(ev.items(), key=lambda x: (x[0][0], -x[1]["n"]))]),
        ("Checks", ["Methode", "Version", "Ergebnis", "Bilder"],
         [[m, v, r if r != "-" else "(mit oder ohne Befund durchlaufen)", n]
          for (m, v, r), n in sorted(checks.items(), key=lambda x: (x[0][0], x[0][1], x[0][2]))]),
        ("Lokale Tabellen", ["Rolle", "Tabelle", "Zeilen", "Bedeutung", "im Export als", "Spalte", "Typ", "Pflicht",
                             "Schlüssel", "Kommentar im Schema"], _local_tables(conn)),
    ]
    if ex_doc:
        sheets.append((f"Beispiel {ex}", ["Quelle", "Abschnitt", "Attribut", "Wert", "Methode", "Version", "Zitat",
                                          "Evidenz", "Evidenztyp", "Bezug", "gilt ab", "erstellt", "obs_key"],
                       _example_rows(ex_doc)))
    path = write_xlsx(out / WORKBOOK, sheets, col_widths={"Bedeutung": 60, "Inhalt": 80, "Beispiele": 50,
                                                          "häufigste Werte": 60, "Beispiel-Zitat": 50})
    log.info("export-transfer -> %s", path)
    res = {"folder": str(out), "workbook": str(path), "example": ex, "products": kx["products"],
           "findings": kx["findings"], "entries": kx["entries"], "attributes": len(attrs), "values": len(values),
           "fields": sum(len(v) for v in st.fields.values())}
    res["summary_text"] = "\n".join([
        f"export-transfer  ->  Beschreibung der Rohdaten ({kx['products']} Buchausgaben)", "",
        f"Ordner       {out}",
        f"Arbeitsmappe {WORKBOOK}: Übersicht, Struktur, Felder ({res['fields']}), Attribute ({len(attrs)}), "
        f"Werte ({len(values)}), Evidenz, Checks, Lokale Tabellen" + (f", Beispiel {ex}" if ex_doc else ""),
        f"Beispiel     beispiel_{ex}.json (Exportformat {SCHEMA_VERSION})" if ex_doc else "Beispiel     -",
        f"Versionen    {'alle' if all_versions else 'nur die jüngste je Bild bzw. Seite und Methode'}"])
    return res


def _example_isbn(conn, key: str) -> str:
    from .runbook import resolve_ids
    k = key.strip()
    return resolve_ids(conn, asin=k)[0] if re.fullmatch(r"[0-9A-Za-z]{10}", k) else resolve_ids(conn, isbn=k)[0]


def _counts(c: Counter) -> str:
    return ", ".join(f"{METHOD_LABEL.get(k, k)} {n}" for k, n in c.most_common())


def _overview(kx, st, attrs, values, all_versions, created_at, schema, ex) -> list[list]:
    return [
        ["Erstellt", created_at],
        ["Zweck", "Beschreibung aller Rohdaten, die der Bild-Workflow speichert, und wie sie gespeichert werden - "
                  "Grundlage für Tabellen und Spalten der zentralen Datenbank."],
        ["Speicherort 1: lokale Datenbank", "data/pipeline.db (SQLite). Rohdaten in den Tabellen books, images, "
                                            "captures, capture_images, ocr_results, observations u. a. (Blatt Lokale Tabellen)."],
        ["Speicherort 2: Export", f"python -m bild_service export-katalog: eine JSON-Datei je Buchausgabe im Format "
                                  f"{schema} (docs/datenvertrag_katalogprodukt.md). Diese Beschreibung folgt dem Export."],
        ["Bilddateien", "data/images/<isbn13>/img_NNN.<format>; mit Archiv zusätzlich data/bildarchiv/<sha[:2]>/<sha>.<ext> "
                        "(jede Datei einmal). Die Datenbank speichert nur Pfad, Hash und Adresse."],
        ["Ebene 1: Originale", "Buchausgabe, Besuche, Bilder (Datei, Hash, URL, Abschnitt, Rechte), OCR-Textblöcke, "
                               "Seitenangaben."],
        ["Ebene 2: Rohbeobachtungen", "Befund = Attribut + Wert je Quelle; darunter je Methode die Rohbeobachtung mit Zitat, "
                                      "Evidenz, Version, Datum und obs_key."],
        ["Ebene 3: Merkmale", "Nicht Teil des Bild-Workflows (übernimmt das NOVI-Modul)."],
        ["Methoden", "ocr_rule = OCR + Wortliste; gemini = Gemini 3.5 Flash-Lite; page_structure = VLB-TIX-Seite; "
                     "llm_manual = manuelle ChatGPT/Claude-Batches."],
        ["Versionen", "alle Versionen (current_version kennzeichnet die jüngste)" if all_versions else
                      "je Bild bzw. Seite und Methode nur die jüngste Version (ältere: --all-versions)"],
        ["Regeln", "Fehlend ist nicht negativ (nicht gesehen ≠ nicht vorhanden). Ein Befund gilt ab dem Besuch, an dem "
                   "seine Quelle sichtbar war. Fehlt ein Feld in einer Rohbeobachtung, gilt der Wert der Quelle bzw. des "
                   "Befunds."],
        ["Buchausgaben", kx["products"]],
        ["Quellen", f"{kx['sources']} (davon {kx['image_sources']} Bilder)"],
        ["Besuche", st.rows.get("captures", 0)],
        ["OCR-Textblöcke", st.rows.get("blocks", 0)],
        ["Befunde", kx["findings"]],
        ["Rohbeobachtungen (found_by)", kx["entries"]],
        ["Verarbeitungsvermerke (als checks)", kx["markers"]],
        ["Attribute / Attribut-Wert-Paare", f"{len(attrs)} / {len(values)}"],
        ["Beispielbuch", ex or "-"],
    ]


def _field_rows(st: _Stats) -> list[list]:
    rows = []
    for entity, *_ in ENTITY_DOC:
        n = st.rows.get(entity, 0)
        for k, f in sorted(st.fields.get(entity, {}).items(), key=lambda kv: -kv[1].present):
            doc = FIELD_DOC.get(f"{entity}.{k}", "")
            if entity == "evidence":
                doc = "siehe Blatt Evidenz"
            types = ", ".join(t for t, _ in f.types.most_common())
            rows.append([entity, k, doc, types, round(100 * f.present / n, 1) if n else None, f.present,
                         f"≥{DISTINCT_CAP}" if len(f.distinct) >= DISTINCT_CAP else len(f.distinct), f.maxlen,
                         f.lo, f.hi, " ; ".join(f.examples)])
    return rows


def _attr_rows(attrs: dict, lexicon_attrs: set) -> list[list]:
    rows = []
    for a, d in sorted(attrs.items(), key=lambda x: -x[1]["n"]):
        doc = ATTR_DOC.get(a, "")
        rows.append([a, doc, _attr_origin(a, d["methods"], lexicon_attrs),
                     ", ".join(f"{k} {n}" for k, n in d["kinds"].most_common()), _counts(d["methods"]),
                     ", ".join(t for t, _ in d["types"].most_common()), d["n"], len(d["books"]), len(d["values"]),
                     " ; ".join(f"{v} ({n})" for v, n in d["values"].most_common(8)),
                     ", ".join(f"{k} {n}" for k, n in d["refs"].most_common()),
                     ", ".join(k for k, _ in d["evkeys"].most_common()), d["quote"]])
    return rows


def _example_rows(doc: dict) -> list[list]:
    rows = []
    for s in doc["sources"]:
        for f in s["findings"]:
            for e in f["found_by"]:
                rows.append([s["source_key"], s.get("section"), f["attribute"], _short(e.get("value", f["value"]), 120),
                             e["extraction_method"], e["method_version"], e.get("raw_text"),
                             _short(e["evidence"], 200) if e.get("evidence") is not None else None,
                             e.get("evidence_type"), e.get("reference_level"), e.get("source_available_at"),
                             e.get("created_at"), e.get("obs_key")])
    return rows

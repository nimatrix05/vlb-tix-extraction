"""test-book: one book from its name to the report, in a separate test folder.
Synthetic only: no network, no VLB-TIX, no paid API calls (search, discover, OCR and Gemini are faked)."""
from __future__ import annotations

import json
import shutil
from types import SimpleNamespace

import pytest

from conftest import ROOT
from bild_service.evidence import testbook as tb
from bild_service.evidence.ocr import FakeEngine
from bild_service.isbn import make_isbn13
from bild_service.sources import vlbtix_playwright as vp
from test_evidence import add_image

E1, E2 = make_isbn13("978399992000"), make_isbn13("978399992001")
HITS = [{"ean": E1, "title": "Falscher Titel", "author": "Jemand", "publisher": "Verlag X", "backlist": False},
        {"ean": E2, "title": "Testtitel", "author": "Autorin T", "publisher": "Verlag Y", "release_date": "01.09.2026",
         "backlist": False}]


class FakeGemini:
    def __init__(self):
        self.models = self
        self.calls = 0

    def generate_content(self, model, contents, config):
        self.calls += 1
        body = {"image_type": "marketing_banner", "unreadable": False, "observations": [
            {"attribute": "bestseller_claim", "value": "spiegel", "evidence_text": "Die SPIEGEL-Bestseller-Autorin",
             "reference_level": "author", "applies_to_current_book": False},
            {"attribute": "advertising_channel", "value": "paid_social_online", "evidence_text": "Große Online-Werbung",
             "reference_level": "current_book", "applies_to_current_book": True}]}
        return SimpleNamespace(text=json.dumps(body), candidates=[SimpleNamespace(finish_reason="STOP")],
                               usage_metadata=SimpleNamespace(prompt_token_count=2000, candidates_token_count=300))


@pytest.fixture
def tproj(project):
    s, conn = project
    shutil.copytree(ROOT / "config", s.root / "config")
    s.ocr_engine, s.ocr_fallback, s.ocr_workers = "fake", "", 1
    s.gemini_enabled, s.gemini_permission_reference, s.gemini_min_interval_s = True, "IT/legal test", 0
    s.gemini_mode = "all_relevant"
    return s, conn


def fake_discover(ts, tconn, ean):
    tconn.execute("INSERT INTO vlbtix_lookups(isbn13, status, product_page, images_saved, checked_at) "
                  "VALUES (?, 'found', 'https://www.vlbtix.de/p', 2, '2026-12-02T10:00:00+00:00')", (ean,))
    tconn.execute("INSERT INTO book_vlbtix_info(isbn13, release_date, seen_at) VALUES (?, '01.09.2026', ?)",
                  (ean, "2026-12-02T10:00:00+00:00"))
    add_image(tconn, ts, ean, "img_001", "Cover & Inhalt", (120, 20, 20), ["Autorin T", "Testtitel", "SPIEGEL",
                                                                           "Bestseller"])
    add_image(tconn, ts, ean, "img_002", "Bühne: Herbst", (20, 20, 120),
              ["SPITZENTITEL", "Große Online-Werbung", "Die SPIEGEL-Bestseller-Autorin", "Instagram", "Plakat"])
    tconn.commit()
    return {"books": 1, "found": 1, "images_saved": 2, "stopped_reason": None, "images": [], "relations": []}


def test_isolated_settings_keep_main_paths_apart(tproj):
    s, _ = tproj
    ts = tb.isolated_settings(s, E2, "20261202_100000", "ambiguous_only")
    assert ts.db_path != s.db_path and "test_runs" in str(ts.db_path) and ts.root == s.root
    assert ts.images_dir.endswith(f"20261202_100000_{E2}/images") and ts.outputs_dir.startswith("outputs/test_runs/")
    assert ts.gemini_mode == "ambiguous_only" and s.gemini_mode == "all_relevant"
    assert ts.vlbtix_profile_dir == s.vlbtix_profile_dir          # same login, same config files
    s.feature_store_auto_push = True
    assert tb.isolated_settings(s, E2, "20261202_100000").feature_store_auto_push is False   # tests never pushed


def test_whole_workflow_in_test_folder(tproj):
    pytest.importorskip("google.genai")
    s, conn = tproj
    g = FakeGemini()
    answers = iter(["7", "2"])                                    # 7 = invalid -> asked again
    r = tb.run_test_book(conn, s, query="Testtitel Autorin T", ask=lambda q: next(answers),
                         searcher=lambda st, q: HITS, discoverer=fake_discover, gemini_confirmed=True,
                         extraction_kwargs={"ocr_engine": FakeEngine(), "gemini_client": g}, stamp="20261202_100000")
    assert r["status"] == "completed", r
    assert r["isbn"] == E2 and r["title"] == "Testtitel" and r["in_main_database"] is False
    assert r["summary"]["images"] == 2 and r["summary"]["ocr_read"] == 2 and g.calls >= 1
    assert r["summary"]["gemini_findings"] >= 2 and r["summary"]["gemini_cost_usd"] > 0
    # main database untouched
    for t in ("books", "images", "observations", "api_usage", "captures"):
        assert conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] == 0, t
    # report
    from openpyxl import load_workbook
    wb = load_workbook(r["report"])
    assert wb.sheetnames == ["Summary", "Steps", "Images", "OCR_Text", "OCR_Findings", "Gemini_Answers",
                             "Open_Questions", "Features"]
    steps = [row[0] for row in wb["Steps"].iter_rows(min_row=2, values_only=True)]
    assert steps[:3] == ["1 Titelsuche", "2 Auswahl", "3 VLB-TIX-Seite + Bilder"] and "4 gemini" in steps
    imgs = {row[0]: row for row in wb["Images"].iter_rows(min_row=2, values_only=True)}
    assert imgs["img_002"][11] == "ja"
    ocr_text = {row[0]: row[2] for row in wb["OCR_Text"].iter_rows(min_row=2, values_only=True)}
    assert "SPITZENTITEL" in ocr_text["img_002"]
    gem = [row for row in wb["Gemini_Answers"].iter_rows(min_row=2, values_only=True)]
    assert any(row[2] == "bestseller_claim" and row[4] == "author" for row in gem)
    openq = [row for row in wb["Open_Questions"].iter_rows(min_row=2, values_only=True)]
    assert openq and all(row[5] for row in openq)
    assert any(row[5] == "answered by Gemini" and "bestseller_claim" in (row[6] or "") for row in openq)
    summary = {row[0]: row[1] for row in wb["Summary"].iter_rows(values_only=True)}
    assert summary["EAN"] == E2 and summary["Already in main lists?"] == "no"
    assert summary["Release date (VLB-TIX)"] == "01.09.2026"


def test_fresh_run_twice_and_isbn_shortcut(tproj):
    pytest.importorskip("google.genai")
    s, conn = tproj
    kw = dict(searcher=None, discoverer=fake_discover, gemini_confirmed=True)
    g1, g2 = FakeGemini(), FakeGemini()
    r1 = tb.run_test_book(conn, s, isbn=E2, extraction_kwargs={"ocr_engine": FakeEngine(), "gemini_client": g1},
                          stamp="20261202_110000", **kw)
    r2 = tb.run_test_book(conn, s, isbn=E2, extraction_kwargs={"ocr_engine": FakeEngine(), "gemini_client": g2},
                          stamp="20261202_120000", **kw)
    assert r1["test_folder"] != r2["test_folder"] and g1.calls == g2.calls >= 1      # nothing cached between runs


def test_gemini_off_marks_questions_open(tproj):
    s, conn = tproj
    r = tb.run_test_book(conn, s, isbn=E2, gemini_mode="off", discoverer=fake_discover,
                         extraction_kwargs={"ocr_engine": FakeEngine()}, stamp="20261202_130000")
    from openpyxl import load_workbook
    wb = load_workbook(r["report"])
    openq = [row for row in wb["Open_Questions"].iter_rows(min_row=2, values_only=True)]
    assert r["status"] == "completed" and r["summary"]["gemini_images_sent"] == 0
    assert openq and {row[5] for row in openq} == {"Gemini off"}


def test_no_hits_cancel_and_bad_input(tproj):
    s, conn = tproj
    assert tb.run_test_book(conn, s, query="xyz", searcher=lambda st, q: [])["status"] == "no_hits"
    assert tb.run_test_book(conn, s, query="Test", searcher=lambda st, q: HITS, ask=lambda q: "q")["status"] == "cancelled"
    with pytest.raises(ValueError, match="nur 2"):
        tb.run_test_book(conn, s, query="Test", searcher=lambda st, q: HITS, pick=5)
    with pytest.raises(ValueError, match="Buchtitel"):
        tb.run_test_book(conn, s)
    with pytest.raises(ValueError, match="gültige"):
        tb.run_test_book(conn, s, isbn="12345")
    assert not (s.root / "data" / "test_runs").exists()            # nothing created before a book is chosen


def test_book_not_found_still_writes_report(tproj):
    s, conn = tproj
    r = tb.run_test_book(conn, s, query="Test", searcher=lambda st, q: HITS, pick=1,
                         discoverer=lambda ts, tc, e: {"found": 0, "images_saved": 0, "not_found": [e]},
                         stamp="20261202_140000")
    assert r["status"] == "not_found" and r["report"].endswith(".xlsx")


def test_login_expired_is_reported(tproj):
    s, conn = tproj
    r = tb.run_test_book(conn, s, isbn=E2, stamp="20261202_150000",
                         discoverer=lambda ts, tc, e: {"found": 0, "images_saved": 0,
                                                       "stopped_reason": "VLB-TIX session expired"})
    assert r["status"] == "failed" and "session expired" in r["error"]


# ------------------------------------------------------------------------------------- VLB-TIX title search
def test_search_hit_parsing():
    h = vp.search_hit({"ean": E2, "text": "Testtitel\nRoman\nvon Autorin T\nVerlag Y\nHardcover\nEUR 24,00\n"
                                          "ET: 01.09.2026\n978-3-9999-2001-?\nLieferbar"})
    assert h["ean"] == E2 and h["title"] == "Testtitel" and h["author"] == "Autorin T"
    assert h["release_date"] == "01.09.2026" and h["publisher"] == "Verlag Y"
    assert E2 in tb.format_hits([h]) and "von Autorin T" in tb.format_hits([h])


class FakePage:
    """Search page: current titles show nothing, the backlist shows two cards."""
    def __init__(self, cards):
        self.cards, self.urls, self.url = cards, [], ""

    def goto(self, url, wait_until=None, timeout=None):
        self.urls.append(url)
        self.url = url
        return SimpleNamespace(status=200)

    def content(self):
        return "<html><body>Produkte finden</body></html>"

    def wait_for_function(self, js, timeout=None, arg=None):
        if len(self.urls) == 1:
            raise TimeoutError("no EAN shown")

    def wait_for_timeout(self, ms):
        pass

    def evaluate(self, js, arg=None):
        return self.cards


def test_search_titles_falls_back_to_backlist(tproj, monkeypatch):
    s, _ = tproj
    s.vlbtix_search_url_template = "https://www.vlbtix.de/app/search?qp={qp}"
    s.vlbtix_allowed_page_domains = ["www.vlbtix.de"]
    s.vlbtix_page_interval_s = s.min_request_interval_s = 0
    monkeypatch.setattr(vp, "check_url", lambda url, domains, allow_http=False: url)      # no DNS in tests
    page = FakePage([{"ean": E1, "text": "Titel 1\nvon A\nV1\n978..."}, {"ean": E2, "text": "Titel 2\nvon B\nV2"}])
    hits = vp.VlbTixPlaywrightSource(s).search_titles(page, "Titel")
    assert [h["ean"] for h in hits] == [E1, E2] and all(h["backlist"] for h in hits) and len(page.urls) == 2
    assert vp.vlbtix_qp_decode(page.urls[0].split("qp=")[1]).find(b"Titel") > 0
    s.vlbtix_search_url_template = "https://www.vlbtix.de/app/search?q={isbn}"
    with pytest.raises(RuntimeError, match="qp"):
        vp.VlbTixPlaywrightSource(s).search_titles(page, "Titel")


def test_search_needs_permission(tproj):
    s, _ = tproj
    with pytest.raises(RuntimeError, match="ausgeschaltet"):
        vp.search_products(s, "Titel")


def test_search_cards_js_in_real_browser():
    """The card finder on a synthetic result page (list of 2) and a single-result page."""
    pw = pytest.importorskip("playwright.sync_api")
    html_list = f"""<html><body><header>VLB-TIX Produkte finden <nav>Merkliste Vorschauen</nav></header>
      <ul class="results">
        <li><img src="a.jpg"><h3>Erster Titel</h3><p>von Autor Eins</p><p>Verlag A</p><p>Hardcover</p>
            <p>EUR 22,00</p><p>ET: 15.08.2026</p><span>978-3-9999-2000-{E1[-1]}</span></li>
        <li><img src="b.jpg"><h3>Zweiter Titel</h3><p>von Autorin Zwei</p><p>Verlag B</p><p>ET: 01.09.2026</p>
            <span>{E2}</span></li>
      </ul></body></html>"""
    html_one = f"""<html><body><div id="app"><header>VLB-TIX Produkte finden {'Menü ' * 300}</header>
      <main><div class="card"><h3>Einziger Titel</h3><p>von Autorin Drei</p><p>Verlag C</p><span>{E2}</span></div>
      </main></div></body></html>"""
    try:
        with pw.sync_playwright() as p:
            b = p.chromium.launch()
            page = b.new_page()
            page.set_content(html_list)
            cards = page.evaluate(vp._JS_SEARCH_CARDS, 1200)
            page.set_content(html_one)
            one = page.evaluate(vp._JS_SEARCH_CARDS, 1200)
            assert page.evaluate(vp._JS_HAS_ANY_EAN)
            b.close()
    except Exception as e:                                     # no browser in this environment
        if "Executable doesn't exist" in str(e) or "BrowserType.launch" in str(e):
            pytest.skip("no Chromium available")
        raise
    hits = [vp.search_hit(c) for c in cards]
    assert [h["ean"] for h in hits] == [E1, E2]
    assert hits[0]["title"] == "Erster Titel" and hits[0]["author"] == "Autor Eins" and hits[1]["author"] == "Autorin Zwei"
    assert hits[0]["release_date"] == "15.08.2026"
    assert len(one) == 1 and vp.search_hit(one[0])["title"] == "Einziger Titel" and "Menü" not in one[0]["text"]


def test_search_hit_real_vlbtix_cards():
    """Card texts as VLB-TIX showed them (search 'Der Nachbar Fitzek', Dec 2026): badge above the title,
    narrator after the author, packages without 'von', 'Marketing'/'Werbemittel' markers."""
    audio = ("Position 1\nDer Nachbar\nvon Sebastian Fitzek, gelesen von Simon Jäger\nArgon\n"
             "Audio-DiscMP3Hörbuch1 Disc8 Stunden\nNotizen hinzufügen\nEUR 12,00\nET: 30.12.2026\n978-3-8398-9802-4\nLieferbar")
    tb_ = ("Position 2\nBestseller\nDer Nachbar\nPsychothriller\nvon Sebastian Fitzek\nKnaur Taschenbuch\n"
           "TaschenbuchText368 Seiten\nMarketing\nWerbemittel\nNotizen hinzufügen\nEUR 12,99\nET: 30.12.2026\n"
           "AT: 18.12.2026\n978-3-426-52125-0\nNoch nicht lieferbar")
    pack = ("Position 3\nAktion\nBackliste zu Sebastian Fitzek, Der Nachbar (TB)\nDroemer Knaur\nAktion10 Produkte\n"
            "Notizen hinzufügen\nEUR 129,90\nET: 30.12.2026\n978-3-426-95615-1\nNoch nicht lieferbar")
    a, t, p = (vp.search_hit({"ean": e, "text": x}) for e, x in
               (("9783839898024", audio), ("9783426521250", tb_), ("9783426956151", pack)))
    assert (a["title"], a["author"], a["publisher"], a["form"], a["marketing"]) == \
        ("Der Nachbar", "Sebastian Fitzek", "Argon", "Hörbuch", False)
    assert (t["title"], t["author"], t["form"], t["badges"], t["marketing"]) == \
        ("Der Nachbar", "Sebastian Fitzek", "Taschenbuch", ["Bestseller"], True)
    assert (p["title"], p["publisher"], p["form"], p["badges"]) == \
        ("Backliste zu Sebastian Fitzek, Der Nachbar (TB)", "Droemer Knaur", "Aktionspaket", ["Aktion"])
    shown = tb.format_hits([a, t, p])
    assert "[Marketing] | [Bestseller]" in shown and "am besten zum Testen" in shown and "Hörbuch" in shown

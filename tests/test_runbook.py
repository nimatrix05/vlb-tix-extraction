"""run-book: ONE book by ASIN / ISBN / title -> VLB-TIX visit -> OCR + Gemini -> shared fact store, in the main DB.
Synthetic only: VLB-TIX, OCR, Gemini and the store are faked (no network, no paid calls)."""
from __future__ import annotations

import pytest

from pipeline.cli import build_parser
from pipeline.evidence import push_store as ps
from pipeline.evidence import runbook as rb
from pipeline.evidence.captures import record_capture
from pipeline.evidence.ocr import FakeEngine
from pipeline.isbn import make_isbn13
from test_evidence import add_image
from test_push_store import FakeStore, client
from test_testbook import FakeGemini, tproj  # noqa: F401  (tproj is a fixture)

E = make_isbn13("978399993000")
OTHER = make_isbn13("978399993001")
TODAY = "2026-12-04"


def isbn10(e13: str) -> str:
    body = e13[3:12]
    chk = (11 - sum((10 - i) * int(c) for i, c in enumerate(body)) % 11) % 11
    return body + ("X" if chk == 10 else str(chk))


A = isbn10(E)
HIT = {"ean": E, "title": "Testtitel", "author": "Autorin T", "publisher": "Verlag Y", "release_date": "01.09.2026"}


class Discover:
    """Fake VLB-TIX visit: saves two images and records the visit like the real discover does."""
    def __init__(self, stopped=None, found=True):
        self.calls, self.stopped, self.found = 0, stopped, found

    def __call__(self, s, conn, ean):
        self.calls += 1
        if self.stopped or not self.found:
            return {"found": 0, "images_saved": 0, "stopped_reason": self.stopped}
        if not conn.execute("SELECT 1 FROM images WHERE isbn13=?", (ean,)).fetchone():
            conn.execute("INSERT INTO book_vlbtix_info(isbn13, release_date, seen_at) VALUES (?, '01.09.2026', ?)",
                         (ean, TODAY))
            add_image(conn, s, ean, "img_001", "Cover & Inhalt", (120, 20, 20), ["Testtitel", "SPIEGEL", "Bestseller"])
            add_image(conn, s, ean, "img_002", "Bühne: Herbst", (20, 20, 120),
                      ["Große Online-Werbung", "Instagram", "Plakat"])
        conn.execute("INSERT OR REPLACE INTO vlbtix_lookups(isbn13, status, product_page, images_saved, checked_at) "
                     "VALUES (?, 'found', 'https://www.vlbtix.de/p', 2, ?)", (ean, TODAY + "T10:00:00+00:00"))
        ids = [r[0] for r in conn.execute("SELECT source_id FROM image_sources WHERE isbn13=?", (ean,))]
        record_capture(conn, ean, "https://www.vlbtix.de/p", ids, ["Cover & Inhalt", "Bühne"],
                       captured_at=f"{TODAY}T10:{self.calls:02d}:00+00:00")
        conn.commit()
        return {"found": 1, "images_saved": 2 if self.calls == 1 else 0, "images_duplicate": 0 if self.calls == 1 else 2,
                "stopped_reason": None}


@pytest.fixture
def rproj(tproj, monkeypatch):  # noqa: F811
    s, conn = tproj
    s.feature_store_url, s.feature_store_allow_http = "http://store.test:8000", True
    monkeypatch.setenv(ps.TOKEN_ENV, "fs_testtoken")
    # another book with an image nobody has read yet: run-book must leave it alone (no OCR, no Gemini)
    conn.execute("INSERT INTO books(book_id, isbn13, status, created_at, updated_at) VALUES (?,?,?,?,?)",
                 ("bk_" + OTHER, OTHER, "new", TODAY, TODAY))
    add_image(conn, s, OTHER, "img_001", "Bühne", (20, 120, 20), ["Spitzentitel", "Bestseller"])
    conn.commit()
    return s, conn


def run(s, conn, fake=None, disc=None, g=None, **kw):
    return rb.run_book(conn, s, searcher=lambda st, q: [HIT], discoverer=disc or Discover(), gemini_confirmed=True,
                       store_client=client(fake or FakeStore()), today=TODAY,
                       extraction_kwargs={"ocr_engine": FakeEngine(), "gemini_client": g or FakeGemini()}, **kw)


def test_resolve_ids(project):
    s, conn = project
    assert rb.resolve_ids(conn, asin="3498007122") == ("9783498007126", "3498007122")
    assert rb.resolve_ids(conn, isbn="978-3-498-00712-6") == ("9783498007126", None)   # ASIN never invented
    with pytest.raises(ValueError, match="not an ISBN-10"):
        rb.resolve_ids(conn, asin="B0ABCDEFGH")
    conn.execute("INSERT INTO books(book_id, isbn13, asin, status, created_at, updated_at) VALUES (?,?,?,?,?,?)",
                 ("bk_" + E, E, "B0ABCDEFGH", "new", TODAY, TODAY))
    assert rb.resolve_ids(conn, asin="b0abcdefgh") == (E, "B0ABCDEFGH")              # e-book ASIN via the list
    assert rb.resolve_ids(conn, isbn=E) == (E, "B0ABCDEFGH")
    with pytest.raises(ValueError, match="belongs to ISBN"):
        rb.resolve_ids(conn, asin="3498007122", isbn=E)
    with pytest.raises(ValueError, match="10 letters"):
        rb.resolve_ids(conn, asin="123")


def test_ensure_book_fills_only_empty_fields(project):
    s, conn = project
    a, notes = rb.ensure_book(conn, E, A, {"title": None, "author": "Autorin T"})
    assert a == A and notes == ["added to your book list"]
    a, notes = rb.ensure_book(conn, E, "3498007122", {"title": "Testtitel", "author": "Someone Else"})
    row = conn.execute("SELECT asin, title, author FROM books WHERE isbn13=?", (E,)).fetchone()
    assert a == A and tuple(row) == (A, "Testtitel", "Autorin T")                     # nothing overwritten
    assert any("differs" in n for n in notes) and any("title" in n for n in notes)


def test_run_book_from_asin_to_store(rproj):
    pytest.importorskip("google.genai")
    s, conn = rproj
    fake, disc, g = FakeStore(), Discover(), FakeGemini()
    r = run(s, conn, fake, disc, g, asin=A)
    assert r["status"] == "stored", r.get("summary_text")
    assert disc.calls == 1 and g.calls >= 1
    row = conn.execute("SELECT asin, title, author, publication_date FROM books WHERE isbn13=?", (E,)).fetchone()
    assert tuple(row) == (A, "Testtitel", "Autorin T", "2026-09-01")                  # filled from the VLB-TIX card
    assert r["push_this_book"]["new"] > 0 and r["push_this_book"]["rejected"] == 0
    sent = [f for c in fake.calls if c[1] == "/v1/observations:batch" for f in c[2]["observations"]]
    assert sent and {f["isbn13"] for f in sent} == {E} and all(f["asin"] == A for f in sent)
    assert {f["method"] for f in sent} >= {"ocr_rule", "gemini", "page_structure"}
    # only this book went to OCR / Gemini
    read = {r_[0] for r_ in conn.execute("SELECT i.isbn13 FROM ocr_results o JOIN images i ON i.sha256=o.sha256")}
    asked = {r_[0] for r_ in conn.execute("SELECT i.isbn13 FROM api_usage u JOIN images i ON i.sha256=u.sha256")}
    assert read == {E} and asked == {E}
    t = r["summary_text"]
    assert f"ASIN {A}" in t and "Testtitel" in t and "AFTER release" in t and "img_002" in t
    assert "OCR + Gemini" in t and f"http://store.test:8000/v1/books/{A}/evidence" in t
    assert (s.path(s.outputs_dir) / "run_book").glob("run_book_*.txt")

    # same day again: no second visit, nothing new to store
    fake2, disc2 = FakeStore(), Discover()
    r2 = run(s, conn, fake2, disc2, asin=A)
    assert disc2.calls == 0 and r2["status"] == "stored" and r2["push_this_book"]["new"] == 0
    assert "already visited today" in r2["summary_text"]
    # --force-visit: a new visit (second capture) even on the same day
    disc3 = Discover()
    disc3.calls = 1                                             # images exist already -> duplicates
    r3 = run(s, conn, FakeStore(), disc3, asin=A, force_visit=True)
    assert disc3.calls == 2 and r3["status"] == "stored"
    assert conn.execute("SELECT COUNT(*) FROM captures WHERE isbn13=?", (E,)).fetchone()[0] == 2


def test_title_search_path(rproj):
    pytest.importorskip("google.genai")
    s, conn = rproj
    r = run(s, conn, query="Testtitel Autorin T", pick=1)
    assert r["status"] == "stored" and r["isbn13"] == E and r["asin"] is None
    assert "ASIN (none" in r["summary_text"]


def test_no_token_stops_before_scraping(rproj, monkeypatch):
    s, conn = rproj
    monkeypatch.delenv(ps.TOKEN_ENV)
    disc = Discover()
    with pytest.raises(ps.StoreError, match="--no-push"):
        run(s, conn, disc=disc, asin=A)
    assert disc.calls == 0 and conn.execute("SELECT COUNT(*) FROM books WHERE isbn13=?", (E,)).fetchone()[0] == 0


def test_expired_login_stops_cleanly(rproj):
    s, conn = rproj
    disc = Discover(stopped="VLB-TIX session expired or not logged in. Re-authenticate: python -m pipeline vlbtix-login")
    r = run(s, conn, disc=disc, asin=A)
    assert r["status"] == "needs_login" and "vlbtix-login" in r["summary_text"]
    assert conn.execute("SELECT COUNT(*) FROM ocr_results").fetchone()[0] == 0


def test_not_found_and_no_visit_without_images(rproj):
    s, conn = rproj
    assert run(s, conn, disc=Discover(found=False), asin=A)["status"] == "not_found"
    r = run(s, conn, asin=A, no_visit=True)
    assert r["status"] == "no_images" and "--no-visit" in r["summary_text"]


def test_store_refuses_token_facts_stay_queued(rproj):
    pytest.importorskip("google.genai")
    s, conn = rproj
    r = run(s, conn, FakeStore(status=401), asin=A)
    assert r["status"] == "extracted_not_stored" and "Stored    NO" in r["summary_text"]
    assert conn.execute("SELECT COUNT(*) FROM observations WHERE isbn13=? AND extraction_method='ocr_rule'",
                        (E,)).fetchone()[0] > 0                    # extraction kept
    r2 = run(s, conn, FakeStore(), asin=A)                          # store back: the queued facts go out
    assert r2["status"] == "stored" and r2["push_this_book"]["new"] > 0


def test_no_push_only_extracts(rproj, monkeypatch):
    pytest.importorskip("google.genai")
    s, conn = rproj
    monkeypatch.delenv(ps.TOKEN_ENV)                               # not needed with --no-push
    fake = FakeStore()
    r = run(s, conn, fake, asin=A, push_enabled=False)
    assert r["status"] == "extracted" and fake.calls == [] and "--no-push" in r["summary_text"]


def test_cli_parses_run_book():
    a = build_parser().parse_args(["run-book", "--asin", "3498007122", "--gemini-mode", "off", "--url",
                                   "http://127.0.0.1:8000"])
    assert a.cmd == "run-book" and a.asin == "3498007122" and a.gemini_mode == "off" and not a.no_push
    assert build_parser().parse_args(["run-book", "Euch", "--author", "Fallwickl", "--pick", "1"]).title == "Euch"


# ------------------------------------------------------------------------------------------------ fixes 04.12.
from pipeline.evidence.observations import Lexicon, observe_pages  # noqa: E402
from pipeline.sources import vlbtix_playwright as vp  # noqa: E402

PREMIUM_CARD = ("Position 1\nZum Premium-Zugang\nHaltet euch fest\nRoman\nvon Mareike Fallwickl\nRowohlt\n"
                "HardcoverText400 Seiten\nMarketing\nNotizen hinzufügen\nEUR 24,00\nET: 06.10.2026\n978-3-498-00712-6\n"
                "Lieferbar")


def test_premium_link_is_never_a_title():
    h = vp.search_hit({"ean": "9783498007126", "text": PREMIUM_CARD})
    assert h["title"] == "Haltet euch fest" and h["author"] == "Mareike Fallwickl" and h["publisher"] == "Rowohlt"
    no_title = PREMIUM_CARD.replace("Haltet euch fest\nRoman\n", "")
    h2 = vp.search_hit({"ean": "9783498007126", "text": no_title})
    assert h2["title"] is None and h2["publisher"] == "Rowohlt"            # never the publisher as title
    assert vp.looks_like_ui_text("Zum Premium-Zugang") and not vp.looks_like_ui_text("Haltet euch fest")


def test_wrong_title_is_repaired(project):
    s, conn = project
    conn.execute("INSERT INTO books(book_id, isbn13, title, status, created_at, updated_at) VALUES (?,?,?,?,?,?)",
                 ("bk_" + E, E, "Zum Premium-Zugang", "new", TODAY, TODAY))
    _, notes = rb.ensure_book(conn, E, None, {"title": "Zum Premium-Zugang"})   # junk from the card: not written
    assert conn.execute("SELECT title FROM books WHERE isbn13=?", (E,)).fetchone()[0] is None
    assert any("wrong title" in n for n in notes)
    rb.ensure_book(conn, E, None, {"title": "Testtitel"})
    assert conn.execute("SELECT title FROM books WHERE isbn13=?", (E,)).fetchone()[0] == "Testtitel"


def test_run_book_repairs_wrong_title_from_card(rproj):
    pytest.importorskip("google.genai")
    s, conn = rproj
    conn.execute("INSERT INTO books(book_id, isbn13, asin, title, status, created_at, updated_at) "
                 "VALUES (?,?,?,?,?,?,?)", ("bk_" + E, E, A, "Zum Premium-Zugang", "new", TODAY, TODAY))
    r = run(s, conn, asin=A)
    assert conn.execute("SELECT title FROM books WHERE isbn13=?", (E,)).fetchone()[0] == "Testtitel"
    assert "wrong title" in r["summary_text"] and "Testtitel" in r["summary_text"]


def test_section_of_preview_or_other_product_is_the_top_heading():
    assert vp.page_section({"section": "Bühne: Haltet euch fest"}) == "Bühne"
    assert vp.page_section({"section": "BUCHSZENE Ausgabe 4/2026", "related_section": True,
                            "top": "Enthalten in Vorschauen"}) == "Enthalten in Vorschauen"
    assert vp.page_section({"section": "The Horus Heresy - Das Landungsfeld-Massaker", "other": True, "top": ""}) == ""


def test_collect_js_reports_top_heading_in_real_browser():
    pw = pytest.importorskip("playwright.sync_api")
    html = """<html><body><h2>Bühne: Haltet euch fest</h2><img src="b.png" width="300" height="100">
      <h2>Enthalten in Vorschauen</h2><div><h3>BUCHSZENE Ausgabe 4/2026</h3><img src="v.png"><p>233 Produkte</p></div>
      </body></html>"""
    try:
        with pw.sync_playwright() as p:
            b = p.chromium.launch()
            page = b.new_page()
            page.set_content(html)
            imgs = page.evaluate(vp._JS_COLLECT, [["9783498007126", "3498007122"],
                                                  ["Bühne", "Enthalten in Vorschauen"], ["Enthalten in Vorschauen"]])
            b.close()
    except Exception as e:
        if "Executable doesn't exist" in str(e) or "BrowserType.launch" in str(e):
            pytest.skip("no Chromium available")
        raise
    by = {i["url"].rsplit("/", 1)[-1]: i for i in imgs}
    assert by["v.png"]["section"] == "BUCHSZENE Ausgabe 4/2026" and by["v.png"]["top"] == "Enthalten in Vorschauen"
    assert {vp.page_section(i) for i in imgs} == {"Bühne", "Enthalten in Vorschauen"}


def test_pages_v2_clean_sections_and_dated_previews(project):
    s, conn = project
    conn.execute("INSERT INTO books(book_id, isbn13, status, created_at, updated_at) VALUES (?,?,?,?,?)",
                 ("bk_" + E, E, "new", TODAY, TODAY))
    record_capture(conn, E, "https://www.vlbtix.de/p", [], ["Bühne", "Enthalten in Vorschauen",
                                                            "BUCHSZENE Ausgabe 4/2026", "Anderes Buch"],
                   captured_at=TODAY + "T10:00:00+00:00")
    conn.executemany("INSERT INTO preview_memberships(isbn13, preview_name, preview_publisher, preview_date, "
                     "product_count, preview_url, seen_at, kind) VALUES (?,?,?,?,?,?,?,?)",
                     [(E, "BUCHSZENE Ausgabe 4/2026", "Buchwerbung der Neun GmbH", "12.11.2026", 233, "u1",
                       TODAY + "T09:59:58+00:00", "preview"),
                      (E, "KUDU 21. Ausgabe - Herbst 2026", "Buchwert", "24.09.2026", 177, "u2",
                       TODAY + "T09:59:59+00:00", "preview"),
                      (E, "Alte Vorschau", "X", "01.01.2026", 5, "u3", "2026-11-01T10:00:00+00:00", "preview")])
    conn.execute("INSERT INTO product_relations(isbn13, relation, related_ean, title, seen_at) VALUES (?,?,?,?,?)",
                 (E, "Ähnliches Produkt", OTHER, "Anderes Buch", TODAY))
    conn.commit()
    observe_pages(conn)
    secs = {r[0] for r in conn.execute("SELECT value_json FROM observations WHERE attribute='page_section_present'")}
    assert secs == {'"Bühne"', '"Enthalten in Vorschauen"'}                     # names are not sections
    prev = conn.execute("SELECT value_json, source_available_at, capture_id, raw_text FROM observations "
                        "WHERE attribute='preview_listing' ORDER BY source_available_at").fetchall()
    assert [p[1] for p in prev] == ["2026-09-24", "2026-11-12"]               # dated by the preview itself
    assert all(p[2] for p in prev) and "233 Produkte" in prev[1][3]
    # 'Alte Vorschau' was seen on a day without a visit -> not dated back to another visit


def test_lexicon_v3_finds_the_missed_marketing_words():
    import yaml
    from conftest import ROOT
    lex = Lexicon(yaml.safe_load((ROOT / "config" / "ocr_lexicon.yaml").read_text(encoding="utf-8")))
    text = ("Reichweitenstarke\nOnline-Marketing-Kampagne\nPinterest\nGoogle\nNewsletter-Werbung\nContent Special und\n"
            "Buchclub-Material auf rowohlt.de\nCommunity-Marketing\nMADELS, DIE LESEN.")
    hits = {(a, v) for a, v, _, _ in lex.match(text)}
    assert {("advertising_channel", "community"), ("social_platform_mention", "pinterest"),
            ("social_platform_mention", "google"), ("content_marketing", "content_special"),
            ("content_marketing", "book_club_material"), ("advertising_channel", "paid_social_online")} <= hits
    ads = {(a, v) for a, v, _, _ in lex.match("Reichweitenstarke Google-Display-Kampagne")}
    assert ("advertising_channel", "search_ads") in ads and ("social_platform_mention", "google") not in ads
    ev = {(a, v) for a, v, _, _ in lex.match("Stapelkreuz, Live-Talk mit der Autorin, Frankfurter Buchmesse")}
    assert {("pos_material", "stapelkreuz"), ("event_mention", "live_event"), ("event_mention", "buchmesse")} <= ev

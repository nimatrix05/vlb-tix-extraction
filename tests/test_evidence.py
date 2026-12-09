"""Evidence layer: captures, OCR cache, similarity, relevance filter, observations, features, export, colleague
import, Gemini (mocked), runner and app. No network, no VLB-TIX, no paid API calls."""
from __future__ import annotations

import csv
import hashlib
import json
import shutil
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image, ImageDraw

from conftest import ROOT, write
from bild_service.books import import_books
from bild_service.evidence import captures as cap
from bild_service.evidence import features as feat
from bild_service.evidence import observations as obs
from bild_service.evidence.colleague import conflicts, import_observations
from bild_service.evidence.export import export_novi, export_text_and_observations
from bild_service.evidence.ocr import FakeEngine, run_ocr
from bild_service.evidence.relevance import decide_all
from bild_service.evidence.runner import extraction_status, run_extraction, stop_file
from bild_service.evidence.similarity import compute_hashes, find_similar
from bild_service.isbn import make_isbn13

B1, B2, B3 = make_isbn13("978399991000"), make_isbn13("978399991001"), make_isbn13("978399991002")


def picture(path: Path, color, size=(600, 400), text_box=True):
    path.parent.mkdir(parents=True, exist_ok=True)
    im = Image.new("RGB", size, color)
    if text_box:
        ImageDraw.Draw(im).rectangle([20, 20, size[0] // 2, size[1] // 3], fill=(255, 255, 255))
    im.save(path)
    return hashlib.sha256(path.read_bytes()).hexdigest()


def add_image(conn, s, isbn, img, section, color, ocr_lines=None, size=(600, 400), copy_of=None):
    rel = f"{isbn}/{img}.png"
    p = s.path(s.images_dir) / rel
    if copy_of:
        p.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(copy_of, p)
        sha = hashlib.sha256(p.read_bytes()).hexdigest()
    else:
        sha = picture(p, color, size)
    if ocr_lines is not None:
        Path(str(p) + ".ocr.json").write_text(json.dumps(
            [{"text": t, "score": 0.95, "box": [10, 10 + 30 * i, 300, 35 + 30 * i]} for i, t in enumerate(ocr_lines)]),
            encoding="utf-8")
    conn.execute("INSERT INTO image_sources(isbn13, url, source_page, method, rights_note, status, image_id, "
                 "discovered_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
                 (isbn, f"https://api.vlb.de/{isbn}/{img}", "https://www.vlbtix.de/p", "test",
                  f"VLB-TIX section '{section}'; basis: test approval", "downloaded", img, "2026-11-18", "2026-11-18"))
    conn.execute("INSERT INTO images(image_key, isbn13, image_id, source_url, local_path, sha256, width, height, format, "
                 "bytes, downloaded_at, rights_note) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                 (f"{isbn}_{img}", isbn, img, f"https://api.vlb.de/{isbn}/{img}", rel, sha, size[0], size[1], "PNG",
                  p.stat().st_size, "2026-11-18T10:00:00+00:00", f"VLB-TIX section '{section}'; basis: test approval"))
    return p, sha


@pytest.fixture
def ev(project, tmp_path):
    s, conn = project
    shutil.copytree(ROOT / "config", s.root / "config")
    s.ocr_engine, s.ocr_fallback, s.ocr_workers = "fake", "", 1
    import_books(conn, write(tmp_path / "b.csv", f"isbn13,asin,title,author,publication_date\n"
                             f"{B1},3999910006,Titel A,Autorin A,2027-03-01\n{B2},399991001X,Titel B,Autorin B,2025-01-01\n"
                             f"{B3},0999910026,Titel C,Autorin A,2027-01-01\n"))
    for isbn in (B1, B2, B3):
        conn.execute("INSERT INTO vlbtix_lookups(isbn13, status, product_page, images_saved, checked_at) "
                     "VALUES (?, 'found', 'https://www.vlbtix.de/p', 1, '2026-11-18T10:00:00+00:00')", (isbn,))
    p1, _ = add_image(conn, s, B1, "img_001", "Bühne: Herbst", (200, 30, 30),
                      ["SPITZENTITEL", "Große Online-Werbung", "Leserunde auf Vorablesen", "Die SPIEGEL-Bestseller",
                       "234,3 Tsd. Follower auf TikTok"])
    add_image(conn, s, B1, "img_002", "Autor / Autorin", (30, 30, 200), [])
    add_image(conn, s, B1, "img_003", "Marketing", (30, 200, 30), ["Instagram", "Newsletter", "Plakat"])
    add_image(conn, s, B2, "img_001", "Cover & Inhalt", (90, 90, 90), ["Die Bestsellerautorin von X"])
    add_image(conn, s, B3, "img_001", "Bühne", None, ["SPITZENTITEL", "Große Online-Werbung", "Leserunde auf Vorablesen",
                                                      "Die SPIEGEL-Bestseller", "234,3 Tsd. Follower auf TikTok"],
              copy_of=p1)                                         # same picture as B1 img_001, same author
    conn.commit()
    return s, conn


def run_all(s, conn, stages=None):
    return run_extraction(conn, s, stages, ocr_engine=FakeEngine())


# --------------------------------------------------------------------------------------------- captures
def test_captures_backfill_record_and_revisit(ev):
    s, conn = ev
    assert cap.backfill_captures(conn)["captures_backfilled"] == 3
    assert cap.backfill_captures(conn)["captures_backfilled"] == 0               # idempotent
    imgs = conn.execute("SELECT COUNT(*) FROM capture_images").fetchone()[0]
    assert imgs == 5
    src = [r[0] for r in conn.execute("SELECT source_id FROM image_sources WHERE isbn13=?", (B1,))]
    cid = cap.record_capture(conn, B1, "https://www.vlbtix.de/p", src, ["Bühne"], captured_at="2026-11-25T09:00:00+00:00")
    assert cid and conn.execute("SELECT capture_date FROM captures WHERE capture_id=?", (cid,)).fetchone()[0] == "2026-11-25"
    assert len(cap.latest_captures(conn)) == 4
    due = cap.upcoming_for_revisit(conn, min_days=6, today="2026-12-05")
    assert due == [B3, B1]                    # not released yet, last capture >= 6 days old; B2 already released
    assert cap.upcoming_for_revisit(conn, min_days=6, today="2026-11-27") == [B3]


# ------------------------------------------------------------------------------------------------- OCR
def test_ocr_cache_by_content_and_failures(ev):
    s, conn = ev
    r = run_ocr(conn, s, engine=FakeEngine())
    assert r["images_to_read"] == 4 and r["completed"] == 4           # 5 book images, 4 distinct contents
    assert run_ocr(conn, s, engine=FakeEngine())["images_to_read"] == 0
    row = conn.execute("SELECT * FROM ocr_results o JOIN images i ON i.sha256=o.sha256 WHERE i.isbn13=? AND "
                       "i.image_id='img_001'", (B1,)).fetchone()
    blocks = json.loads(row["blocks_json"])
    assert blocks[0]["text"] == "SPITZENTITEL" and blocks[0]["box"] == [5.0, 5.0, 150.0, 17.5]   # upscaled x2 -> back
    assert row["word_count"] > 5 and row["engine"] == "fake"
    conn.execute("UPDATE images SET local_path='missing/x.png' WHERE isbn13=? AND image_id='img_002'", (B1,))
    conn.execute("DELETE FROM ocr_results WHERE sha256=(SELECT sha256 FROM images WHERE isbn13=? AND image_id='img_002')",
                 (B1,))
    assert run_ocr(conn, s, engine=FakeEngine())["failed"] == 1


# ------------------------------------------------------------------------------------- similarity/filter
def test_similarity_candidates_need_same_text_to_reuse(ev, tmp_path):
    s, conn = ev
    p = s.path(s.images_dir) / B2 / "big.png"
    picture(p, (200, 30, 30), size=(1200, 800))                   # same look as B1 img_001, larger
    add_image(conn, s, B2, "img_002", "Bühne", None, ["ganz anderer Text hier"], copy_of=p)
    conn.commit()
    compute_hashes(conn, s)
    run_ocr(conn, s, engine=FakeEngine())
    r = find_similar(conn, s)
    assert r["similar_pairs"] >= 1 and r["keep_distinct"] >= 1      # looks alike, text differs -> keep both
    assert conn.execute("SELECT COUNT(*) FROM images").fetchone()[0] == 6   # nothing deleted


def test_relevance_policy_decisions_are_reversible(ev):
    s, conn = ev
    run_ocr(conn, s, engine=FakeEngine())
    r = decide_all(conn, s)
    dec = {(i, m): d for i, m, d in conn.execute("SELECT isbn13, image_id, decision FROM image_filter_decisions")}
    assert dec[(B1, "img_001")] == "process" and dec[(B1, "img_002")] == "archive"
    assert dec[(B1, "img_003")] == "process" and dec[(B2, "img_001")] == "ocr_only"
    assert dec[(B3, "img_001")] == "reuse"                         # same image, same author as B1
    assert r["policy_version"] == "policy-v2"
    pol = (s.root / "config/image_policy.yaml").read_text(encoding="utf-8").replace("policy-v2", "policy-v3")
    (s.root / "config/image_policy.yaml").write_text(pol.replace("    - Autor / Autorin\n", ""), encoding="utf-8")
    decide_all(conn, s)
    assert conn.execute("SELECT COUNT(DISTINCT policy_version) FROM image_filter_decisions").fetchone()[0] == 2
    reasons = json.loads(conn.execute("SELECT reasons_json FROM image_filter_decisions WHERE isbn13=? AND "
                                      "image_id='img_002' AND policy_version='policy-v2'", (B1,)).fetchone()[0])
    assert "Autor / Autorin" in reasons[0]


# ---------------------------------------------------------------------------------------- observations
def test_lexicon_matching_on_messy_ocr_text(ev):
    s, _ = ev
    lex = obs.load_lexicon(s)
    hits = {(a, v): (amb, ref) for a, v, amb, ref in lex.match("GroBeMarketingkampagne | Online-Werbung | NetGalley")}
    assert ("advertising_channel", "paid_social_online") in hits and ("advertising_channel", "reader_platform") in hits
    assert ("campaign_mention", "campaign") in hits
    h2 = {(a, v): (amb, ref) for a, v, amb, ref in lex.match("Die neue Bestsellerautorin")}
    assert h2[("bestseller_claim", "bestseller")] == ("reference_level", "author")
    assert not [h for h in lex.match("PODCASTWERBUNG") if h[0] == "media_tie_in_mention"]
    assert obs.parse_followers("234,3 Tsd. Follower")[0][0] == 234300
    assert obs.parse_followers("1,2 Mio. Abonnenten")[0][0] == 1200000
    assert obs.parse_followers("12.500 Follower")[0][0] == 12500


def test_observe_ocr_flags_ambiguity_and_is_idempotent(ev):
    s, conn = ev
    run_ocr(conn, s, engine=FakeEngine())
    r = obs.observe_ocr(conn, s)
    assert r["observations_new"] > 10 and obs.observe_ocr(conn, s)["observations_new"] == 0
    got = {(a, json.loads(v)): (amb, ref) for a, v, amb, ref in conn.execute(
        "SELECT attribute, value_json, ambiguity, reference_level FROM observations WHERE isbn13=?", (B1,))}
    assert got[("bestseller_claim", "spiegel")] == ("reference_level", "unknown")
    assert got[("social_platform_mention", "instagram")][0] == "paid_or_generic"   # no ad wording on img_003
    assert got[("social_media_follower_count", 234300)][0] == "reference_level"
    b2 = {(a, json.loads(v)): (amb, ref) for a, v, amb, ref in conn.execute(
        "SELECT attribute, value_json, ambiguity, reference_level FROM observations WHERE isbn13=?", (B2,))}
    assert b2[("bestseller_claim", "bestseller")] == (None, "author")             # hint resolved it


# --------------------------------------------------------------------------------------------- features
FEATURES = """
- name: has_label
  label: Priority label
  type: boolean
  version: "1"
  rule: {op: observation_exists, attribute: publisher_priority_label}
  negative_requires: {sections_read: [Bühne, Marketing]}
- name: channels
  label: Channel groups
  type: integer
  version: "1"
  rule: {op: count_distinct, attribute: advertising_channel,
         groups: {social: [paid_social_online], platforms: [reader_platform], news: [newsletter]}}
  negative_requires: {sections_read: [Bühne, Marketing]}
- name: level
  label: Level
  type: category
  version: "1"
  values: [spitzentitel, schwerpunkttitel, keine]
  rule: {op: first_value, attribute: publisher_priority_label, priority: [spitzentitel, schwerpunkttitel],
         default_if_none: keine}
  negative_requires: {sections_read: [Bühne, Marketing]}
- name: page_rating
  label: Rating from the page workflow
  type: text
  version: "1"
  order: 200
  rule: {op: structured_value, attribute: page_rating}
"""


def test_registry_validation_and_versioning(ev):
    s, conn = ev
    d = s.path(s.features_dir)
    d.mkdir()
    (d / "f.yaml").write_text("- name: xx\n  label: X\n  type: boolean\n  version: '1'\n  rule: {op: observation_exists}\n",
                              encoding="utf-8")
    with pytest.raises(ValueError, match="braucht 'attribute'"):
        feat.load_definitions(s)
    (d / "f.yaml").write_text(FEATURES, encoding="utf-8")
    assert [x.name for x in feat.load_definitions(s, conn)][:3] == ["channels", "has_label", "level"]
    (d / "f.yaml").write_text(FEATURES.replace("label: Level\n", "label: Level (new wording)\n"), encoding="utf-8")
    with pytest.raises(ValueError, match="Version erhöhen"):
        feat.load_definitions(s, conn)


def test_features_null_semantics_and_export(ev, tmp_path):
    s, conn = ev
    s.path(s.features_dir).mkdir()
    (s.path(s.features_dir) / "f.yaml").write_text(FEATURES, encoding="utf-8")
    run_all(s, conn, ["captures", "hashes", "filter", "observe"])          # no OCR yet
    r = run_all(s, conn, ["features", "export"])
    assert r["features"]["values_written"] == 12
    st = dict(conn.execute("SELECT isbn13, status FROM feature_values WHERE feature='has_label'").fetchall())
    assert st[B1] == "null_incomplete_source"                          # Bühne not read -> unknown, not false
    run_all(s, conn, ["ocr", "observe", "features", "export"])
    vals = {(i, f): json.loads(v) if v else None for i, f, v in conn.execute(
        "SELECT isbn13, feature, value_json FROM feature_values")}
    assert vals[(B1, "has_label")] is True and vals[(B1, "channels")] == 3 and vals[(B1, "level")] == "spitzentitel"
    assert vals[(B2, "has_label")] is False and vals[(B2, "channels")] == 0 and vals[(B2, "level")] == "keine"
    rep = r2 = export_novi(conn, s, "test01")
    rows = list(csv.reader(open(s.root / rep["file"], encoding="utf-8")))
    assert rows[0] == ["DATE", "ASIN", "channels", "has_label", "level", "page_rating"]
    by = {x[1]: x for x in rows[1:]}
    assert by["399991001X"][2:5] == ["0", "0", "keine"] and by["0999910026"][0] == "2026-11-18"   # ASIN as text
    assert by["3999910006"][2:6] == ["3", "1", "spitzentitel", ""]
    assert r2["duplicate_date_asin"] == 0 and (s.root / r2["evidence_file"]).exists()
    e = export_text_and_observations(conn, s)
    assert e["ocr_rows"] == 5 and e["observation_rows"] > 10


def test_point_in_time_page_data_and_colleague_import(ev, tmp_path):
    s, conn = ev
    s.path(s.features_dir).mkdir()
    (s.path(s.features_dir) / "f.yaml").write_text(FEATURES, encoding="utf-8")
    f = write(tmp_path / "page.csv",
              "asin;isbn;source_type;source_id;source_url;collected_at;source_available_at;attribute;value;evidence_text;"
              "reference_level;extraction_method;review_status;schema_version\n"
              f"3999910006;;vlbtix_page_text;snap1;https://www.vlbtix.de/p;2026-11-17T08:00:00Z;2026-11-17;page_rating;"
              f"gut;Rating gut;current_book;page_parser;candidate;obs-contract-v1\n"
              f";{B2};vlbtix_page_text;snap2;https://www.vlbtix.de/p;2026-12-01T08:00:00Z;2026-12-01;page_rating;spät;"
              f"x;current_book;page_parser;candidate;obs-contract-v1\n"
              f"0000000000;;vlbtix_page_text;snap3;;2026-11-17;;page_rating;x;x;;page_parser;candidate;v1\n"
              f";{B1};vlbtix_page_text;snap4;;2026-11-17;2026-11-17;publisher_priority_label;spitzentitel;Spitzentitel;"
              f"current_book;page_parser;candidate;obs-contract-v1\n")
    r = import_observations(conn, s, f)
    assert r["observations_new"] == 3 and r["unresolved_ids"] == 1
    assert import_observations(conn, s, f)["observations_new"] == 0
    run_all(s, conn)
    vals = {(i, f2): json.loads(v) if v else None for i, f2, v in conn.execute(
        "SELECT isbn13, feature, value_json FROM feature_values")}
    assert vals[(B1, "page_rating")] == "gut"
    assert vals[(B2, "page_rating")] is None                 # available only after the capture date -> not used
    same = conn.execute("SELECT COUNT(DISTINCT extraction_method) FROM observations WHERE isbn13=? AND "
                        "attribute='publisher_priority_label' GROUP BY logical_key", (B1,)).fetchone()[0]
    assert same == 2                                          # image + page: one logical fact, both sources kept
    assert conflicts(conn, ["page_rating"]) == []


# ----------------------------------------------------------------------------------------------- Gemini
class FakeGemini:
    def __init__(self):
        self.models = self
        self.calls = 0

    def generate_content(self, model, contents, config):
        self.calls += 1
        body = {"image_type": "marketing_banner", "unreadable": False, "observations": [
            {"attribute": "bestseller_claim", "value": "spiegel", "evidence_text": "Die SPIEGEL-Bestseller >Marschlande<",
             "reference_level": "earlier_book", "applies_to_current_book": False}]}
        return SimpleNamespace(text=json.dumps(body), candidates=[SimpleNamespace(finish_reason="STOP")],
                               usage_metadata=SimpleNamespace(prompt_token_count=2000, candidates_token_count=300))


def test_gemini_off_by_default_and_ambiguous_only(ev):
    pytest.importorskip("google.genai")
    from bild_service.evidence.gemini_observe import run_gemini, select_images
    from bild_service.gemini_extract import GeminiError
    s, conn = ev
    run_all(s, conn, ["captures", "hashes", "ocr", "similarity", "filter", "observe"])
    g = FakeGemini()
    assert run_gemini(conn, s, "r1", client=g)["mode"] == "off" and g.calls == 0
    s.gemini_mode = "ambiguous_only"
    with pytest.raises(GeminiError, match="ausgeschaltet"):
        run_gemini(conn, s, "r1", client=g)
    s.gemini_enabled, s.gemini_permission_reference, s.gemini_min_interval_s = True, "IT/legal test", 0
    sel = select_images(conn, s, "ambiguous_only")
    keys = {(x["isbn13"], x["image_id"]) for x in sel}
    assert (B1, "img_001") in keys and (B1, "img_002") not in keys and (B3, "img_001") not in keys   # archive/reuse
    assert run_gemini(conn, s, "r1", client=g, confirm=lambda q: False)["stopped"].startswith("nicht bestätigt")
    r = run_gemini(conn, s, "r1", client=g, gemini_confirmed=True, sleep=lambda x: None)
    assert r["sent"] == len(sel) == g.calls and r["cost_usd"] > 0
    o = conn.execute("SELECT reference_level, applies_to_current_book FROM observations WHERE extraction_method='gemini' "
                     "AND isbn13=?", (B1,)).fetchone()
    assert tuple(o) == ("earlier_book", 0)
    assert run_gemini(conn, s, "r2", client=g, gemini_confirmed=True)["selected"] == 0      # answered once per book
    assert conn.execute("SELECT COUNT(*) FROM api_usage").fetchone()[0] == g.calls


def test_gemini_budget_stops_sending(ev):
    pytest.importorskip("google.genai")
    from bild_service.evidence.gemini_observe import run_gemini
    s, conn = ev
    run_all(s, conn, ["captures", "hashes", "ocr", "similarity", "filter", "observe"])
    s.gemini_mode, s.gemini_enabled, s.gemini_permission_reference = "all_relevant", True, "IT/legal test"
    s.gemini_spending_limit_usd, s.gemini_min_interval_s = 0.0, 0
    g = FakeGemini()
    r = run_gemini(conn, s, "r1", client=g, gemini_confirmed=True, sleep=lambda x: None)
    assert g.calls == 0 and "spending limit" in r["stopped"]


# ----------------------------------------------------------------------------------------- runner + app
def test_runner_pause_and_resume(ev):
    s, conn = ev
    stop_file(s).parent.mkdir(parents=True, exist_ok=True)

    class StopAfterOne(FakeEngine):
        n = 0

        def read(self, img, path=None):
            StopAfterOne.n += 1
            if StopAfterOne.n == 1:
                stop_file(s).write_text("pause")
            return super().read(img, path)
    r = run_extraction(conn, s, None, ocr_engine=StopAfterOne())
    assert r["status"] == "paused" and r["ocr"]["main"]["completed"] == 1
    r2 = run_all(s, conn)
    assert r2["status"] == "completed" and r2["ocr"]["main"]["completed"] == 3
    st = extraction_status(conn, s)
    assert st["ocr_completed"] == 4 and st["captures"] == 3 and st["gemini_calls"] == 0


def test_cli_extract_all_with_fake_ocr(ev):
    from bild_service.cli import main
    s, conn = ev
    cfg = json.loads((s.root / "config.json").read_text())
    (s.root / "config.json").write_text(json.dumps(cfg | {"ocr_engine": "fake", "ocr_fallback": ""}))
    assert main(["--root", str(s.root), "extract-all", "--stages", "captures,hashes,ocr,filter,observe"]) == 0
    assert main(["--root", str(s.root), "extraction-status"]) == 0
    assert main(["--root", str(s.root), "extract-all", "--stages", "nonsense"]) == 1


def test_streamlit_app_smoke(ev, monkeypatch):
    pytest.importorskip("streamlit")
    from streamlit.testing.v1 import AppTest
    s, conn = ev
    monkeypatch.setenv("NOVI_ROOT", str(s.root))
    at = AppTest.from_file(str(ROOT / "app" / "streamlit_app.py"), default_timeout=60).run()
    assert not at.exception
    assert any(m.label == "Verschiedene Bilder" for m in at.metric)


def test_gemini_queue_lists_flagged_images_without_sending(ev):
    from bild_service.evidence.gemini_observe import export_queue
    s, conn = ev
    r = run_all(s, conn)                                   # Gemini off: nothing sent, queue written by export
    q = r["export"]["gemini_queue"]
    assert q["mode"] == "ambiguous_only" and q["images"] >= 1 and q["estimated_cost_usd"] > 0
    rows = list(csv.reader(open(s.root / q["file"], encoding="utf-8-sig"), delimiter=";"))
    keys = {(x[1], x[2]) for x in rows[1:]}
    assert (B1, "img_001") in keys and (B1, "img_002") not in keys and (B3, "img_001") not in keys
    assert any("who is meant" in x[5] for x in rows[1:])
    assert export_queue(conn, s, "all_relevant")["images"] >= q["images"]
    assert conn.execute("SELECT COUNT(*) FROM api_usage").fetchone()[0] == 0


def test_author_photo_with_only_name_and_credit_is_not_sent():
    from bild_service.evidence.relevance import content_words
    assert content_words("Romy Folck @ Kerstin Petermann", "Fölck, Romy") == 0
    assert content_words("Sarah Sprinz  Sarah Sprinz", "Sprinz, Sarah") == 0
    assert content_words("Asal Dardan Sarah Berger", "Someone, Else") == 0
    assert content_words("Antonia Baum UrbanZintel Photography", "Baum, Antonia") <= 1
    assert content_words("Katharina | Dauenhauer | AUTORIN DES BUCHES | JETZT ODER NIE - INVESTIEREN FUR FRAUEN",
                         "Dauenhauer, Katharina") >= 4
    assert content_words("Bestseller-Marketing | eLeseexemplar auf NetGalley | Empfehlungsmarketing auf Vorablesen",
                         "X, Y") >= 4

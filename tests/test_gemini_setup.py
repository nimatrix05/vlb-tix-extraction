"""Gemini setup check (one made-up image, key never printed), test-sample spreading, thinking tokens in the cost,
review export. Fake client only - no real API call."""
from __future__ import annotations

import json
from types import SimpleNamespace

import openpyxl
import pytest

from test_evidence import B1, FakeGemini, ev, run_all  # noqa: F401  (fixture)

pytest.importorskip("google.genai")
from bild_service.evidence import gemini_observe as go  # noqa: E402
from bild_service.gemini_extract import GeminiError  # noqa: E402

SECRET = "AIza-test-secret-value-1234567890"


class ThinkingGemini(FakeGemini):
    def generate_content(self, model, contents, config):
        r = super().generate_content(model, contents, config)
        r.usage_metadata = SimpleNamespace(prompt_token_count=1000, candidates_token_count=200, thoughts_token_count=300)
        self.last = contents
        return r


class Failing:
    def __init__(self, msg):
        self.models, self.msg = self, msg

    def generate_content(self, model, contents, config):
        raise GeminiError(self.msg)


def test_selftest_ok_without_printing_key(project, monkeypatch):
    s, _ = project
    monkeypatch.setenv("GEMINI_API_KEY", SECRET)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    g = ThinkingGemini()
    r = go.selftest(s, client=g, sleep=lambda x: None)
    assert r["ok"] and r["api_key"] == "found in GEMINI_API_KEY"
    assert r["output_tokens"] == 500                          # thinking tokens are billed as output
    assert r["cost_usd"] == pytest.approx((1000 * 0.10 + 500 * 0.40) / 1e6)
    assert "price_warning" not in r and r["answer"][0].startswith("bestseller_claim = spiegel [earlier_book]")
    assert SECRET not in json.dumps(r)
    prompt = g.last[0].parts[0].text
    assert "Testbuch" in prompt and "0000000000000" in prompt  # made-up book, no data from the database


def test_selftest_explains_errors_and_prices(project, monkeypatch):
    s, _ = project
    monkeypatch.setenv("GEMINI_API_KEY", SECRET)
    r = go.selftest(s, client=Failing("Gemini API error 404: models/gemini-2.5-flash-lite is not found"),
                    sleep=lambda x: None)
    assert not r["ok"] and "gemini-3.5-flash-lite" in r["hint"]
    s.gemini_model = "gemini-3.5-flash-lite"
    r = go.selftest(s, client=ThinkingGemini(), sleep=lambda x: None)
    assert "differ from the list price (0.3, 2.5)" in r["price_warning"]
    s.gemini_model = "gemini-9-unknown"
    assert "not in the list" in go.selftest(s, client=ThinkingGemini(), sleep=lambda x: None)["price_warning"]


def test_spread_covers_kinds():
    q = go.QUESTIONS
    items = ([{"questions": [q["reference_level"].format(value="bestseller", attribute="bestseller_claim")]}] * 5 +
             [{"questions": [q["paid_or_generic"].format(value="instagram")]}] * 5 + [{"questions": [q["low_ocr"]]}] * 5)
    kinds = [go._kind(x["questions"]) for x in go.spread(items, 3)]
    assert sorted(kinds) == ["bestseller", "paid_or_own", "unreliable_ocr"]
    assert go.spread(items, None) == items


def test_limited_run_and_review_file(ev):
    s, conn = ev
    run_all(s, conn, ["captures", "hashes", "ocr", "similarity", "filter", "observe"])
    s.gemini_mode, s.gemini_enabled, s.gemini_permission_reference, s.gemini_min_interval_s = \
        "ambiguous_only", True, "IT/legal test", 0
    g = ThinkingGemini()
    r = go.run_gemini(conn, s, "r1", client=g, gemini_confirmed=True, sleep=lambda x: None, limit=1)
    assert r["sent"] == 1 == g.calls and r["cost_usd"] == pytest.approx((1000 * 0.10 + 500 * 0.40) / 1e6)
    res = go.review_export(conn, s)
    ws = openpyxl.load_workbook(res["file"])["Gemini_answers"]
    hdr = [c.value for c in ws[1]]
    row = dict(zip(hdr, next(ws.iter_rows(min_row=2, values_only=True))))
    assert res["images"] == 1 and row["EAN"] == B1 and "earlier_book, not this book" in row["Gemini answer"]
    assert row["Output tokens"] == 500 and row["Your check"] is None
    assert row["Image file"].startswith("..\\..\\data\\images\\")


def test_thinking_level_optional(project):
    from google.genai import types
    s, _ = project
    assert go._gen_config(types, s).thinking_config is None          # model default unless set
    s.gemini_thinking_level = "low"
    assert go._gen_config(types, s).thinking_config.thinking_level == types.ThinkingLevel.LOW


class EmptyGemini(FakeGemini):
    def generate_content(self, model, contents, config):
        self.last_prompt = contents[0].parts[0].text
        r = super().generate_content(model, contents, config)
        r.text = json.dumps({"image_type": "photo", "unreadable": False, "observations": []})
        return r


def test_prompt_rules_and_no_findings_marker(ev):
    s, conn = ev
    from bild_service.evidence.observations import load_lexicon
    guide = go.attribute_guide(load_lexicon(s))
    assert "ONLY if the words Spitzentitel" in guide and "radio_podcast" in guide and "other_sales_hint" in guide
    run_all(s, conn, ["captures", "hashes", "ocr", "similarity", "filter", "observe"])
    s.gemini_mode, s.gemini_enabled, s.gemini_permission_reference, s.gemini_min_interval_s = \
        "ambiguous_only", True, "IT/legal test", 0
    before = len(go.select_images(conn, s, "ambiguous_only"))
    g = EmptyGemini()
    r = go.run_gemini(conn, s, "r1", client=g, gemini_confirmed=True, sleep=lambda x: None, limit=1)
    assert r["sent"] == 1 and r["observations_new"] == 1                       # 'gemini_no_findings' marker
    assert len(go.select_images(conn, s, "ambiguous_only")) == before - 1        # not selected again
    assert "ONLY if the words Spitzentitel" in g.last_prompt


def test_estimate_uses_measured_average(ev):
    s, conn = ev
    assert go.est_per_image(conn, s)[1] == "rough planning value"
    for i in range(5):
        conn.execute("INSERT INTO api_usage(run_id, provider, model, sha256, input_tokens, output_tokens, cost_usd, "
                     "status, created_at) VALUES ('r','google',?,?,1000,200,0,'ok','2026-12-01')", (s.gemini_model, str(i)))
    cost, basis = go.est_per_image(conn, s)
    assert basis == "measured average of 5 calls"
    assert cost == pytest.approx((1000 * s.gemini_price_in_per_mtok + 200 * s.gemini_price_out_per_mtok) / 1e6)


def test_empfehlungstitel_is_a_priority_label(project):
    import shutil
    from conftest import ROOT
    from bild_service.evidence.observations import load_lexicon
    s, _ = project
    shutil.copytree(ROOT / "config", s.root / "config", dirs_exist_ok=True)
    lex = load_lexicon(s)
    assert ("publisher_priority_label", "empfehlungstitel", None, None) in lex.match("HEYNE Empfehlungstitel")
    assert "Empfehlungstitel" in go.attribute_guide(lex) and "empfehlungstitel" in go.attribute_guide(lex)


def test_stop_file_pauses_gemini_and_rows_get_context(ev):
    from bild_service.evidence.observations import fill_image_context
    from bild_service.evidence.runner import run_extraction, stop_file
    s, conn = ev
    run_all(s, conn, ["captures", "hashes", "ocr", "similarity", "filter", "observe"])
    s.gemini_mode, s.gemini_enabled, s.gemini_permission_reference, s.gemini_min_interval_s = \
        "all_relevant", True, "IT/legal test", 0

    class StopAfterFirst(ThinkingGemini):
        def generate_content(self, model, contents, config):
            stop_file(s).touch()                     # someone creates the STOP file during the run
            return super().generate_content(model, contents, config)

    g = StopAfterFirst()
    r = run_extraction(conn, s, ["gemini", "features", "export"], gemini_confirmed=True, gemini_client=g)
    assert g.calls == 1 and r["status"] == "paused" and r["gemini"]["stopped"].startswith("paused")
    assert "export" not in r
    fill_image_context(conn)
    row = conn.execute("SELECT asin, source_url, collected_at FROM observations WHERE extraction_method='gemini'"
                       ).fetchone()
    assert row["asin"] and row["source_url"].startswith("https://") and row["collected_at"]

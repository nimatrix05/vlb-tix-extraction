"""Gemini extraction with a fake client: no network, no API key, no paid calls."""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

pytest.importorskip("google.genai")
from google.genai import errors  # noqa: E402

from conftest import ISBN_A, ISBN_B  # noqa: E402
from bild_service.batches import prepare_batch  # noqa: E402
from bild_service.gemini_extract import GeminiError, compare_extractions, make_client, run_extract  # noqa: E402
from bild_service.results import import_results  # noqa: E402
from test_batches_results_taxonomy import rec, results_file, with_images  # noqa: E402,F401


def enable(s, **kw):
    s.gemini_enabled = True
    s.gemini_permission_reference = "IT/legal, test approval"
    s.gemini_min_interval_s = 0
    for k, v in kw.items():
        setattr(s, k, v)


def image_ids(contents):
    """(isbn, image_id) pairs named in the 'File: ...' labels of one request."""
    out = []
    for p in contents[0].parts:
        t = getattr(p, "text", None)
        if t and t.startswith("File: "):
            stem = t[6:].rsplit(".", 1)[0]
            isbn, img = stem.split("_", 1)
            out.append((isbn, img))
    return out


class FakeModels:
    def __init__(self, drop_first=0, fail_first=0, finding="Spitzentitel Herbst"):
        self.calls, self.drop_first, self.fail_first, self.finding = [], drop_first, fail_first, finding

    def generate_content(self, model, contents, config):
        self.calls.append((model, contents, config))
        if self.fail_first:
            self.fail_first -= 1
            raise errors.APIError(429, {"error": {"message": "rate limit", "status": "RESOURCE_EXHAUSTED"}})
        ids = image_ids(contents)
        n_imgs = sum(1 for p in contents[0].parts if getattr(p, "inline_data", None))
        assert n_imgs == len(ids)          # every image has its label
        if self.drop_first and len(ids) > 1:
            ids = ids[:-self.drop_first]   # simulate an answer that forgot images
            self.drop_first = 0
        recs = [{"isbn": i, "image_id": m, "image_type": "marketing_banner", "visible_text": [self.finding],
                 "findings": [{"attribute": "priority_label", "value": "Spitzentitel", "evidence": self.finding,
                               "evidence_type": "visible_text"}], "needs_review": False, "review_reason": None}
                for i, m in ids]
        return SimpleNamespace(text=json.dumps({"batch_id": "x", "records": recs}),
                               candidates=[SimpleNamespace(finish_reason="STOP")],
                               usage_metadata=SimpleNamespace(prompt_token_count=1000, candidates_token_count=200))


def fake(**kw):
    return SimpleNamespace(models=FakeModels(**kw))


def test_disabled_by_default_and_needs_permission(with_images):
    s, conn = with_images
    prepare_batch(conn, s, books=2)
    with pytest.raises(GeminiError, match="ausgeschaltet"):
        run_extract(conn, s, batches=["batch_001"], client=fake())
    s.gemini_enabled = True
    with pytest.raises(GeminiError, match="permission"):
        run_extract(conn, s, batches=["batch_001"], client=fake())


def test_confirmation_required_and_cancel_sends_nothing(with_images):
    s, conn = with_images
    prepare_batch(conn, s, books=2)
    enable(s)
    c = fake()
    with pytest.raises(GeminiError, match="gemini_allow_unattended"):
        run_extract(conn, s, batches=["batch_001"], yes=True, client=c)
    rep = run_extract(conn, s, batches=["batch_001"], client=c, confirm=lambda q: False)
    assert rep["sent"] is False and c.models.calls == []
    dry = run_extract(conn, s, all_prepared=True, dry_run=True, client=c)
    assert dry["images"] == 3 and dry["sent"] is False and c.models.calls == []


def test_extract_imports_same_format_and_records_provenance(with_images):
    s, conn = with_images
    prepare_batch(conn, s, books=2)           # 3 images of 2 books
    enable(s)
    c = fake()
    rep = run_extract(conn, s, batches=["batch_001"], client=c, confirm=lambda q: True, sleep=lambda x: None)
    d = rep["done"][0]
    assert d["accepted"] == 3 and d["missing_after_import"] == [] and len(c.models.calls) == 1
    model, contents, config = c.models.calls[0]
    assert model == "gemini-2.5-flash-lite" and config.temperature == 0.0
    assert "Ranking" not in contents[0].parts[0].text and "band" not in contents[0].parts[0].text.lower()
    saved = json.loads((s.root / d["file"]).read_text(encoding="utf-8"))
    assert saved["extracted_by"]["model"] == "gemini-2.5-flash-lite"
    assert saved["extracted_by"]["permission_reference"].startswith("IT/legal")
    assert conn.execute("SELECT status FROM batches WHERE batch_id='batch_001'").fetchone()[0] == "imported"
    assert conn.execute("SELECT COUNT(*) FROM findings WHERE attribute='priority_label'").fetchone()[0] == 3


def test_missing_records_are_retried_one_by_one_and_429_backoff(with_images):
    s, conn = with_images
    prepare_batch(conn, s, books=2)
    enable(s, gemini_allow_unattended=True)
    c = fake(drop_first=1, fail_first=1)
    waits = []
    rep = run_extract(conn, s, batches=["batch_001"], yes=True, client=c, sleep=waits.append)
    d = rep["done"][0]
    assert d["accepted"] == 3 and d["calls"] == 2          # batch call + 1 single-image retry
    assert len(c.models.calls) == 3                        # incl. the 429 attempt
    assert any(w > 0 for w in waits)


def test_trial_does_not_import_and_compare(with_images, tmp_path):
    s, conn = with_images
    prepare_batch(conn, s, books=1)                        # 2 images of ISBN_A
    import_results(conn, s, results_file(tmp_path, "batch_001.json", [
        rec(ISBN_A, "img_001", visible_text=["Spitzentitel Herbst"]), rec(ISBN_A, "img_002")]))
    enable(s)
    with pytest.raises(GeminiError, match="imported"):
        run_extract(conn, s, batches=["batch_001"], client=fake(), confirm=lambda q: True)
    rep = run_extract(conn, s, batches=["batch_001"], trial=True, client=fake(), confirm=lambda q: True,
                      sleep=lambda x: None)
    d = rep["done"][0]
    assert d["imported"] is False and "_trial" in d["file"]
    assert conn.execute("SELECT COUNT(*) FROM extractions").fetchone()[0] == 2   # unchanged
    cmp_ = compare_extractions(conn, s, s.root / d["file"])
    assert cmp_["images_compared"] == 2
    assert cmp_["signal_agreement"]["priority_label"] == "1/2"   # img_002 reference had no Spitzentitel


def test_make_client_requires_env_key(project, monkeypatch):
    s, _ = project
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    with pytest.raises(GeminiError, match="GEMINI_API_KEY"):
        make_client(s)
    s.gemini_backend = "vertex"
    with pytest.raises(GeminiError, match="gemini_vertex_project"):
        make_client(s)


def test_config_json_accepts_gemini_keys(tmp_path):
    from bild_service.config import load_settings
    (tmp_path / "config.json").write_text('{"gemini_enabled": false, "gemini_model": "gemini-2.5-flash-lite"}',
                                          encoding="utf-8")
    assert load_settings(tmp_path).gemini_model == "gemini-2.5-flash-lite"
    assert ISBN_B  # fixture import used

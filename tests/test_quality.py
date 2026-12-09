"""quality-v2: preservation, states, channels, events, series, leakage export, reproducibility."""
import csv
import hashlib
import json

import pytest

from conftest import ISBN_A, ISBN_B, ISBN_C
from bild_service.batches import prepare_batch
from bild_service.dataset import export_dataset
from bild_service.features import build_features
from bild_service.quality import parse_event_date, quality_v2
from bild_service.results import import_results
from test_batches_results_taxonomy import rec, results_file, with_images  # noqa: F401  (fixture)


def _rows(path):
    return list(csv.DictReader(open(path, encoding="utf-8-sig"), delimiter=";"))


@pytest.fixture
def qrun(with_images, tmp_path):
    s, conn = with_images
    prepare_batch(conn, s, books=3)
    F = lambda a, v, e, t="visible_text": {"attribute": a, "value": v, "evidence": e, "evidence_type": t}
    import_results(conn, s, results_file(tmp_path, "b.json", [
        rec(ISBN_A, "img_001", image_type="marketing_banner", findings=[
            F("marketing_priority_signal", "Spitzentitel", "SPITZENTITEL"),
            F("marketing_activity", "Influencer-Kampagne", "Influencer-Kampagne"),
            F("marketing_activity", "Social-Media-Kampagne", "Social-Media-Kampagne"),
            F("marketing_activity", "Instagram Ads", "Instagram Ads"),
            F("author_event", "Lesung", "Autorenlesung am 21. November in Berlin"),
            F("event_date", "21. November", "21. November"), F("event_location", "Berlin", "in Berlin")]),
        rec(ISBN_A, "img_002", image_type="marketing_banner", findings=[
            F("author_event", "Lesung", "Autorenlesung am 21. November in Berlin"),
            F("event_date", "21. November", "21. November"), F("event_location", "Berlin", "in Berlin")]),
        rec(ISBN_B, "img_001", findings=[F("cover_dominant_colours", "black, gold", "dark cover", "visual_observation")]),
        rec(ISBN_C, "img_001", findings=[F("genre_label", "Roman", "Roman")]),
    ]))
    build_features(conn, s)
    ds = export_dataset(conn, s)
    src = s.path(s.outputs_dir) / "dataset_handover.xlsx"
    before = hashlib.sha256(src.read_bytes()).hexdigest()
    out = s.path(s.outputs_dir) / "q2"
    rep = quality_v2(src, out)
    return s, conn, src, before, out, rep, ds


def test_input_unchanged_and_everything_preserved(qrun):
    s, conn, src, before, out, rep, ds = qrun
    assert hashlib.sha256(src.read_bytes()).hexdigest() == before
    assert rep["books"] == ds["books"] and rep["observations"] == ds["findings"]
    states = _rows(out / "feature_states.csv")
    assert {r["EAN"] for r in states} == {ISBN_A, ISBN_B, ISBN_C}
    for r in states:                      # every changed value carries a reason / evidence
        assert r["State"] in ("true", "false", "null", "value")
        if r["State"] == "false":
            assert r["Reason"]


def test_missing_vs_negative_and_channels(qrun):
    s, conn, src, before, out, rep, ds = qrun
    st = {(r["EAN"], r["Feature"]): r for r in _rows(out / "feature_states.csv")}
    assert st[(ISBN_A, "priority_level")]["Value"] == "spitzentitel"
    assert st[(ISBN_B, "priority_level")]["State"] == "null"           # no marketing material -> unknown, not 'none'
    assert st[(ISBN_B, "ch_social_ads")]["State"] == "null"
    n = int(st[(ISBN_A, "n_distinct_marketing_channels")]["Value"])
    flags = sum(st[(ISBN_A, c)]["State"] == "true" for c in
                ("ch_social_ads", "ch_influencer", "ch_out_of_home", "ch_print_ads", "ch_radio_podcast",
                 "ch_reader_platforms", "ch_book_fair", "ch_newsletter"))
    assert n == flags <= 8


def test_events_deduplicated_and_year_not_invented(qrun):
    s, conn, src, before, out, rep, ds = qrun
    ev = _rows(out / "event_facts.csv")
    a = [e for e in ev if e["isbn"] == ISBN_A]
    assert len(a) == 1                                                  # two banners, one event
    assert a[0]["day"] == "21" and a[0]["month"] == "11" and a[0]["year"] == "" and a[0]["event_date"] == ""
    assert a[0]["date_precision"] == "day_month" and "img_001" in a[0]["source_image_ids"]
    assert parse_event_date("Lesung 12.03.2026")["iso"] == "2026-03-12"
    assert parse_event_date("im August")["precision"] == "month"


def test_leakage_safe_export_and_no_sampling_label(qrun):
    s, conn, src, before, out, rep, ds = qrun
    rows = _rows(out / "model_export_leakage_safe.csv")
    assert rows and not any(h.lower() in ("top", "good", "normal", "bad") or "band" in h.lower() for h in rows[0])
    for r in rows:                      # time-sensitive features are empty: images were captured after the cut-off
        assert r["priority_level"] == "" and r["ch_social_ads"] == ""
    st = _rows(out / "feature_states.csv")
    assert all(r["Historical availability 3m"] == "known_post_cutoff" for r in st if r["Feature"] == "bestseller_rank1")


def test_dictionary_complete_and_reproducible(qrun):
    s, conn, src, before, out, rep, ds = qrun
    d = _rows(out / "feature_dictionary_v2.csv")
    assert all(r["Business definition"] and r["Missing-value rule"] and r["Temporal relevance"] for r in d)
    assert "n_channels" not in {r["Feature"] for r in d} and "n_distinct_marketing_channels" in {r["Feature"] for r in d}
    first = (out / "feature_states.csv").read_bytes()
    quality_v2(src, out)
    assert (out / "feature_states.csv").read_bytes() == first
    facts = [json.loads(x) for x in (out / "canonical_facts.jsonl").read_text(encoding="utf-8").splitlines()]
    assert sum(len(f["observations"]) for f in facts) == rep["observations"]

"""selftest: acceptance test of an installation (container or PC). No website, no licensed image, no secret printed."""
from __future__ import annotations

import json
import shutil
import sqlite3
from pathlib import Path

import pytest

from bild_service import selftest as st
from bild_service.cli import main
from bild_service.evidence.observations import load_lexicon

ROOT = Path(__file__).resolve().parents[1]
TOKEN = "t" * 24


@pytest.fixture
def proj(project):
    s, conn = project
    shutil.copytree(ROOT / "config", s.root / "config")
    return s, conn


def collect():
    lines: list[str] = []
    return lines, st.Report(out=lines.append)


def fake_ocr(lines):
    blocks = [{"text": t, "score": 0.99, "box": [0, i * 50, 500, i * 50 + 40]} for i, t in enumerate(lines)]
    return {"blocks": blocks, "full_text": "\n".join(lines), "mean_score": 0.99, "word_count": 9, "duration_ms": 5}


def statuses(rep):
    return [s for s, _ in rep.lines]


def test_word_list_finds_every_expected_fact_on_the_test_page(proj):
    s, _ = proj
    want = st.expected_facts(load_lexicon(s))
    assert len(want) >= st.MIN_EXPECTED
    assert {("reading_copy", "leseexemplar"), ("bestseller_claim", "spiegel"), ("pos_material", "plakat"),
            ("advertising_channel", "newsletter"), ("giveaway", "gewinnspiel")} <= want
    _, rep = collect()
    st.check_rules(s, fake_ocr(st.TEST_LINES), rep)
    assert statuses(rep) == ["PASS"]
    _, rep = collect()                                             # OCR lost a line -> FAIL names what is missing
    st.check_rules(s, fake_ocr([t for t in st.TEST_LINES if "Wendeplakat" not in t]), rep)
    assert statuses(rep) == ["FAIL"] and "pos_material=plakat" in rep.lines[0][1]


def test_versions_are_checked_against_the_lock_file(proj, monkeypatch):
    s, _ = proj
    lock = s.root / "deploy" / "bild" / "constraints.txt"
    lock.parent.mkdir(parents=True)
    lock.write_text("# tested\nplaywright==1.65.3\nrapidocr_onnxruntime==1.4.4\n", encoding="utf-8")
    good = {"playwright": "1.65.3", "rapidocr-onnxruntime": "1.4.4"}
    _, rep = collect()
    st.check_versions(s, rep, installed=lambda n: good.get(st._norm(n)))
    assert statuses(rep) == ["INFO", "PASS"]
    bad = good | {"playwright": "1.66.0"}
    monkeypatch.delenv("BILD_CONTAINER", raising=False)
    _, rep = collect()
    st.check_versions(s, rep, installed=lambda n: bad.get(st._norm(n)))
    assert statuses(rep) == ["INFO", "WARN"]                       # outside Docker other versions are normal
    monkeypatch.setenv("BILD_CONTAINER", "1")
    _, rep = collect()
    st.check_versions(s, rep, installed=lambda n: bad.get(st._norm(n)))
    assert statuses(rep) == ["INFO", "FAIL"] and "playwright 1.66.0 (getestet 1.65.3)" in rep.lines[1][1]


def test_lasting_login_cookies_are_counted_without_reading_values(tmp_path):
    prof = tmp_path / "vlbtix_profile"
    assert st.lasting_vlbtix_cookies(prof) is None
    db = prof / "Default" / "Cookies"
    db.parent.mkdir(parents=True)
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE cookies (host_key TEXT, name TEXT, encrypted_value BLOB, is_persistent INTEGER)")
    con.executemany("INSERT INTO cookies VALUES (?, ?, ?, ?)", [
        (".vlbtix.de", "a", b"x", 1), ("www.vlbtix.de", "b", b"x", 1), ("www.vlbtix.de", "c", b"x", 0),
        (".example.com", "d", b"x", 1)])
    con.commit()
    con.close()
    assert st.lasting_vlbtix_cookies(prof) == 2


def test_api_checks_use_harmless_requests_only(proj, monkeypatch):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    from api_service.runs import Registry, create_app
    s, _ = proj
    rid = "rb-20261208-221323-5a9e00"
    run = s.path(s.outputs_dir) / "run_book" / rid / "run.json"
    run.parent.mkdir(parents=True)
    run.write_text(json.dumps({"run_id": rid, "status": "extracted"}), encoding="utf-8")
    reg = Registry(s)
    client = TestClient(create_app(s, registry=reg, token=TOKEN))
    monkeypatch.setenv("RUN_API_TOKEN", TOKEN)
    lines, rep = collect()
    st.check_api(s, rep, "http://testserver", require=True, client=client)
    assert statuses(rep) == ["PASS"] * 7, rep.lines
    assert rid in lines[-1] and "überstehen einen Neustart" in lines[-1]
    assert not reg.runs                                            # the 422 check did not start a book
    assert not any(TOKEN in line for line in lines)
    monkeypatch.setenv("RUN_API_TOKEN", "x" * 24)                  # .env token differs from the API's
    _, rep = collect()
    st.check_api(s, rep, "http://testserver", require=True, client=client)
    assert "FAIL" in statuses(rep) and "weicht" in [t for s_, t in rep.lines if s_ == "FAIL"][0]
    # the API on the port is another installation (e.g. the container with its own bild-home): a warning on a PC,
    # a failure inside the container
    monkeypatch.setenv("RUN_API_TOKEN", TOKEN)
    other = TestClient(create_app(s, registry=Registry(s), token=TOKEN))
    run.unlink()
    (run.parent.parent / "rb-20261209-085312-ee6bd2").mkdir()
    (run.parent.parent / "rb-20261209-085312-ee6bd2" / "run.json").write_text('{"status": "extracted"}', "utf-8")
    monkeypatch.setattr(st, "last_run", lambda settings: ("rb-20261208-083447-568435", "extracted"))
    monkeypatch.delenv("BILD_CONTAINER", raising=False)
    lines, rep = collect()
    st.check_api(s, rep, "http://testserver", require=True, client=other)
    assert statuses(rep)[-1] == "WARN" and "andere Installation" in lines[-1]
    monkeypatch.setenv("BILD_CONTAINER", "1")
    _, rep = collect()
    st.check_api(s, rep, "http://testserver", require=True, client=other)
    assert statuses(rep)[-1] == "FAIL"


def test_api_not_running_is_skipped_unless_required(proj):
    s, _ = proj
    _, rep = collect()
    st.check_api(s, rep, "http://127.0.0.1:9", require=False)
    assert statuses(rep) == ["SKIP"]
    _, rep = collect()
    st.check_api(s, rep, "http://127.0.0.1:9", require=True)
    assert statuses(rep) == ["FAIL"]


def _offline(monkeypatch):
    """No browser and the fake OCR engine: the drawn test image gets a sidecar with the test text."""
    monkeypatch.setattr(st, "render_test_page", lambda out, rep: False)
    real_draw = st.draw_test_image

    def draw(out):
        real_draw(out)
        Path(str(out) + ".ocr.json").write_text(json.dumps(fake_ocr(st.TEST_LINES)["blocks"]), encoding="utf-8")
    monkeypatch.setattr(st, "draw_test_image", draw)


def test_whole_selftest_never_prints_secrets_and_fails_loudly(proj, monkeypatch):
    s, conn = proj
    s.ocr_engine, s.ocr_fallback = "fake", ""
    _offline(monkeypatch)
    monkeypatch.setenv("GEMINI_API_KEY", "AIza-very-secret-key")
    monkeypatch.setenv("RUN_API_TOKEN", TOKEN)
    lines: list[str] = []
    st.run_selftest(conn, s, api="http://127.0.0.1:9", out=lines.append)
    text = "\n".join(lines)
    assert "very-secret" not in text and TOKEN not in text and "Schlüssel gesetzt" in text
    assert "Wortliste lex-v4: alle" in text and "ÜBERSPRUNGEN API unter" in text and "0 fehlgeschlagen" in lines[-1]
    (s.root / "config" / "ocr_lexicon.yaml").unlink()             # broken installation -> exception (exit code 1)
    with pytest.raises(st.SelftestFailed):
        st.run_selftest(conn, s, api="http://127.0.0.1:9", out=lambda _: None)


def test_cli_exit_codes(proj, monkeypatch, capsys):
    s, conn = proj
    conn.close()
    cfg = json.loads((s.root / "config.json").read_text(encoding="utf-8")) | {"ocr_engine": "fake", "ocr_fallback": ""}
    (s.root / "config.json").write_text(json.dumps(cfg), encoding="utf-8")
    _offline(monkeypatch)
    assert main(["--root", str(s.root), "selftest", "--api", "http://127.0.0.1:9"]) == 0
    assert "0 fehlgeschlagen" in capsys.readouterr().out
    assert main(["--root", str(s.root), "selftest", "--api", "http://127.0.0.1:9", "--require-api"]) == 1


def test_real_browser_and_ocr_if_installed(proj, tmp_path):
    """The real chain where Chromium and RapidOCR exist (the image, a dev PC); skipped otherwise."""
    pytest.importorskip("rapidocr_onnxruntime")
    pytest.importorskip("playwright")
    s, _ = proj
    lines, rep = collect()
    img = tmp_path / "page.png"
    if not st.render_test_page(img, rep):
        pytest.skip("no Chromium for Playwright here: " + rep.lines[-1][1])
    res = st.check_ocr(s, img, rep)
    st.check_rules(s, res, rep)
    assert statuses(rep) == ["PASS", "PASS", "PASS"], rep.lines


def test_db_service_check_reads_only_and_never_prints_the_key(proj, monkeypatch):
    import httpx
    from test_db_service import KEY, FakeService
    s, conn = proj
    for v in ("BAI_URL", "BAI_ALLOW_HTTP", "BILD_CONTAINER", "BAI_KEY_BILD_EXTRAKTION"):
        monkeypatch.delenv(v, raising=False)
    lines, rep = collect()
    st.check_db_service(s, rep)
    assert statuses(rep) == ["SKIP"] and "BAI_KEY_BILD_EXTRAKTION" in lines[0]
    monkeypatch.setenv("BAI_KEY_BILD_EXTRAKTION", KEY)
    svc = FakeService()
    lines, rep = collect()
    st.check_db_service(s, rep, transport=httpx.MockTransport(svc))
    assert statuses(rep) == ["PASS"] and svc.calls == [("GET", "/api/v1/ingestions")] and KEY not in lines[0]
    lines, rep = collect()
    st.check_db_service(s, rep, transport=httpx.MockTransport(FakeService(key="other")))
    assert statuses(rep) == ["FAIL"] and "401" in lines[0] and KEY not in lines[0]

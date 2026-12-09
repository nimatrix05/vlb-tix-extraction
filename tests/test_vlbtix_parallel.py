"""Parallel VLB-TIX coordinator: fake workers (no VLB-TIX), plus one real-browser test of the shared session
against a local test server (skipped if Playwright's Chromium is not installed)."""
from __future__ import annotations

import http.server
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path

import pytest

from conftest import ISBN_A, write
from bild_service.books import import_books
from bild_service.isbn import make_isbn13
from bild_service.sources import vlbtix_parallel as par

FAKE_WORKER = r'''
import json, os, sqlite3, sys, datetime
db, isbn_file = sys.argv[1], sys.argv[2]
assert os.environ["PIPELINE_CDP_ENDPOINT"] == "http://127.0.0.1:9", "workers get the shared browser"
assert os.environ.get("PYTHONIOENCODING") == "utf-8"
stop = os.environ["PIPELINE_STOP_FILE"]
c = sqlite3.connect(db, timeout=30)
rep = {"books": 0, "found": 0, "images_saved": 0, "not_found": [], "stopped_reason": None}
for isbn in open(isbn_file, encoding="utf-8").read().split():
    if os.path.exists(stop):
        rep["stopped_reason"] = "stopped by the coordinator"; break
    if isbn.endswith(os.environ.get("FAKE_EXPIRE_SUFFIX", "x")):
        rep["stopped_reason"] = "VLB-TIX session expired or not logged in - collection stopped."; break
    ts = datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")
    status = "not_found" if isbn.endswith(os.environ.get("FAKE_NOTFOUND_SUFFIX", "x")) else "found"
    c.execute("INSERT OR REPLACE INTO vlbtix_lookups(isbn13,status,product_page,images_saved,checked_at,note) "
              "VALUES (?,?,?,?,?,?)", (isbn, status, None, 2 if status == "found" else 0, ts,
                                       "w" + os.environ["PIPELINE_WORKER_ID"]))
    c.commit()
    rep["books"] += 1
    if status == "found":
        rep["found"] += 1; rep["images_saved"] += 2
    else:
        rep["not_found"].append(isbn)
rep["images"] = [{"section": "Bühne: Herbst-Highlights"}]
sys.stdout.buffer.write(json.dumps(rep, ensure_ascii=False).encode(os.environ.get("FAKE_STDOUT_ENC", "utf-8")))
'''


@contextmanager
def fake_browser(settings, prof):
    yield "http://127.0.0.1:9", time.sleep


@pytest.fixture
def setup(project, tmp_path):
    s, conn = project
    s.vlbtix_live_enabled = True
    s.vlbtix_permission_reference = "Legal approval 2026-11-20, ticket IT-123"
    s.vlbtix_search_url_template = "https://www.vlbtix.de/app/products?qp={qp}"
    s.vlbtix_allowed_page_domains = ["vlbtix.de"]
    isbns = [make_isbn13(f"97839999{n:04d}") for n in range(9)]
    import_books(conn, write(tmp_path / "b.csv", "isbn13,title\n" + "\n".join(f"{i},T{i}" for i in isbns) + "\n"))
    s.path(".auth/vlbtix_profile").mkdir(parents=True)
    script = tmp_path / "fake_worker.py"
    script.write_text(FAKE_WORKER, encoding="utf-8")

    def cmd(settings, k, isbn_file, debug):
        return [sys.executable, str(script), str(settings.db_path), str(isbn_file)]
    return s, conn, isbns, cmd


def run(s, conn, isbns, cmd, **kw):
    return par.discover_parallel(conn, s, isbns, poll_s=kw.pop("poll_s", 0.2), worker_cmd=cmd,
                                 browser=fake_browser, **kw)


def test_read_isbn_file_dedupes_and_skips_non_books(tmp_path):
    f = write(tmp_path / "e.txt", f"EAN\n{ISBN_A}\n# comment\n\n{ISBN_A}\n316148410X\n4019172907815\nabc\n")
    good, bad = par.read_isbn_file(f)
    assert good == [ISBN_A, "9783161484100"] and bad == ["4019172907815", "abc"]


def test_split_round_robin():
    assert par.split_round_robin(list("abcdefg"), 3) == [["a", "d", "g"], ["b", "e"], ["c", "f"]]


def test_parallel_needs_permission_and_login(project):
    s, conn = project
    with pytest.raises(RuntimeError, match="ausgeschaltet"):
        par.discover_parallel(conn, s, [ISBN_A], workers=2, browser=fake_browser)
    s.vlbtix_live_enabled = True
    s.vlbtix_permission_reference = "Legal approval 2026-11-20, ticket IT-123"
    with pytest.raises(RuntimeError, match="vlbtix-login"):
        par.discover_parallel(conn, s, [ISBN_A], workers=2, browser=fake_browser)
    s.vlbtix_permission_reference = "Testing only, 5 books - approval pending (A. Singh, 17.11.2026)"
    with pytest.raises(RuntimeError, match="bestätigte Freigabe"):
        par.discover_parallel(conn, s, [ISBN_A], workers=2, browser=fake_browser)


def test_parallel_run_visits_each_book_once(setup):
    s, conn, isbns, cmd = setup
    conn.execute("INSERT INTO vlbtix_lookups(isbn13,status,images_saved,checked_at) VALUES (?, 'found', 1, '2026-11-18')",
                 (isbns[0],))
    conn.commit()
    rep = run(s, conn, isbns + [make_isbn13("978399998888")], cmd, workers=3)
    assert rep["already_done"] == 1 and rep["not_in_book_list"] == 1 and rep["books_to_visit"] == 8
    assert rep["workers"] == 3 and rep["found"] == 8 and rep["images_saved"] == 16 and rep["books_left"] == 0
    notes = [r[0] for r in conn.execute("SELECT note FROM vlbtix_lookups WHERE checked_at > '2026-11-19'")]
    assert sorted(set(notes)) == ["w1", "w2", "w3"] and len(notes) == 8
    again = run(s, conn, isbns, cmd, workers=3)
    assert again["books_to_visit"] == 0 and "nichts zu tun" in again["message"]


def test_session_stop_stops_all_and_resets_recent_not_found(setup, monkeypatch):
    s, conn, isbns, cmd = setup
    monkeypatch.setenv("FAKE_EXPIRE_SUFFIX", isbns[1][-4:])      # worker 2 meets an expired session at once
    monkeypatch.setenv("FAKE_NOTFOUND_SUFFIX", isbns[0][-4:])    # worker 1 'does not find' a book meanwhile
    rep = run(s, conn, isbns, cmd, workers=2, poll_s=0.05)
    assert rep["stopped"] and "session expired" in rep["stopped"]
    assert rep["not_found_reset_for_retry"] == 1 and rep["not_found"] == 0
    assert conn.execute("SELECT COUNT(*) FROM vlbtix_lookups WHERE status='not_found'").fetchone()[0] == 0
    assert rep["books_left"] > 0 and "vlbtix-login" in rep["next_step"]


def test_report_in_cp1252_does_not_crash(setup, monkeypatch):
    s, conn, isbns, cmd = setup
    monkeypatch.setenv("FAKE_STDOUT_ENC", "cp1252")      # how Windows wrote it on 26.11. ('Bühne' -> 0xfc)
    rep = run(s, conn, isbns, cmd, workers=3)
    assert rep["found"] == 9 and rep["images_saved"] == 18 and rep["books_left"] == 0


def test_cli_rejects_dry_run_with_workers_and_sample_combo(setup):
    from bild_service.cli import main
    s, conn, isbns, _ = setup
    f = write(Path(s.root) / "e.txt", "\n".join(isbns))
    assert main(["--root", str(s.root), "discover-vlbtix", "--isbn-file", str(f), "--workers", "2", "--dry-run"]) == 1
    assert main(["--root", str(s.root), "discover-vlbtix", "--sample", "--workers", "2"]) == 1


# ------------------------------------------------------------------ real browser, local test server only
class _Site(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        ck = self.headers.get("Cookie", "")
        if self.path.startswith("/login-now"):
            self._send(200, b"<html>welcome</html>", "sid=s1; Path=/; Max-Age=86400")
        elif self.path.startswith("/login"):
            self._send(200, b'<html><form><input type="password" name="pw"></form></html>')
        elif self.path.startswith("/rotate"):
            self._send(200, b"<html>rotated</html>", "sid=s2; Path=/; Max-Age=86400")
        elif "sid=" not in ck:
            self.send_response(302); self.send_header("Location", "/login?next=/"); self.end_headers()
        else:
            self._send(200, f"<html>app {ck}</html>".encode())

    def _send(self, code, body, cookie=None):
        self.send_response(code)
        self.send_header("Content-Type", "text/html")
        if cookie:
            self.send_header("Set-Cookie", cookie)
        self.end_headers()
        self.wfile.write(body)


SHARED_WORKER = r'''
import sys
from playwright.sync_api import sync_playwright
ep, base, rotate = sys.argv[1], sys.argv[2], sys.argv[3] == "1"
with sync_playwright() as p:
    ctx = p.chromium.connect_over_cdp(ep).contexts[0]
    page = ctx.new_page()
    if rotate:
        page.goto(base + "/rotate")
    page.goto(base + "/app")
    print(page.inner_text("body"))
    page.close()
'''


def test_shared_browser_real_chromium_shares_and_keeps_session(project, tmp_path, monkeypatch):
    pytest.importorskip("playwright.sync_api")
    from playwright.sync_api import sync_playwright
    s, _ = project
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Site)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    prof = tmp_path / "prof"
    try:
        with sync_playwright() as p:
            ctx = p.chromium.launch_persistent_context(str(prof), headless=True)
            ctx.new_page().goto(base + "/login-now")
            ctx.close()
    except Exception as e:
        srv.shutdown()
        pytest.skip(f"Chromium for Playwright not available: {type(e).__name__}")
    monkeypatch.setattr(par, "check_url", lambda *a, **k: None)   # local test server instead of vlbtix.de
    s.vlbtix_login_url = base + "/app"
    script = tmp_path / "w.py"
    script.write_text(SHARED_WORKER, encoding="utf-8")
    try:
        with par.shared_browser(s, prof) as (endpoint, wait):
            assert endpoint.startswith("http://127.0.0.1:")
            first = subprocess.run([sys.executable, str(script), endpoint, base, "1"], capture_output=True,
                                   text=True, timeout=90)
            second = subprocess.run([sys.executable, str(script), endpoint, base, "0"], capture_output=True,
                                    text=True, timeout=90)
            wait(0.1)
        assert "sid=s2" in first.stdout and "sid=s2" in second.stdout   # refreshed session seen by both
        with sync_playwright() as p:                                   # ... and kept in the profile
            ctx = p.chromium.launch_persistent_context(str(prof), headless=True)
            assert ("sid", "s2") in [(c["name"], c["value"]) for c in ctx.cookies()]
            ctx.close()
        logged_out = tmp_path / "empty_prof"
        with pytest.raises(RuntimeError, match="vlbtix-login"):
            with par.shared_browser(s, logged_out):
                pass
    finally:
        srv.shutdown()

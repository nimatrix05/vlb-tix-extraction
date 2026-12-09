"""Parallel VLB-TIX collection: 2-4 workers that share ONE browser and therefore ONE login session.

* The coordinator opens your logged-in profile once (headless) and first checks that the session is
  still valid - if not, it stops before any book is touched ("run vlbtix-login").
* Each worker is a separate process running the normal `discover-vlbtix` for its share of the books,
  in its own tab of that browser (local DevTools port on 127.0.0.1 only, open only during the run).
  Pauses, login/CAPTCHA/403/429 stop rules and image checks are unchanged; nothing is bypassed.
* Because all tabs share one cookie jar, a session the website refreshes is seen by every worker and
  kept in your profile afterwards (no session copies on disk).
* If one worker stops (session expired, access restriction), all others stop after their current book;
  "not found" results from the minutes before such a stop are reset so they are checked again.
* Ctrl+C stops all workers cleanly. Re-running the same command continues with the books not done yet.
"""
from __future__ import annotations

import json
import os
import re
import socket
import sqlite3
import subprocess
import sys
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable

from ..config import Settings
from ..db import now
from ..isbn import to_isbn13
from ..security import check_url
from ..util import log
from .vlbtix_playwright import (CHALLENGE_MARKERS, _import_playwright, _protect, ensure_enabled,
                                looks_like_login_page, profile_dir, start_urls)

PENDING_WORDS = re.compile(r"pending|ausstehend|testing only|nur test|test only", re.I)
SESSION_WORDS = ("session expired", "not logged in", "access restriction", "refused")
SUSPECT_MINUTES = 10


def read_isbn_file(path: Path) -> tuple[list[str], list[str]]:
    """One EAN/ISBN per line (also the first column of a CSV). Blank lines and lines starting with #
    are ignored. Returns (valid ISBN-13 list without duplicates, invalid entries)."""
    good, bad = [], []
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        raw = line.split(";")[0].split(",")[0].strip().strip('"')
        if not raw or raw.startswith("#") or raw.lower() in ("ean", "isbn", "isbn13"):
            continue
        isbn = to_isbn13(raw)
        if isbn and isbn.startswith(("978", "979")):
            good.append(isbn)
        else:
            bad.append(raw)
    return list(dict.fromkeys(good)), bad


def pending_isbns(conn: sqlite3.Connection, settings: Settings, isbns: list[str],
                  retry_not_found: bool = False, refresh: bool = False) -> tuple[list[str], list[str], int]:
    """Books of the list that still need a visit. Returns (todo, not_in_book_list, already_done)."""
    books = {r[0]: r[1] for r in conn.execute("SELECT isbn13, source_ref FROM books")}
    missing = [i for i in isbns if i not in books]
    status = ("found", "no_images") + (() if retry_not_found else ("not_found",))
    done = set() if refresh else {r[0] for r in conn.execute(
        f"SELECT isbn13 FROM vlbtix_lookups WHERE status IN ({','.join('?' * len(status))})", status)}
    todo = [i for i in isbns if i in books and i not in done and start_urls(settings, i, books[i])]
    return todo, missing, sum(1 for i in isbns if i in books and i in done)


def split_round_robin(items: list[str], n: int) -> list[list[str]]:
    return [items[k::n] for k in range(n)]


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def check_session(settings: Settings, page) -> None:
    """Open the VLB-TIX start page in the shared browser; raise if it shows a login or block page."""
    url = settings.vlbtix_login_url
    if not url:
        return
    check_url(url, settings.vlbtix_allowed_page_domains, settings.allow_http)
    try:
        resp = page.goto(url, wait_until="networkidle", timeout=45000)
        page.wait_for_timeout(2500)              # the web app may switch to its login page after loading
    except Exception as e:
        raise RuntimeError(f"die VLB-TIX-Startseite ließ sich nicht öffnen ({type(e).__name__}) - Internet-/VPN-Verbindung "
                           "prüfen, dann erneut starten (es wurde nichts erfasst)") from None
    html = page.content() or ""
    status = resp.status if resp else 0
    if looks_like_login_page(page.url, html) or status == 401:
        raise RuntimeError("VLB-TIX-Sitzung abgelaufen - selbst neu anmelden: python -m bild_service vlbtix-login  - "
                           "dann denselben Befehl erneut starten (es wurde nichts erfasst)")
    if status in (403, 429) or any(m in html.lower()[:200000] for m in CHALLENGE_MARKERS):
        raise RuntimeError(f"VLB-TIX zeigt eine Zugriffsbeschränkung (HTTP {status}) - vor dem Start gestoppt, nicht "
                           "umgangen. Später erneut versuchen oder den VLB-TIX-Support fragen.")
    page.goto("about:blank")


@contextmanager
def shared_browser(settings: Settings, prof: Path):
    """Your profile in one headless browser with a local DevTools port for the workers.
    Yields (endpoint, wait) - `wait(seconds)` keeps the browser connection serviced while waiting."""
    sync_playwright = _import_playwright()
    pw = sync_playwright().start()
    ctx = None
    try:
        _protect(prof)
        port = _free_port()
        ctx = pw.chromium.launch_persistent_context(
            str(prof), headless=True, accept_downloads=False,
            args=[f"--remote-debugging-port={port}", "--remote-debugging-address=127.0.0.1"])
        home = ctx.pages[0] if ctx.pages else ctx.new_page()
        check_session(settings, home)
        yield f"http://127.0.0.1:{port}", (lambda seconds: home.wait_for_timeout(int(seconds * 1000)))
    finally:
        if ctx is not None:
            try:
                ctx.close()        # saves cookies the website refreshed during the run into your profile
            except Exception:
                pass
        pw.stop()


def default_worker_cmd(settings: Settings, worker: int, isbn_file: Path, debug: bool) -> list[str]:
    cmd = [sys.executable, "-m", "bild_service", "--root", str(settings.root), "discover-vlbtix",
           "--isbn-file", str(isbn_file)]
    return cmd + (["--debug"] if debug else [])


def _progress(db_path: Path, start_ts: str, total: int) -> dict:
    c = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=30)
    try:
        rows = c.execute("SELECT status, COUNT(*), COALESCE(SUM(images_saved),0) FROM vlbtix_lookups "
                         "WHERE checked_at >= ? GROUP BY status", (start_ts,)).fetchall()
    finally:
        c.close()
    by = {r[0]: r[1] for r in rows}
    return {"checked": sum(by.values()), "total": total, "found": by.get("found", 0) + by.get("no_images", 0),
            "not_found": by.get("not_found", 0), "download_failed": by.get("download_failed", 0),
            "images_saved": sum(r[2] for r in rows)}


def discover_parallel(conn: sqlite3.Connection, settings: Settings, isbns: list[str] | None, workers: int = 3,
                      limit: int | None = None, retry_not_found: bool = False, refresh: bool = False,
                      debug: bool = False, poll_s: float = 60.0,
                      worker_cmd: Callable[[Settings, int, Path, bool], list[str]] = default_worker_cmd,
                      browser=shared_browser) -> dict:
    ensure_enabled(settings)
    if PENDING_WORDS.search(settings.vlbtix_permission_reference):
        raise RuntimeError(
            "vlbtix_permission_reference beschreibt noch einen Test oder eine ausstehende Freigabe "
            f"({settings.vlbtix_permission_reference!r}). Die Massenerfassung braucht die bestätigte Freigabe für "
            "diese Bücher: in config.json aktualisieren (wer, Umfang, Datum, Ticket/E-Mail) und erneut starten.")
    prof = profile_dir(settings)
    if not prof.exists():
        raise RuntimeError("noch keine VLB-TIX-Anmeldung - einmal ausführen: python -m bild_service vlbtix-login  (selbst anmelden), "
                           "dann den parallelen Lauf starten")
    if not isbns:
        isbns = [r[0] for r in conn.execute("SELECT isbn13 FROM books ORDER BY isbn13")]
    todo, missing, already = pending_isbns(conn, settings, isbns, retry_not_found, refresh)
    if missing:
        log.warning("%d EAN(s) nicht in der Buchliste - zuerst import-books ausführen: %s", len(missing), missing[:10])
    todo = todo[: limit or None]
    n = max(1, min(int(workers), settings.vlbtix_max_workers, len(todo) or 1))
    base = {"books_requested": len(isbns), "already_done": already, "not_in_book_list": len(missing),
            "books_to_visit": len(todo), "workers": n,
            "permission_reference": settings.vlbtix_permission_reference}
    if not todo:
        return base | {"message": "nichts zu tun - alle gelisteten Bücher sind bereits geprüft"}

    start_ts = now()
    run_dir = settings.path(settings.log_dir) / f"vlbtix_parallel_{start_ts[:19].replace(':', '')}"
    run_dir.mkdir(parents=True, exist_ok=True)
    stop_file = run_dir / "STOP"
    from ..collector import _tmp_dir
    _tmp_dir(settings)                     # clean partial files of an earlier interrupted run
    pkg_src = str(Path(__file__).resolve().parents[2])
    procs, finished = [], set()
    t0, stopped_by, stop_at = time.monotonic(), None, None
    with browser(settings, prof) as (endpoint, wait):
        log.info("paralleler VLB-TIX-Lauf: %d Bücher, %d Worker teilen sich einen angemeldeten Browser (Pause %.1f s pro "
                 "Seite und Worker); Logs in %s", len(todo), n, settings.vlbtix_page_interval_s, run_dir)
        try:
            for k, chunk in enumerate(split_round_robin(todo, n), 1):
                f = run_dir / f"worker_{k}_isbns.txt"
                f.write_text("\n".join(chunk) + "\n", encoding="utf-8")
                env = os.environ | {"PIPELINE_CDP_ENDPOINT": endpoint, "PIPELINE_STOP_FILE": str(stop_file),
                                    "PIPELINE_WORKER_ID": str(k),
                                    "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1",   # Windows: reports in UTF-8
                                    "PYTHONPATH": pkg_src + os.pathsep + os.environ.get("PYTHONPATH", "")}
                out = open(run_dir / f"worker_{k}.json", "w", encoding="utf-8")
                err = open(run_dir / f"worker_{k}.log", "w", encoding="utf-8")
                extra = (["--retry-not-found"] if retry_not_found else []) + (["--refresh"] if refresh else [])
                procs.append((k, subprocess.Popen(worker_cmd(settings, k, f, debug) + extra, cwd=str(settings.root),
                                                  env=env, stdout=out, stderr=err), out, err))
            t0 = time.monotonic()
            while any(p.poll() is None for _, p, _, _ in procs):
                wait(poll_s)
                for k, p, _, _ in procs:
                    if p.poll() is None or k in finished:
                        continue
                    finished.add(k)
                    rep = _read_report(run_dir / f"worker_{k}.json")
                    if rep and rep.get("stopped_reason") and not stop_file.exists():
                        stopped_by, stop_at = f"worker {k}: {rep['stopped_reason']}", now()
                        stop_file.write_text(stopped_by, encoding="utf-8")
                        log.error("%s - die anderen Worker stoppen nach ihrem aktuellen Buch", stopped_by)
                    elif p.returncode != 0:
                        log.error("Worker %d endete mit einem Fehler (Exit-Code %s) - siehe %s; die anderen laufen weiter",
                                  k, p.returncode, run_dir / f"worker_{k}.log")
                pr = _progress(settings.db_path, start_ts, len(todo))
                el = time.monotonic() - t0
                eta = el / pr["checked"] * (pr["total"] - pr["checked"]) / 60 if pr["checked"] else None
                log.info("Fortschritt: %d/%d Bücher, %d gefunden, %d nicht gefunden, %d Bilder gespeichert%s", pr["checked"],
                         pr["total"], pr["found"], pr["not_found"], pr["images_saved"],
                         f", about {eta:.0f} min left" if eta is not None else "")
        except KeyboardInterrupt:
            stop_file.write_text("Ctrl+C", encoding="utf-8")
            log.warning("Strg+C - alle Worker werden gebeten, nach ihrem aktuellen Buch zu stoppen (max. 2 Minuten) ...")
            deadline = time.monotonic() + 120
            while time.monotonic() < deadline and any(p.poll() is None for _, p, _, _ in procs):
                time.sleep(2)
            stopped_by = "Ctrl+C"
        finally:
            for _, p, out, err in procs:
                if p.poll() is None:
                    p.terminate()
                    try:
                        p.wait(30)
                    except subprocess.TimeoutExpired:
                        p.kill()
                out.close(); err.close()

    reports = {k: _read_report(run_dir / f"worker_{k}.json") or {} for k, _, _, _ in procs}
    reset = 0
    if stopped_by and stop_at and any(w in stopped_by.lower() for w in SESSION_WORDS):
        # 'not found' just before a session stop is unreliable (search may have run logged out): retry next time
        cut = max(start_ts, (datetime.fromisoformat(stop_at) - timedelta(minutes=SUSPECT_MINUTES))
                  .astimezone(timezone.utc).isoformat(timespec="seconds"))
        cur = conn.execute("DELETE FROM vlbtix_lookups WHERE status='not_found' AND checked_at >= ?", (cut,))
        conn.commit()
        reset = cur.rowcount
    total = {key: sum(int(r.get(key, 0) or 0) for r in reports.values())
             for key in ("found", "images_saved", "images_duplicate", "images_rejected", "images_failed",
                         "related_saved", "previews_saved")}
    checked = {r[0] for r in conn.execute("SELECT isbn13 FROM vlbtix_lookups WHERE checked_at >= ?", (start_ts,))}
    left = [i for i in todo if i not in checked]
    res = base | total | {
        "not_found": sum(len(r.get("not_found") or []) for r in reports.values()) - reset,
        "not_found_reset_for_retry": reset, "books_left": len(left), "stopped": stopped_by,
        "worker_exit_codes": {k: p.returncode for k, p, _, _ in procs}, "logs": str(run_dir),
        "minutes": round((time.monotonic() - t0) / 60, 1)}
    if left:
        res["next_step"] = ("run the same command again to continue with the books left"
                            if not stopped_by or stopped_by == "Ctrl+C" else
                            "fix the reason above (e.g. python -m bild_service vlbtix-login), then run the same command again")
    return res


def _read_report(path: Path) -> dict | None:
    """Worker report = the JSON the worker printed. Never fails: a report that cannot be read counts as
    missing (older Windows setups write the console in cp1252, e.g. 'Bühne')."""
    try:
        raw = path.read_bytes()
    except OSError:
        return None
    for enc in ("utf-8-sig", "cp1252"):
        try:
            text = raw.decode(enc).strip()
            break
        except UnicodeDecodeError:
            continue
    else:
        text = raw.decode("utf-8", errors="replace").strip()
    try:
        return json.loads(text[text.find("{"):]) if "{" in text else None
    except ValueError:
        return None

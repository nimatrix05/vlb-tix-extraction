"""One command for the whole extraction ('Knopf drücken'): every stage only does what is still missing for the
current versions, so the run can be interrupted (STOP file, Ctrl+C) and simply started again.

Stages: captures -> hashes -> ocr -> similarity -> filter -> observe -> gemini -> features -> export -> push
(push = send new facts to the shared fact store; only with "feature_store_auto_push": true or --stages push)
(Scraping new pages stays `discover-vlbtix`, because it needs your VLB-TIX login; the app runs it first.)
"""
from __future__ import annotations

import json
import sqlite3
import time
import uuid

from ..config import Settings
from ..db import now
from ..util import log

STAGES = ("captures", "hashes", "ocr", "similarity", "filter", "observe", "gemini", "features", "export", "push")


def stop_file(settings: Settings):
    return settings.path("data/STOP_EXTRACTION")


def run_extraction(conn: sqlite3.Connection, settings: Settings, stages: list[str] | None = None,
                   limit: int | None = None, ocr_workers: int | None = None, gemini_confirmed: bool = False,
                   ocr_engine=None, gemini_client=None, store_client=None, isbns: list[str] | None = None) -> dict:
    """`isbns` limits the slow/paid stages (OCR, Gemini) to these books; the other stages are quick and only
    process what is still missing anyway."""
    push_asked = bool(stages) and "push" in stages
    stages = list(stages or STAGES)
    bad = [s for s in stages if s not in STAGES]
    if bad:
        raise ValueError(f"unbekannte Stufe(n) {bad}; möglich sind {', '.join(STAGES)}")
    run_id = now().replace(":", "").replace("-", "")[:15] + "_" + uuid.uuid4().hex[:6]
    sf = stop_file(settings)
    sf.unlink(missing_ok=True)
    conn.execute("INSERT INTO extraction_runs(run_id, started_at, status, stages_json) VALUES (?,?,?,?)",
                 (run_id, now(), "running", json.dumps(stages)))
    conn.commit()
    report: dict = {"run_id": run_id}
    status = "completed"
    stop = sf.exists
    try:
        for st in [s for s in STAGES if s in stages]:
            if stop():
                status = "paused"
                log.warning("Pause angefordert - Stopp vor Stufe %s", st)
                break
            t0 = time.monotonic()
            log.info("Stufe %s ...", st)
            if st == "captures":
                from .captures import backfill_captures
                r = backfill_captures(conn)
            elif st == "hashes":
                from .similarity import compute_hashes
                r = compute_hashes(conn, settings)
            elif st == "ocr":
                from .ocr import run_ocr
                r = {"main": run_ocr(conn, settings, limit, ocr_workers, ocr_engine, should_stop=stop, isbns=isbns)}
                for extra in settings.ocr_extra_engines if ocr_engine is None else []:
                    from .ocr import make_engine
                    r[extra] = run_ocr(conn, settings, limit, ocr_workers, make_engine(extra), should_stop=stop,
                                       isbns=isbns)
            elif st == "similarity":
                from .similarity import find_similar
                r = find_similar(conn, settings)
            elif st == "filter":
                from .relevance import decide_all
                r = decide_all(conn, settings)
            elif st == "observe":
                from .observations import import_llm_findings, observe_ocr, observe_pages
                r = observe_ocr(conn, settings) | observe_pages(conn) | import_llm_findings(conn)
            elif st == "gemini":
                from .gemini_observe import run_gemini
                r = run_gemini(conn, settings, run_id, client=gemini_client, gemini_confirmed=gemini_confirmed,
                               limit=limit, should_stop=stop, isbns=isbns)
            elif st == "features":
                from .features import compute_features
                r = compute_features(conn, settings, run_id)
            elif st == "push":
                r = push_stage(conn, settings, store_client, asked=push_asked)
            else:
                from .export import export_novi, export_text_and_observations
                from .gemini_observe import export_queue
                from .observations import fill_image_context
                fill_image_context(conn)
                r = {"novi": export_novi(conn, settings, run_id), "evidence": export_text_and_observations(conn, settings),
                     "gemini_queue": export_queue(conn, settings,
                                                  "all_relevant" if settings.gemini_mode == "all_relevant"
                                                  else "ambiguous_only")}
            r["seconds"] = round(time.monotonic() - t0, 1)
            report[st] = r
            log.info("Stufe %s fertig: %s", st, json.dumps(r, default=str)[:300])
            if (isinstance(r.get("main"), dict) and r["main"].get("stopped")) or \
                    str(r.get("stopped") or "").startswith("paused"):
                status = "paused"
                break
    except KeyboardInterrupt:
        status = "paused"
        log.warning("Strg+C - Lauf pausiert; zum Fortsetzen erneut starten")
    except Exception as e:
        status = "failed"
        report["error"] = f"{type(e).__name__}: {e}"
        raise
    finally:
        conn.execute("UPDATE extraction_runs SET finished_at=?, status=?, report_json=? WHERE run_id=?",
                     (now(), status, json.dumps(report, default=str)[:200000], run_id))
        conn.commit()
        sf.unlink(missing_ok=True)
    report["status"] = status
    return report


def push_stage(conn: sqlite3.Connection, settings: Settings, client=None, asked: bool = False) -> dict:
    """Send new facts to the shared fact store. A failure never fails the extraction: the facts stay queued
    locally (nothing is marked as sent) and go out with the next run."""
    if not (settings.feature_store_auto_push or asked):
        return {"skipped": "feature_store_auto_push ist in config.json aus"}
    import httpx

    from .push_store import StoreError, push
    try:
        r = push(conn, settings, client=client)
    except (StoreError, httpx.HTTPError, OSError) as e:
        log.warning("Senden an den gemeinsamen Faktenspeicher fehlgeschlagen: %s - die Fakten bleiben in der Warteschlange und gehen beim nächsten Lauf raus", e)
        return {"pushed": False, "error": str(e)[:300], "message": "die Fakten bleiben in der Warteschlange; sie gehen beim nächsten Lauf raus"}
    return {"pushed": True, **{k: v for k, v in r.items() if k != "sample"}}


def extraction_status(conn: sqlite3.Connection, settings: Settings) -> dict:
    q = lambda sql, *a: conn.execute(sql, a).fetchone()[0]   # noqa: E731
    from .relevance import load_policy
    pol = load_policy(settings)["version"]
    decisions = dict(conn.execute("SELECT decision, COUNT(*) FROM image_filter_decisions WHERE policy_version=? "
                                  "GROUP BY decision", (pol,)).fetchall())
    last = conn.execute("SELECT run_id, started_at, finished_at, status FROM extraction_runs ORDER BY started_at DESC "
                        "LIMIT 1").fetchone()
    return {
        "books": q("SELECT COUNT(*) FROM books"),
        "books_with_capture": q("SELECT COUNT(DISTINCT isbn13) FROM captures"),
        "captures": q("SELECT COUNT(*) FROM captures"),
        "images": q("SELECT COUNT(*) FROM images"),
        "distinct_images": q("SELECT COUNT(DISTINCT sha256) FROM images"),
        "ocr_completed": q("SELECT COUNT(DISTINCT sha256) FROM ocr_results WHERE status='completed' AND params_version=?",
                           settings.ocr_params_version),
        "ocr_failed": q("SELECT COUNT(DISTINCT sha256) FROM ocr_results WHERE status='failed' AND params_version=?",
                        settings.ocr_params_version),
        "near_duplicate_pairs": q("SELECT COUNT(*) FROM image_similarity"),
        "filter_decisions": decisions,
        "observations": q("SELECT COUNT(*) FROM observations"),
        "ambiguous_observations": q("SELECT COUNT(*) FROM observations WHERE ambiguity IS NOT NULL"),
        "gemini_calls": q("SELECT COUNT(*) FROM api_usage WHERE provider='google'"),
        "gemini_tokens": q("SELECT COALESCE(SUM(input_tokens + output_tokens),0) FROM api_usage WHERE provider='google'"),
        "gemini_cost_usd": round(q("SELECT COALESCE(SUM(cost_usd),0) FROM api_usage WHERE provider='google'"), 4),
        "gemini_mode": settings.gemini_mode,
        "feature_values": q("SELECT COUNT(*) FROM feature_values"),
        "last_run": dict(last) if last else None,
    }


def review_queue(conn: sqlite3.Connection, settings: Settings, limit: int = 500) -> list[dict]:
    """Cases for a person: unreadable images, OCR failures, unresolved ambiguous observations."""
    items = [{"type": "ocr_failed", "isbn13": i, "image_id": m, "detail": e} for i, m, e in conn.execute(
        "SELECT i.isbn13, i.image_id, o.error FROM ocr_results o JOIN images i ON i.sha256=o.sha256 "
        "WHERE o.status='failed' AND o.params_version=? LIMIT ?", (settings.ocr_params_version, limit))]
    items += [{"type": "image_unreadable", "isbn13": i, "image_id": m, "detail": "Gemini: unreadable"}
              for i, m in conn.execute("SELECT isbn13, image_id FROM observations WHERE attribute='image_unreadable' "
                                       "LIMIT ?", (limit,))]
    items += [{"type": f"ambiguous:{a}", "isbn13": i, "image_id": m, "detail": f"{attr} = {v} | {(t or '')[:120]}"}
              for i, m, attr, v, a, t in conn.execute(
                  "SELECT o.isbn13, o.image_id, o.attribute, o.value_json, o.ambiguity, o.raw_text FROM observations o "
                  "WHERE o.ambiguity IS NOT NULL AND NOT EXISTS (SELECT 1 FROM observations g WHERE g.isbn13=o.isbn13 "
                  "AND g.sha256=o.sha256 AND g.extraction_method='gemini') LIMIT ?", (limit,))]
    return items[:limit]

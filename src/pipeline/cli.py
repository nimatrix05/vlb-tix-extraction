"""Command-line interface: python -m pipeline <command> [options]  (run from the project folder)."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from . import db as dbm
from .config import load_settings
from .util import log, setup_logging


def _print(obj) -> None:
    print(json.dumps(obj, ensure_ascii=False, indent=2, default=str))


def _file(p: str) -> Path:
    path = Path(p)
    if not path.is_file():
        raise FileNotFoundError(f"File not found: {p}")
    return path


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="python -m pipeline", description="VLB-TIX image collection & ChatGPT discovery pipeline")
    ap.add_argument("-v", "--verbose", action="store_true")
    ap.add_argument("--root", default=".", help="project folder (default: current folder)")
    sp = ap.add_subparsers(dest="cmd", required=True)

    sp.add_parser("init", help="create folders and the SQLite database")
    p = sp.add_parser("import-books", help="import/merge books from CSV or Excel (.xlsx)")
    p.add_argument("csv", metavar="file"); p.add_argument("--sheet", help="Excel sheet name (default: first sheet)")
    p.add_argument("--dry-run", action="store_true")
    p = sp.add_parser("import-image-urls", help="register approved image URLs (CSV)"); p.add_argument("csv"); p.add_argument("--dry-run", action="store_true")
    p = sp.add_parser("import-local-images", help="ingest image files delivered by an authorized party"); p.add_argument("csv"); p.add_argument("--dry-run", action="store_true")
    p = sp.add_parser("collect", help="download pending image URLs")
    p.add_argument("--limit", type=int, help="max number of books"); p.add_argument("--concurrency", type=int)
    p.add_argument("--dry-run", action="store_true")
    p = sp.add_parser("retry-failed", help="set failed sources back to pending"); p.add_argument("--include-rejected", action="store_true")
    p = sp.add_parser("vlbtix-login", help="[optional, disabled by default] manual login in a visible browser"); p.add_argument("--url")
    sp.add_parser("vlbtix-logout", help="delete the saved VLB-TIX browser profile")
    p = sp.add_parser("discover-vlbtix", help="[optional, disabled by default] find image URLs on authorized VLB-TIX pages")
    p.add_argument("--limit", type=int); p.add_argument("--dry-run", action="store_true")
    p.add_argument("--isbn", action="append", help="only this EAN/ISBN (repeatable)")
    p.add_argument("--isbn-file", metavar="FILE", help="only the EANs in this text file (one per line); "
                   "books already checked are skipped, so re-running continues where it stopped")
    p.add_argument("--revisit-upcoming", action="store_true",
                   help="visit not-yet-released books again (last capture 6+ days old) for the dated history")
    p.add_argument("--workers", type=int, default=1, metavar="N",
                   help="parallel workers (2-4) sharing one logged-in browser (one tab each)")
    p.add_argument("--debug", action="store_true", help="save screenshots + page text to logs\\vlbtix_debug")
    p.add_argument("--retry-not-found", action="store_true", help="check books again that were not found before")
    p.add_argument("--refresh", action="store_true",
                   help="visit already-finished books again (e.g. to read related products); images are not re-saved")
    p.add_argument("--sample", nargs="?", const="discovery", metavar="NAME",
                   help="only the chosen books of the discovery sample; failed books are replaced by reserves")
    sp.add_parser("relations-report", help="links between books, series, previews and bundle candidates (Excel)")
    sp.add_parser("collection-report", help="per-book overview: found on VLB-TIX? how many images saved?")
    p = sp.add_parser("prepare-batch", help="copy images into a batch folder for manual ChatGPT upload")
    p.add_argument("--books", type=int, default=10); p.add_argument("--max-images", type=int); p.add_argument("--dry-run", action="store_true")
    p.add_argument("--sample", nargs="?", const="discovery", metavar="NAME",
                   help="only books of the discovery sample (default name: discovery)")
    p.add_argument("--per-book", type=int, metavar="N", help="at most N images per book in total (cover first)")
    p.add_argument("--count", type=int, default=1, metavar="N", help="create up to N batches in one go")
    p = sp.add_parser("sample-books", help="draw a stratified sample of books for feature discovery (from the weekly Excel)")
    p.add_argument("file", help="the weekly book list (.xlsx) with the column 'Type of Release (Sales Rank)'")
    p.add_argument("--sheet", help="Excel sheet name (default: first sheet)")
    p.add_argument("--size", type=int, help="total sample size (default 150; default quotas are scaled)")
    p.add_argument("--quota", help="explicit quotas, e.g. Top=35,Good=40,Normal=40,Bad=35")
    p.add_argument("--seed", type=int, default=42, help="random seed - same seed, same sample")
    p.add_argument("--max-per-publisher", type=int, default=3)
    p.add_argument("--reserve-share", type=float, default=0.25, help="reserve books per stratum (share of chosen)")
    p.add_argument("--name", default="discovery"); p.add_argument("--replace", action="store_true",
                                                                  help="draw an existing sample again")
    p.add_argument("--dry-run", action="store_true")
    p = sp.add_parser("sample-report", help="progress of the discovery sample (Excel) - also swaps in reserves")
    p.add_argument("--name", default="discovery")
    p = sp.add_parser("release-batch", help="return un-analyzed images of a batch to the pool"); p.add_argument("batch_id")
    p = sp.add_parser("rebuild-batch", help="recreate a batch folder deleted by mistake (same images, same ID)")
    p.add_argument("batch_id")
    sp.add_parser("refresh-prompts", help="update prompts of batches not sent yet with the latest attribute names")
    p = sp.add_parser("reopen-batch", help="undo release-batch so a batch's ChatGPT answer can be imported")
    p.add_argument("batch_id")
    p = sp.add_parser("import-results", help="import ChatGPT JSON results for a batch")
    p.add_argument("json_file"); p.add_argument("--batch"); p.add_argument("--correction", action="store_true",
                                                                           help="supersede earlier results (old ones are kept)")
    p = sp.add_parser("extract-all", help="extract everything from all saved images: captures, OCR, duplicates, "
                      "relevance filter, observations, optional Gemini, features, exports (resumable)")
    p.add_argument("--stages", help="comma-separated subset: captures,hashes,ocr,similarity,filter,observe,gemini,"
                   "features,export,push (default: all; push only runs with feature_store_auto_push or when listed)")
    p.add_argument("--limit", type=int, metavar="N", help="at most N images for OCR / Gemini (testing)")
    p.add_argument("--ocr-workers", type=int, metavar="N", help="parallel OCR processes (default: ocr_workers)")
    p.add_argument("--gemini-confirmed", action="store_true",
                   help="you confirm sending the selected images to Gemini in this run (only if gemini_mode is not off)")
    sp.add_parser("extraction-status", help="counts of the evidence pipeline (images, OCR, observations, Gemini)")
    p = sp.add_parser("gemini-queue", help="list the images a later Gemini run would get (open questions + OCR "
                      "text); sends nothing")
    p.add_argument("--mode", choices=["ambiguous_only", "all_relevant"], default="ambiguous_only")
    sp.add_parser("gemini-selftest", help="check key + model with ONE made-up test image (no book data is sent)")
    sp.add_parser("gemini-review", help="Excel of Gemini's answers with OCR text, open questions and image links, "
                  "for checking by hand (outputs/evidence/gemini_review_<date>.xlsx)")
    p = sp.add_parser("review-queue", help="cases for a person: OCR failures, unreadable images, open ambiguities")
    p.add_argument("--limit", type=int, default=50)
    p = sp.add_parser("author-report", help="Excel: books with authors, authors' social platforms/usernames/"
                      "followers from the images, and ambiguous OCR lines (outputs/authors_social_<date>.xlsx)")
    p.add_argument("--list", action="append", default=[], metavar="FILE",
                   help="book list (weekly report, NOVI list ...) for titles and authors missing in the database; "
                        "can be given several times")
    p.add_argument("--all-tabs", action="store_true", help="also the older tabs Books, Web_Check, Ambiguous_Lines")
    p = sp.add_parser("gemini-usernames", help="Gemini follow-up for open username cases of the author report: "
                      "sends only those images, asks which accounts/platform/whose (refresh author-report after)")
    p.add_argument("--limit", type=int)
    p.add_argument("--dry-run", action="store_true", help="only count images and estimate the cost; sends nothing")
    p.add_argument("--gemini-confirmed", action="store_true", help="do not ask before sending")
    p.add_argument("--list", action="append", default=[], metavar="FILE", help="book list for titles (optional)")
    p = sp.add_parser("push-observations", help="send facts + coverage to the shared fact store (only what is new); "
                      "token from env FEATURE_STORE_TOKEN")
    p.add_argument("--dry-run", action="store_true", help="count what would be sent; sends nothing")
    p.add_argument("--to-file", action="store_true", help="write the rows as JSONL to outputs\\store_push instead")
    p.add_argument("--limit", type=int, metavar="N", help="at most N facts (test)")
    p.add_argument("--retry-rejected", action="store_true", help="send rows the store rejected before again")
    p.add_argument("--url", help="send to this store instead of feature_store_url, e.g. http://127.0.0.1:8000 for "
                   "the local test store (serve-local); each store keeps its own record of what was sent")
    p.add_argument("--resend-all", action="store_true", help="send everything again, e.g. after serve-local --reset "
                   "emptied the local store (the store keeps each fact once, so nothing is doubled)")
    p = sp.add_parser("test-book", help="test the whole workflow for ONE book: VLB-TIX title search -> images -> OCR "
                      "-> Gemini for open questions -> features -> step report (separate test folder; main data "
                      "untouched)")
    p.add_argument("title", nargs="?", help='book title, optionally with the author, e.g. "Mitternachtsbibliothek Haig"')
    p.add_argument("--author", help="author name (added to the search text)")
    p.add_argument("--isbn", help="skip the title search and use this EAN/ISBN")
    p.add_argument("--pick", type=int, metavar="N", help="take hit number N without asking")
    p.add_argument("--gemini-mode", choices=["off", "ambiguous_only", "all_relevant"],
                   help="default: gemini_mode from config.json (ambiguous_only = only images with open OCR questions)")
    p.add_argument("--gemini-confirmed", action="store_true", help="do not ask before sending images to Gemini")
    p.add_argument("--debug", action="store_true", help="save screenshots + page text to logs\\vlbtix_debug")
    p = sp.add_parser("import-observations", help="import the colleague's page data (CSV/JSON, common contract)")
    p.add_argument("file")
    p = sp.add_parser("extract-gemini", help="[optional, disabled by default] send prepared batches to Google "
                      "Gemini and import the JSON automatically (needs IT/legal approval, see README)")
    p.add_argument("--batch", action="append", metavar="batch_XXX", help="this batch (repeatable)")
    p.add_argument("--all-prepared", action="store_true", help="every batch that is prepared or partially imported")
    p.add_argument("--limit", type=int, metavar="N", help="at most N batches")
    p.add_argument("--dry-run", action="store_true", help="show what would be sent and the cost estimate; send nothing")
    p.add_argument("--yes", action="store_true", help="no confirmation question (only if gemini_allow_unattended)")
    p.add_argument("--trial", action="store_true", help="test on already imported batches: results go to "
                   "chatgpt_results\\_trial and are NOT imported (compare with compare-extractions)")
    p = sp.add_parser("compare-extractions", help="compare a Gemini trial file with the current extractions")
    p.add_argument("json_file")
    p = sp.add_parser("export-findings", help="export findings + category-discovery prompt")
    p.add_argument("--attributes-per-part", type=int, default=150); p.add_argument("--examples-per-attribute", type=int, default=8)
    p.add_argument("--fresh", action="store_true", help="derive categories from scratch instead of updating the current ones")
    p = sp.add_parser("import-taxonomy", help="import ChatGPT taxonomy proposal, create review CSV"); p.add_argument("json_file")
    p = sp.add_parser("apply-review", help="apply the edited review CSV -> new taxonomy version")
    p.add_argument("csv", nargs="?", default="outputs/category_review.xlsx", metavar="file",
                   help="the review file you edited (.xlsx or .csv)")
    p.add_argument("--approve-pending", action="store_true", help="treat rows without a decision as 'approve'")
    sp.add_parser("export", help="write all final outputs")
    p = sp.add_parser("quality-v2", help="audit + correct the handover data set (never modifies the input)")
    p.add_argument("--input", default="outputs/dataset_handover.xlsx"); p.add_argument("--out", default="outputs/quality_v2")
    p = sp.add_parser("run-book", help="ONE book by ASIN, ISBN or title: VLB-TIX visit -> images -> OCR/Gemini facts "
                      "-> shared fact store (main database; only this book's images go to OCR/Gemini)")
    p.add_argument("title", nargs="?", help='title (+ author) if you have no ASIN/ISBN, e.g. "Euch Fallwickl"')
    p.add_argument("--asin", help="Amazon ASIN; for printed books this is the ISBN-10, e.g. 3498007122")
    p.add_argument("--isbn", help="ISBN-13 / EAN (or ISBN-10)")
    p.add_argument("--author", help="author name (added to the title search)")
    p.add_argument("--pick", type=int, metavar="N", help="title search: take hit number N without asking")
    p.add_argument("--force-visit", action="store_true", help="visit VLB-TIX again even if visited today")
    p.add_argument("--no-visit", action="store_true", help="no VLB-TIX visit: use the images saved earlier")
    p.add_argument("--gemini-mode", choices=["off", "ambiguous_only", "all_relevant"],
                   help="default: gemini_mode from config.json")
    p.add_argument("--gemini-confirmed", action="store_true", help="do not ask before sending images to Gemini")
    p.add_argument("--no-push", action="store_true", help="only scrape and extract; push-observations sends it later")
    p.add_argument("--url", help="store address for this run, e.g. http://127.0.0.1:8000 (serve-local)")
    p.add_argument("--ocr-workers", type=int, metavar="N")
    p.add_argument("--debug", action="store_true", help="save screenshots + page text to logs\\vlbtix_debug")
    sp.add_parser("export-dataset", help="data set behind the features for teammates (dataset_handover.xlsx + CSVs)")
    sp.add_parser("build-features", help="turn approved categories into per-book features (feature_dictionary.xlsx, "
                                         "model_features_*.csv) with timestamps")
    p = sp.add_parser("remove-images", help="take specific saved images out (moved to data\\_removed)")
    p.add_argument("--isbn", required=True); p.add_argument("--ids", nargs="+", required=True, metavar="img_00X")
    p = sp.add_parser("prune-card-images", help="remove saved listing thumbnails (magazines, previews, awards)")
    p.add_argument("--dry-run", action="store_true")
    p = sp.add_parser("prune-icons", help="remove saved social-media logo images (Instagram/TikTok icons)")
    p.add_argument("--dry-run", action="store_true")
    sp.add_parser("remove-demo-books", help="delete the synthetic demo books (titles starting with SYNTHETIC)")
    sp.add_parser("status", help="show progress")
    return ap


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    settings = load_settings(Path(args.root))
    setup_logging(settings.path(settings.log_dir), args.verbose)
    from . import util
    util.CSV_DELIMITER = settings.csv_delimiter
    for d in (settings.images_dir, settings.batches_dir, settings.results_dir, settings.outputs_dir, "input"):
        settings.path(d).mkdir(parents=True, exist_ok=True)
    conn = dbm.connect(settings.db_path)
    dbm.init_db(conn)
    try:
        result = dispatch(args, settings, conn)
        if isinstance(result, dict) and isinstance(result.get("summary_text"), str):
            print(result["summary_text"])          # commands with a readable summary (run-book)
        elif result is not None:
            _print(result)
        dbm.log_event(conn, args.cmd, json.dumps(result, default=str)[:2000] if result else "")
        return 0
    except Exception as e:  # concise message for users; full trace in logs/pipeline.log
        log.debug("command failed", exc_info=True)
        log.error("%s: %s", type(e).__name__, e)
        return 1
    finally:
        conn.close()


def _discover_sample(args, settings, conn):
    """Discover the chosen sample books; books not on VLB-TIX are swapped for reserves, which are then
    looked up too (a few rounds at most)."""
    from .sampling import books_to_discover, refresh_sample, sample_report
    from .sources.vlbtix_playwright import VlbTixPlaywrightSource
    src = VlbTixPlaywrightSource(settings, debug=args.debug)
    total = {"rounds": 0, "books_checked": 0, "found": 0, "images_saved": 0, "not_found": [], "replaced": []}
    for _ in range(4):
        refresh = refresh_sample(conn, args.sample)
        total["replaced"] += refresh["promoted"]
        todo = books_to_discover(conn, args.sample)
        if not todo:
            break
        if args.limit:
            todo = todo[:args.limit]
        rep = src.discover(conn, None, args.dry_run, todo, False, False)
        total["rounds"] += 1
        total["books_checked"] += len(todo)
        for k in ("found", "images_saved"):
            total[k] += rep.get(k, 0)
        total["not_found"] += rep.get("not_found", [])
        if args.dry_run or args.limit:
            break
    return total | {"progress": sample_report(conn, settings, args.sample)}


def dispatch(args, settings, conn):
    c = args.cmd
    if c == "init":
        return {"database": str(settings.db_path), "allowed_domains": settings.allowed_domains,
                "vlbtix_live_enabled": settings.vlbtix_live_enabled}
    if c == "import-books":
        from .books import import_books
        from .util import write_csv
        rep = import_books(conn, _file(args.csv), args.dry_run, args.sheet)
        out = {"summary": rep.summary(), "skipped_by_reason": rep.invalid_by_reason()}
        if rep.invalid:
            f = settings.path(settings.outputs_dir) / "import_books_skipped.csv"
            write_csv(f, ["line", "ean", "asin", "reason"], rep.invalid)
            out["skipped_rows_file"] = str(f)
        return out
    if c == "import-image-urls":
        from .sources.url_manifest import import_url_manifest
        return import_url_manifest(conn, _file(args.csv), args.dry_run)
    if c == "import-local-images":
        from .collector import import_local_images
        return import_local_images(conn, settings, _file(args.csv), args.dry_run)
    if c == "collect":
        from .collector import collect
        return collect(conn, settings, args.limit, args.dry_run, args.concurrency)
    if c == "retry-failed":
        from .collector import reset_failed
        return {"reset_to_pending": reset_failed(conn, args.include_rejected)}
    if c == "vlbtix-login":
        from .sources.vlbtix_playwright import interactive_login
        return {"profile": str(interactive_login(settings, args.url))}
    if c == "vlbtix-logout":
        from .sources.vlbtix_playwright import logout
        return {"profile_deleted": logout(settings)}
    if c == "discover-vlbtix" and args.sample:
        if args.workers > 1 or args.isbn_file:
            raise ValueError("--sample cannot be combined with --workers or --isbn-file")
        return _discover_sample(args, settings, conn)
    if c == "discover-vlbtix":
        from .sources.vlbtix_playwright import VlbTixPlaywrightSource
        from .isbn import to_isbn13
        isbns = [to_isbn13(x) or x for x in (args.isbn or [])] or None
        if args.revisit_upcoming:
            from .evidence.captures import upcoming_for_revisit
            isbns = (isbns or []) + upcoming_for_revisit(conn)
            args.refresh = True
            log.info("revisit: %d upcoming book(s) due for a new capture", len(isbns))
            if not isbns:
                return {"message": "no upcoming book is due for a revisit"}
        if args.isbn_file:
            from .sources.vlbtix_parallel import pending_isbns, read_isbn_file
            listed, bad = read_isbn_file(_file(args.isbn_file))
            if bad:
                log.warning("%d line(s) in %s are not book EANs (978/979) and are skipped: %s",
                            len(bad), args.isbn_file, bad[:10])
            if args.workers <= 1:
                todo, missing, done = pending_isbns(conn, settings, listed, args.retry_not_found, args.refresh)
                if missing:
                    log.warning("%d EAN(s) not in the book list - run import-books first: %s", len(missing), missing[:10])
                log.info("%s: %d books listed, %d already checked, %d to visit", args.isbn_file, len(listed), done,
                         len(todo))
                if not todo:
                    return {"books_listed": len(listed), "already_done": done, "message": "nothing to do"}
                isbns = (isbns or []) + todo
            else:
                isbns = (isbns or []) + listed
        if args.workers > 1:
            if args.dry_run:
                raise ValueError("--dry-run works without --workers (it only looks, nothing is saved)")
            from .sources.vlbtix_parallel import discover_parallel
            return discover_parallel(conn, settings, isbns, args.workers, args.limit, args.retry_not_found,
                                     args.refresh, args.debug)
        rep = VlbTixPlaywrightSource(settings, debug=args.debug).discover(conn, args.limit, args.dry_run, isbns,
                                                                          args.retry_not_found, args.refresh)
        if len(rep["images"]) > 30:   # keep the console readable on big runs; full list via collection-report
            rep["images"] = rep["images"][:30] + [f"... {len(rep['images']) - 30} more (see collection-report)"]
        if len(rep["relations"]) > 10:
            rep["relations"] = rep["relations"][:10] + [f"... {len(rep['relations']) - 10} more (see relations-report)"]
        return rep
    if c == "relations-report":
        from .relations import relations_report
        return relations_report(conn, settings)
    if c == "collection-report":
        from .export import collection_report
        return collection_report(conn, settings)
    if c == "prepare-batch":
        from .batches import prepare_batch
        only = None
        if args.sample:
            from .sampling import sample_isbns
            only = sample_isbns(conn, args.sample)
        reps = []
        for _ in range(max(1, args.count)):
            rep = prepare_batch(conn, settings, args.books, args.max_images, args.dry_run, only, args.per_book)
            reps.append(rep)
            if rep.get("batch_id") is None or args.dry_run:
                break
        return reps[0] if len(reps) == 1 else {"batches": [r for r in reps if r.get("batch_id")],
                                               "images": sum(r.get("images", 0) for r in reps),
                                               "note": reps[-1].get("message", "")}
    if c == "sample-books":
        from .sampling import build_sample, parse_quotas
        return build_sample(conn, settings, _file(args.file), args.sheet, args.name,
                            parse_quotas(args.quota, args.size), args.seed, args.max_per_publisher,
                            args.reserve_share, args.replace, args.dry_run)
    if c == "sample-report":
        from .sampling import sample_report
        return sample_report(conn, settings, args.name)
    if c == "release-batch":
        from .batches import release_batch
        return {"released_images": release_batch(conn, args.batch_id)}
    if c == "rebuild-batch":
        from .batches import rebuild_batch
        return rebuild_batch(conn, settings, args.batch_id)
    if c == "refresh-prompts":
        from .batches import refresh_prompts
        return {"prompts_updated": refresh_prompts(conn, settings)}
    if c == "reopen-batch":
        from .batches import reopen_batch
        return reopen_batch(conn, args.batch_id)
    if c == "import-results":
        from .results import import_results
        rep = import_results(conn, settings, _file(args.json_file), args.batch, args.correction)
        return {k: v for k, v in rep.items() if k != "issues"} | {"issue_count": len(rep["issues"]),
                                                                  "issues": rep["issues"][:15]}
    if c == "extract-all":
        from .evidence.runner import run_extraction
        stages = [x.strip() for x in args.stages.split(",")] if args.stages else None
        return run_extraction(conn, settings, stages, args.limit, args.ocr_workers, args.gemini_confirmed)
    if c == "gemini-queue":
        from .evidence.gemini_observe import export_queue
        return export_queue(conn, settings, args.mode)
    if c == "gemini-selftest":
        from .evidence.gemini_observe import selftest
        return selftest(settings)
    if c == "gemini-review":
        from .evidence.gemini_observe import review_export
        return review_export(conn, settings)
    if c == "extraction-status":
        from .evidence.runner import extraction_status
        return extraction_status(conn, settings)
    if c == "review-queue":
        from .evidence.runner import review_queue
        return review_queue(conn, settings, args.limit)
    if c == "author-report":
        from .evidence.authors import author_report
        return author_report(conn, settings, [_file(f) for f in args.list], all_tabs=args.all_tabs)
    if c == "gemini-usernames":
        from .evidence.authors import _read_lists
        from .evidence.gemini_accounts import run_username_check
        from .evidence.runner import stop_file
        sf = stop_file(settings)
        sf.unlink(missing_ok=True)
        lists = _read_lists([_file(f) for f in args.list])[0] if args.list else None
        run_id = "usr_" + dbm.now().replace(":", "").replace("-", "")[:15]
        rep = run_username_check(conn, settings, run_id, confirmed=args.gemini_confirmed, limit=args.limit,
                                 dry_run=args.dry_run, should_stop=sf.exists, lists=lists)
        if settings.feature_store_auto_push and not args.dry_run and rep.get("sent"):
            from .evidence.runner import push_stage
            rep["push"] = push_stage(conn, settings)
        return rep
    if c == "push-observations":
        from .evidence.push_store import push
        return push(conn, settings, dry_run=args.dry_run, limit=args.limit, retry_rejected=args.retry_rejected,
                    to_file=args.to_file, url=args.url, resend_all=args.resend_all)
    if c == "test-book":
        from .evidence.testbook import run_test_book
        query = " ".join(x for x in (args.title, args.author) if x) or None
        return run_test_book(conn, settings, query=query, isbn=args.isbn, pick=args.pick,
                             gemini_mode=args.gemini_mode, gemini_confirmed=args.gemini_confirmed, debug=args.debug)
    if c == "run-book":
        from .evidence.runbook import run_book
        query = " ".join(x for x in (args.title, args.author) if x) or None
        return run_book(conn, settings, asin=args.asin, isbn=args.isbn, query=query, pick=args.pick,
                        force_visit=args.force_visit, no_visit=args.no_visit, gemini_mode=args.gemini_mode,
                        gemini_confirmed=args.gemini_confirmed, push_enabled=not args.no_push, url=args.url,
                        ocr_workers=args.ocr_workers, debug=args.debug)
    if c == "import-observations":
        from .evidence.colleague import import_observations
        return import_observations(conn, settings, _file(args.file))
    if c == "extract-gemini":
        from .gemini_extract import run_extract
        return run_extract(conn, settings, batches=args.batch, all_prepared=args.all_prepared, limit=args.limit,
                           dry_run=args.dry_run, yes=args.yes, trial=args.trial)
    if c == "compare-extractions":
        from .gemini_extract import compare_extractions
        return compare_extractions(conn, settings, _file(args.json_file))
    if c == "export-findings":
        from .taxonomy import export_findings
        return export_findings(conn, settings, args.attributes_per_part, args.examples_per_attribute, args.fresh)
    if c == "import-taxonomy":
        from .taxonomy import import_taxonomy
        return import_taxonomy(conn, settings, _file(args.json_file))
    if c == "apply-review":
        from .taxonomy import apply_review
        return apply_review(conn, settings, _file(args.csv), args.approve_pending)
    if c == "quality-v2":
        from .quality import quality_v2
        return quality_v2(settings.path(args.input), settings.path(args.out))
    if c == "export-dataset":
        from .dataset import export_dataset
        return export_dataset(conn, settings)
    if c == "build-features":
        from .features import build_features
        return build_features(conn, settings)
    if c == "export":
        from .export import export_all
        return export_all(conn, settings)
    if c == "remove-images":
        from .collector import remove_images
        from .isbn import to_isbn13
        return remove_images(conn, settings, to_isbn13(args.isbn) or args.isbn, args.ids)
    if c == "prune-card-images":
        from .collector import prune_card_thumbnails
        return prune_card_thumbnails(conn, settings, args.dry_run)
    if c == "prune-icons":
        from .collector import prune_icon_images
        return prune_icon_images(conn, settings, args.dry_run)
    if c == "remove-demo-books":
        from .books import remove_demo_books
        return remove_demo_books(conn)
    if c == "status":
        from .export import status
        return status(conn)
    raise SystemExit(f"unknown command {c}")


if __name__ == "__main__":
    sys.exit(main())

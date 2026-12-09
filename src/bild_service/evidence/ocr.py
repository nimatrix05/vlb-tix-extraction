"""Local OCR, once per image content (sha256). No paid service, nothing leaves the computer.

Engines: RapidOCR (the PaddleOCR detection/recognition models on ONNX runtime - same models, easy install on
Windows) and Tesseract as fallback. Results keep every text block with its box and recognition score, so new
features can later be filled from them without reading the images again.
"""
from __future__ import annotations

import json
import os
import sqlite3
import time
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path

from PIL import Image, ImageOps

from ..config import Settings
from ..db import now
from ..util import log


class OcrUnavailable(RuntimeError):
    pass


def _pkg_version(name: str) -> str:
    try:
        from importlib.metadata import version
        return version(name)
    except Exception:
        return "unknown"


class RapidOcrEngine:
    name = "rapidocr"

    def __init__(self):
        try:
            from rapidocr_onnxruntime import RapidOCR
        except ImportError:
            raise OcrUnavailable("RapidOCR ist nicht installiert: pip install rapidocr_onnxruntime") from None
        self._eng = RapidOCR()
        self.version = "rapidocr_onnxruntime " + _pkg_version("rapidocr_onnxruntime")

    def read(self, img: Image.Image) -> list[dict]:
        import numpy as np
        res, _ = self._eng(np.asarray(img.convert("RGB"))[:, :, ::-1])   # model expects BGR
        out = []
        for box, text, score in res or []:
            xs, ys = [p[0] for p in box], [p[1] for p in box]
            out.append({"text": str(text), "score": float(score), "box": [min(xs), min(ys), max(xs), max(ys)]})
        return out


class TesseractEngine:
    name = "tesseract"

    def __init__(self, lang: str = "deu+eng"):
        try:
            import pytesseract
            self.version = "tesseract " + str(pytesseract.get_tesseract_version())
        except Exception:
            raise OcrUnavailable("Tesseract nicht verfügbar: Tesseract-OCR installieren und pip install pytesseract") from None
        self._pt, self.lang = pytesseract, lang

    def read(self, img: Image.Image) -> list[dict]:
        d = self._pt.image_to_data(img.convert("RGB"), lang=self.lang, config="--psm 3",
                                   output_type=self._pt.Output.DICT)
        lines: dict[tuple, dict] = {}
        for i, word in enumerate(d["text"]):
            if not word.strip() or float(d["conf"][i]) < 0:
                continue
            key = (d["block_num"][i], d["par_num"][i], d["line_num"][i])
            x, y, w, h = d["left"][i], d["top"][i], d["width"][i], d["height"][i]
            ln = lines.setdefault(key, {"words": [], "scores": [], "box": [x, y, x + w, y + h]})
            ln["words"].append(word); ln["scores"].append(float(d["conf"][i]) / 100)
            b = ln["box"]; ln["box"] = [min(b[0], x), min(b[1], y), max(b[2], x + w), max(b[3], y + h)]
        return [{"text": " ".join(v["words"]), "score": sum(v["scores"]) / len(v["scores"]), "box": v["box"]}
                for v in lines.values()]


class FakeEngine:
    """Tests: text per image is read from a JSON sidecar next to the image ('<file>.ocr.json')."""
    name = "fake"
    version = "fake 1"

    def read(self, img: Image.Image, path: Path | None = None) -> list[dict]:
        side = Path(str(path) + ".ocr.json") if path else None
        if side and side.exists():
            return json.loads(side.read_text(encoding="utf-8"))
        return []


def make_engine(name: str, fallback: str = ""):
    for n in [name] + ([fallback] if fallback and fallback != name else []):
        try:
            return {"rapidocr": RapidOcrEngine, "tesseract": TesseractEngine, "fake": FakeEngine}[n]()
        except OcrUnavailable as e:
            log.warning("%s - die nächste OCR-Engine wird versucht", e)
        except KeyError:
            raise ValueError(f"unbekannte OCR-Engine {n!r} (rapidocr, tesseract)") from None
    raise OcrUnavailable("keine OCR-Engine verfügbar - RapidOCR installieren: pip install rapidocr_onnxruntime")


def prepare(path: Path, upscale_below: int) -> tuple[Image.Image, float]:
    """Orientation from EXIF, RGB, small images enlarged x2 (OCR reads small print better). Returns (image, scale)."""
    with Image.open(path) as im:
        im.seek(0)
        img = ImageOps.exif_transpose(im).convert("RGB")
    scale = 1.0
    if max(img.size) < upscale_below:
        scale = 2.0
        img = img.resize((img.width * 2, img.height * 2), Image.LANCZOS)
    return img, scale


def read_image(engine, path: Path, upscale_below: int) -> dict:
    t0 = time.monotonic()
    img, scale = prepare(path, upscale_below)
    blocks = engine.read(img, path) if isinstance(engine, FakeEngine) else engine.read(img)
    for b in blocks:                                   # boxes back to original pixels
        b["box"] = [round(v / scale, 1) for v in b["box"]]
    blocks.sort(key=lambda b: (round(b["box"][1] / 12), b["box"][0]))   # reading order: lines, then left->right
    text = "\n".join(b["text"] for b in blocks)
    scores = [b["score"] for b in blocks]
    return {"full_text": text, "blocks": blocks, "mean_score": round(sum(scores) / len(scores), 4) if scores else None,
            "word_count": len(text.split()), "duration_ms": int((time.monotonic() - t0) * 1000)}


# ------------------------------------------------------------------ worker processes (Windows: spawn-safe)
_ENGINE = None


def _init_worker(name: str, fallback: str):
    global _ENGINE
    os.environ.setdefault("OMP_NUM_THREADS", "2")
    _ENGINE = make_engine(name, fallback)


def _work(item: tuple[str, str, int]) -> tuple[str, str, str, dict | None, str | None]:
    sha, path, upscale = item
    try:
        return sha, _ENGINE.name, _ENGINE.version, read_image(_ENGINE, Path(path), upscale), None
    except Exception as e:  # one bad image never stops the batch
        return sha, _ENGINE.name, _ENGINE.version, None, f"{type(e).__name__}: {e}"[:300]


def pending_images(conn: sqlite3.Connection, settings: Settings, engine_name: str,
                   isbns: list[str] | None = None) -> list[tuple[str, str]]:
    """One file per distinct image content not yet read with this engine + settings version
    (only the images of these books if `isbns` is given)."""
    only = f" AND i.isbn13 IN ({','.join('?' * len(isbns))})" if isbns else ""
    rows = conn.execute(
        "SELECT i.sha256, MIN(i.local_path) FROM images i WHERE NOT EXISTS (SELECT 1 FROM ocr_results o WHERE "
        "o.sha256=i.sha256 AND o.engine=? AND o.params_version=? AND o.status='completed')" + only +
        " GROUP BY i.sha256 ORDER BY MIN(i.isbn13)", (engine_name, settings.ocr_params_version, *(isbns or []))
    ).fetchall()
    base = settings.path(settings.images_dir)
    return [(r[0], str(base / r[1])) for r in rows]


def _store(conn, settings, sha, engine, version, res, err) -> None:
    conn.execute(
        "INSERT INTO ocr_results(sha256, engine, engine_version, params_version, status, full_text, blocks_json, "
        "mean_score, word_count, duration_ms, error, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?) "
        "ON CONFLICT(sha256, engine, params_version) DO UPDATE SET status=excluded.status, "
        "full_text=excluded.full_text, blocks_json=excluded.blocks_json, mean_score=excluded.mean_score, "
        "word_count=excluded.word_count, duration_ms=excluded.duration_ms, error=excluded.error, "
        "engine_version=excluded.engine_version, created_at=excluded.created_at",
        (sha, engine, version, settings.ocr_params_version, "failed" if err else "completed",
         res["full_text"] if res else None, json.dumps(res["blocks"], ensure_ascii=False) if res else None,
         res["mean_score"] if res else None, res["word_count"] if res else None,
         res["duration_ms"] if res else None, err, now()))


def run_ocr(conn: sqlite3.Connection, settings: Settings, limit: int | None = None, workers: int | None = None,
            engine=None, should_stop=lambda: False, isbns: list[str] | None = None) -> dict:
    """Read every image content once. Re-running continues where it stopped; failed images are retried.
    `isbns`: only the images of these books (run-book)."""
    eng_name = engine.name if engine else settings.ocr_engine
    if engine is None:            # resolve the engine once here, so a missing package is reported before work starts
        engine = make_engine(settings.ocr_engine, settings.ocr_fallback)
        eng_name = engine.name
    todo = pending_images(conn, settings, eng_name, isbns)[: limit or None]
    rep = {"engine": eng_name, "engine_version": engine.version, "images_to_read": len(todo), "completed": 0,
           "failed": 0, "seconds": 0.0}
    if not todo:
        return rep
    t0 = time.monotonic()
    n = max(1, int(workers or settings.ocr_workers))
    missing = [(s, p) for s, p in todo if not Path(p).is_file()]
    for sha, p in missing:
        _store(conn, settings, sha, eng_name, engine.version, None, f"file missing: {p}")
        rep["failed"] += 1
    todo = [(s, p) for s, p in todo if Path(p).is_file()]
    if n == 1 or isinstance(engine, FakeEngine) or len(todo) < 4:
        for i, (sha, p) in enumerate(todo, 1):
            if should_stop():
                rep["stopped"] = True
                break
            try:
                res, err = read_image(engine, Path(p), settings.ocr_upscale_below), None
            except Exception as e:
                res, err = None, f"{type(e).__name__}: {e}"[:300]
            _store(conn, settings, sha, eng_name, engine.version, res, err)
            rep["failed" if err else "completed"] += 1
            if i % 50 == 0:
                conn.commit()
                log.info("OCR %d/%d Bilder", i, len(todo))
    else:
        with ProcessPoolExecutor(max_workers=n, initializer=_init_worker,
                                 initargs=(eng_name, settings.ocr_fallback)) as pool:
            futs = [pool.submit(_work, (s, p, settings.ocr_upscale_below)) for s, p in todo]
            for i, f in enumerate(as_completed(futs), 1):
                sha, name, ver, res, err = f.result()
                _store(conn, settings, sha, name, ver, res, err)
                rep["failed" if err else "completed"] += 1
                if i % 50 == 0:
                    conn.commit()
                    el = time.monotonic() - t0
                    log.info("OCR %d/%d Bilder, noch etwa %.0f min", i, len(todo), el / i * (len(todo) - i) / 60)
                if should_stop():
                    rep["stopped"] = True
                    for g in futs:
                        g.cancel()
                    break
    conn.commit()
    rep["seconds"] = round(time.monotonic() - t0, 1)
    return rep


def best_ocr(conn: sqlite3.Connection, settings: Settings, sha: str) -> sqlite3.Row | None:
    """The OCR result used downstream: current settings version, completed, any engine (main engine first)."""
    return conn.execute(
        "SELECT * FROM ocr_results WHERE sha256=? AND params_version=? AND status='completed' "
        "ORDER BY engine=? DESC, created_at DESC LIMIT 1",
        (sha, settings.ocr_params_version, settings.ocr_engine)).fetchone()

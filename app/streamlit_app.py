"""NOVI Image Extractor - start page.   Start:  streamlit run app/streamlit_app.py

Long jobs run in a separate background process (app/worker.py), so closing the browser does not stop them."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import streamlit as st

ROOT = Path(os.environ.get("NOVI_ROOT") or Path(__file__).resolve().parents[1])
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from bild_service import db as dbm  # noqa: E402
from bild_service.config import load_settings  # noqa: E402
from bild_service.evidence.runner import extraction_status, review_queue, stop_file  # noqa: E402

WORKER, LOG = ROOT / "data" / "worker.json", ROOT / "logs" / "worker.log"


def alive(pid: int) -> bool:
    if os.name == "nt":
        import ctypes
        k = ctypes.windll.kernel32
        h = k.OpenProcess(0x1000, False, pid)          # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return False
        code = ctypes.c_ulong()
        k.GetExitCodeProcess(h, ctypes.byref(code))
        k.CloseHandle(h)
        return code.value == 259                       # STILL_ACTIVE
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def worker_state() -> dict | None:
    if WORKER.exists():
        w = json.loads(WORKER.read_text(encoding="utf-8"))
        w["running"] = alive(int(w["pid"]))
        return w
    return None


def start(jobs: list[list[str]]) -> None:
    LOG.parent.mkdir(parents=True, exist_ok=True)
    log = open(LOG, "a", encoding="utf-8")
    flags = (subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.DETACHED_PROCESS) if os.name == "nt" else 0
    p = subprocess.Popen([sys.executable, str(Path(__file__).with_name("worker.py")), json.dumps(jobs)],
                         cwd=str(ROOT), stdout=log, stderr=subprocess.STDOUT, creationflags=flags,
                         env=os.environ | {"NOVI_ROOT": str(ROOT), "PYTHONIOENCODING": "utf-8"},
                         start_new_session=os.name != "nt")
    WORKER.parent.mkdir(parents=True, exist_ok=True)
    WORKER.write_text(json.dumps({"pid": p.pid, "jobs": jobs, "started": time.strftime("%Y-%m-%d %H:%M:%S")}),
                      encoding="utf-8")


def save_config(key: str, value) -> None:
    cfg = ROOT / "config.json"
    data = json.loads(cfg.read_text(encoding="utf-8")) if cfg.exists() else {}
    data[key] = value
    cfg.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


st.set_page_config(page_title="NOVI Bild-Extraktion", layout="wide")
settings = load_settings(ROOT)
conn = dbm.connect(settings.db_path)
dbm.init_db(conn)
w = worker_state()
busy = bool(w and w["running"])

st.title("NOVI Bild-Extraktion")
st.caption("Einmal erfassen, mehrfach auswerten: VLB-TIX-Bilder -> lokale OCR -> Beobachtungen -> Merkmale -> DATUM-+-ASIN-Datei")

s = extraction_status(conn, settings)
c = st.columns(6)
c[0].metric("Bücher", s["books"]); c[1].metric("Bücher erfasst", s["books_with_capture"])
c[2].metric("Bilder", s["images"]); c[3].metric("Verschiedene Bilder", s["distinct_images"])
c[4].metric("OCR gelesen", s["ocr_completed"]); c[5].metric("OCR fehlgeschlagen", s["ocr_failed"])
c = st.columns(6)
d = s["filter_decisions"]
c[0].metric("Für Gemini (verarbeiten)", d.get("process", 0) + d.get("uncertain", 0))
c[1].metric("Archiviert / wiederverwendet", d.get("archive", 0) + d.get("reuse", 0))
c[2].metric("Beobachtungen", s["observations"]); c[3].metric("Mehrdeutig", s["ambiguous_observations"])
c[4].metric("Gemini-Aufrufe", s["gemini_calls"]); c[5].metric("Gemini-Kosten (USD)", s["gemini_cost_usd"])

st.subheader("Lauf")
if busy:
    st.info(f"Läuft seit {w['started']}: {' -> '.join(' '.join(j) for j in w['jobs'])}")
col1, col2 = st.columns(2)
with col1:
    scrape_new = st.checkbox("Bücher, die auf VLB-TIX noch nicht geprüft sind, erstmals besuchen (braucht eine gültige Anmeldung)", value=False)
    revisit = st.checkbox("Auch noch nicht erschienene Bücher erneut besuchen (wöchentliche Historie)", value=False)
    workers = st.number_input("Erfassungs-Worker", 1, 4, 3)
    ocr_workers = st.number_input("OCR-Prozesse", 1, 8, int(settings.ocr_workers))
with col2:
    mode = st.selectbox("Gemini-Modus", ["off", "ambiguous_only", "all_relevant"],
                        index=["off", "ambiguous_only", "all_relevant"].index(settings.gemini_mode))
    if mode != settings.gemini_mode and st.button("Gemini-Modus speichern"):
        save_config("gemini_mode", mode)
        st.rerun()
    confirm = st.checkbox("Ich bestätige, dass die ausgewählten Bilder in diesem Lauf an Google Gemini gesendet werden",
                          disabled=settings.gemini_mode == "off")
b = st.columns(5)
if b[0].button("Extraktion starten / fortsetzen", disabled=busy, type="primary"):
    jobs = []
    if scrape_new:
        jobs.append(["discover-vlbtix", "--workers", str(workers)])
    if revisit:
        jobs.append(["discover-vlbtix", "--revisit-upcoming", "--workers", str(workers)])
    jobs.append(["extract-all", "--ocr-workers", str(ocr_workers)] + (["--gemini-confirmed"] if confirm else []))
    start(jobs)
    st.rerun()
if b[1].button("Nach dem aktuellen Element pausieren", disabled=not busy):
    stop_file(settings).parent.mkdir(parents=True, exist_ok=True)
    stop_file(settings).write_text("pause", encoding="utf-8")
    st.toast("Pause angefordert - der Lauf stoppt nach dem aktuellen Bild")
if b[2].button("Merkmale neu berechnen + exportieren", disabled=busy):
    start([["extract-all", "--stages", "features,export"]])
    st.rerun()
if b[3].button("Fehlgeschlagene wiederholen / OCR fortsetzen", disabled=busy):
    start([["extract-all", "--stages", "ocr,similarity,filter,observe", "--ocr-workers", str(ocr_workers)]])
    st.rerun()
if b[4].button("Aktualisieren"):
    st.rerun()

st.subheader("Buchliste")
up = st.file_uploader("Bücher hinzufügen (CSV oder Excel mit EAN/ISBN- und/oder ASIN-Spalten)", type=["csv", "xlsx"])
if up is not None and st.button("Diese Datei importieren", disabled=busy):
    dest = ROOT / "input" / "uploads" / up.name
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(up.getvalue())
    from bild_service.books import import_books
    rep = import_books(conn, dest, False, None)
    st.success(rep.summary())

st.subheader("Exporte")
for folder in ("novi", "evidence"):
    files = sorted((ROOT / settings.outputs_dir / folder).glob("*.*"), key=lambda p: p.stat().st_mtime, reverse=True)[:4]
    for f in files:
        st.download_button(f"{folder}/{f.name} herunterladen", f.read_bytes(), file_name=f.name, key=f"dl-{folder}-{f.name}")
    if not files:
        st.caption(f"Noch kein {folder}-Export")

st.subheader("Prüfliste")
rq = review_queue(conn, settings, 300)
st.caption(f"{len(rq)} offene(r) Fall/Fälle - die Pipeline läuft weiter; diese brauchen nur bei Gelegenheit einen Blick")
if rq:
    st.dataframe(rq, hide_index=True)

st.subheader("Protokoll")
if LOG.exists():
    st.code("".join(LOG.read_text(encoding="utf-8", errors="replace").splitlines(keepends=True)[-40:]) or "(leer)")

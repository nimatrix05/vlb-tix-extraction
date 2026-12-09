"""Acceptance test of an installation (container or PC) - user-facing output in German:  python -m bild_service selftest [--api URL] [--require-api]

Visits no website, uses no licensed image and sends nothing anywhere:
  * folders and database: bild-home (or the project folder) is writable, pipeline.db is sound
  * versions: the installed packages are the tested ones (deploy/constraints.txt in the image)
  * browser: headless Chromium starts and renders a test page; every network request of that page is blocked
  * OCR + word list: the OCR engine reads the test page and the word list finds the known facts on it
  * run API: health, 401 without / with a wrong token, 200 with the token, 422 for a bad ASIN (no run is started),
    404 for an unknown run, and the last run is still served (runs survive a restart)
  * info: VLB-TIX / Gemini switched on, Gemini key set, VLB-TIX login kept (lasting cookies), free disk space
Prints one PASS / FAIL / WARN / SKIP / INFO line per check; any FAIL ends with exit code 1.
Secrets are never printed: for keys and tokens only whether they are set; for the login only a cookie count."""
from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import sqlite3
import sys
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path

from .config import Settings

# Text of the test page: phrases taken from real VLB-TIX marketing images (Fallwickl run, 08.12.2026).
TEST_LINES = ["LESEEXEMPLAR AUF NETGALLEY", "SPIEGEL Bestseller", "Online-Marketing-Kampagne", "A1-Wendeplakat",
              "Newsletter-Werbung", "Lesereise und Gewinnspiel"]
MIN_EXPECTED = 8                       # the word list must know at least this many facts on the test page
KEY_PACKAGES = ("playwright", "rapidocr_onnxruntime", "onnxruntime", "opencv-python", "numpy", "Pillow", "fastapi",
                "uvicorn", "google-genai", "httpx")
CONSTRAINTS = ("deploy/constraints.txt", "deploy/bild/constraints.txt")      # in the image / in the repository
CONTAINER_API = "http://api:8001"      # the api service as seen from the cli service (same compose network)
LOCAL_API = "http://127.0.0.1:8001"
UNKNOWN_RUN = "rb-00000000-000000-000000"
RUN_DIR = re.compile(r"^rb-\d{8}-\d{6}-[0-9a-f]{6}$")
MIN_FREE_GB = 2.0


LABEL = {"PASS": "OK", "FAIL": "FEHLER", "WARN": "WARNUNG", "SKIP": "ÜBERSPRUNGEN", "INFO": "INFO"}


class SelftestFailed(RuntimeError):
    pass


def say(text: str) -> None:
    print(text, flush=True)          # line by line: OCR and the browser take a few seconds


@dataclass
class Report:
    out: Callable[[str], None] = say
    counts: dict = field(default_factory=lambda: {"PASS": 0, "FAIL": 0, "WARN": 0, "SKIP": 0, "INFO": 0})
    lines: list = field(default_factory=list)

    def add(self, status: str, text: str) -> None:
        self.counts[status] += 1
        self.lines.append((status, text))
        self.out(f"  {LABEL[status]:<12} {text}")


def in_container() -> bool:
    return os.environ.get("BILD_CONTAINER") == "1"


def _norm(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _pkg(name: str) -> str | None:
    try:
        return version(name)
    except PackageNotFoundError:
        return None


# ------------------------------------------------------------------------------------------------ local checks
def check_folders(settings: Settings, rep: Report) -> None:
    bad = []
    for rel in (str(Path(settings.db_file).parent), settings.outputs_dir, settings.log_dir):
        d = settings.path(rel)
        try:
            d.mkdir(parents=True, exist_ok=True)
            probe = d / f".selftest_{secrets.token_hex(4)}"
            probe.write_text("ok", encoding="utf-8")
            probe.unlink()
        except OSError as e:
            bad.append(f"{rel} ({type(e).__name__})")
    if bad:
        hint = " - unter Linux BILD_UID/BILD_GID in .env auf `id -u` / `id -g` setzen" if in_container() else ""
        rep.add("FAIL", "Ordner nicht beschreibbar: " + ", ".join(bad) + hint)
    else:
        rep.add("PASS", f"Ordner beschreibbar: {settings.db_file.split('/')[0]}, {settings.outputs_dir}, {settings.log_dir}")


def check_database(conn: sqlite3.Connection, rep: Report) -> None:
    try:
        ok = conn.execute("PRAGMA quick_check").fetchone()[0]
        books = conn.execute("SELECT COUNT(*) FROM books").fetchone()[0]
        images = conn.execute("SELECT COUNT(*) FROM images").fetchone()[0]
    except sqlite3.Error as e:
        rep.add("FAIL", f"Datenbank: {type(e).__name__}: {e}")
        return
    if ok == "ok":
        rep.add("PASS", f"Datenbank in Ordnung ({books} Bücher, {images} Bilder)")
    else:
        rep.add("FAIL", f"Datenbankprüfung: {str(ok)[:200]}")


def read_constraints(settings: Settings) -> tuple[Path | None, dict[str, str]]:
    for rel in CONSTRAINTS:
        p = settings.path(rel)
        if p.is_file():
            pins = {}
            for line in p.read_text(encoding="utf-8").splitlines():
                line = line.split("#", 1)[0].strip()
                if "==" in line:
                    name, ver = line.split("==", 1)
                    pins[_norm(name)] = ver.strip()
            return p, pins
    return None, {}


def check_versions(settings: Settings, rep: Report, installed: Callable[[str], str | None] = _pkg) -> None:
    py = ".".join(map(str, sys.version_info[:3]))
    rep.add("INFO", "Versionen: python " + py + " | " +
            " | ".join(f"{n} {installed(n) or '-'}" for n in KEY_PACKAGES))
    path, pins = read_constraints(settings)
    if not pins:
        rep.add("SKIP" if not in_container() else "FAIL", "Versionsliste: keine constraints.txt gefunden")
        return
    diff = []
    for name, want in sorted(pins.items()):
        have = installed(name)
        if have != want:
            diff.append(f"{name} {have or 'fehlt'} (getestet {want})")
    if not diff:
        rep.add("PASS", f"installierte Pakete = getestete Versionen ({len(pins)} festgelegt in {path.name})")
    elif in_container():
        rep.add("FAIL", f"{len(diff)} Paket(e) weichen von den getesteten Versionen ab: " + "; ".join(diff[:6]) +
                (" ..." if len(diff) > 6 else "") + " - neu bauen: docker compose build --no-cache")
    else:
        rep.add("WARN", f"{len(diff)} Paket(e) weichen von den getesteten Docker-Versionen ab (außerhalb von Docker normal): " +
                "; ".join(diff[:4]) + (" ..." if len(diff) > 4 else ""))


def lasting_vlbtix_cookies(profile: Path) -> int | None:
    """Number of lasting (persistent) cookies for vlbtix.de in the browser profile. Names and values are not read."""
    dbs = [p for p in (profile / "Default" / "Network" / "Cookies", profile / "Default" / "Cookies") if p.is_file()]
    if not dbs:
        return None
    n = 0
    for db in dbs:
        try:
            con = sqlite3.connect(f"file:{db.as_posix()}?mode=ro&immutable=1", uri=True)
            try:
                n += con.execute("SELECT COUNT(*) FROM cookies WHERE host_key LIKE '%vlbtix.de' AND is_persistent=1"
                                 ).fetchone()[0]
            finally:
                con.close()
        except sqlite3.Error:
            continue
    return n


def report_config(settings: Settings, rep: Report) -> None:
    vl = settings.vlbtix_live_enabled and bool(settings.vlbtix_permission_reference)
    rep.add("INFO", "VLB-TIX: " + ("an (Freigabereferenz gesetzt)" if vl else "aus") +
            f" | Gemini: {'an' if settings.gemini_enabled else 'aus'} (Modus {settings.gemini_mode}), "
            f"Schlüssel {'gesetzt' if os.environ.get('GEMINI_API_KEY') else 'nicht gesetzt'}")
    from .sources.vlbtix_playwright import profile_dir
    prof = profile_dir(settings)
    if not prof.exists():
        rep.add("WARN" if vl else "INFO", "VLB-TIX-Anmeldung: noch keine - vor dem ersten Buch den Anmeldeschritt ausführen")
    else:
        n = lasting_vlbtix_cookies(prof)
        if n is None:
            rep.add("WARN" if vl else "INFO", "VLB-TIX-Anmeldung: Profil ohne Cookies - den Anmeldeschritt erneut ausführen")
        elif n <= 1:
            rep.add("WARN" if vl else "INFO", f"VLB-TIX-Anmeldung: nur {n} dauerhafte(s) vlbtix.de-Cookie(s) - die Anmeldung "
                    "wurde wohl nicht behalten; neu anmelden ('Angemeldet bleiben' anhaken, vor Enter /app/products prüfen)")
        else:
            rep.add("INFO", f"VLB-TIX-Anmeldung: Profil mit {n} dauerhaften vlbtix.de-Cookies (scheint behalten)")
    try:
        free = shutil.disk_usage(settings.path(str(Path(settings.db_file).parent))).free / 1e9
        rep.add("WARN" if free < MIN_FREE_GB else "INFO", f"freier Speicherplatz für die Daten: {free:.1f} GB")
    except OSError:
        pass


# --------------------------------------------------------------------------------------- browser, OCR, rules
def _page_html() -> str:
    rows = "".join(f"<p>{t}</p>" for t in TEST_LINES)
    return ("<html><head><style>body{margin:0;background:#fff;color:#000;font-family:'Liberation Sans',Arial,"
            "Helvetica,sans-serif}div{padding:30px 40px}p{font-size:44px;margin:0 0 26px 0}</style></head>"
            f"<body><div>{rows}</div></body></html>")


def render_test_page(out: Path, rep: Report) -> bool:
    """Headless Chromium, fresh browser (not the VLB-TIX profile), all network requests blocked."""
    t0 = time.monotonic()
    try:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                ctx = browser.new_context(viewport={"width": 1100, "height": 640})
                blocked: list[str] = []
                ctx.route("**/*", lambda route: (blocked.append(route.request.url), route.abort()))
                page = ctx.new_page()
                page.set_content(_page_html())
                page.screenshot(path=str(out))
                ver = browser.version
            finally:
                browser.close()
    except Exception as e:
        rep.add("FAIL", f"Browser: Headless-Chromium startete nicht oder zeigte nichts an: {type(e).__name__}: {str(e)[:300]}")
        return False
    extra = f", {len(blocked)} Anfrage(n) blockiert" if blocked else ""
    rep.add("PASS", f"Browser: Headless-Chromium {ver} hat die Testseite in {time.monotonic() - t0:.1f} s dargestellt "
            f"(Netzwerk blockiert{extra})")
    return True


def draw_test_image(out: Path) -> None:
    """Fallback when the browser fails, so OCR and the word list are still tested."""
    from PIL import Image, ImageDraw, ImageFont
    font = None
    for cand in ("/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
                 "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", "C:/Windows/Fonts/arial.ttf"):
        if Path(cand).is_file():
            font = ImageFont.truetype(cand, 44)
            break
    font = font or ImageFont.load_default(size=44)
    img = Image.new("RGB", (1100, 640), "white")
    d = ImageDraw.Draw(img)
    for i, t in enumerate(TEST_LINES):
        d.text((40, 30 + i * 96), t, fill="black", font=font)
    img.save(out)


def check_ocr(settings: Settings, image: Path, rep: Report, engine=None) -> dict | None:
    from .evidence.ocr import make_engine, read_image
    try:
        engine = engine or make_engine(settings.ocr_engine, settings.ocr_fallback)
        res = read_image(engine, image, settings.ocr_upscale_below)
    except Exception as e:
        rep.add("FAIL", f"OCR: {type(e).__name__}: {str(e)[:300]}")
        return None
    n, score = len(res["blocks"]), res["mean_score"] or 0
    status = "PASS" if n >= len(TEST_LINES) - 2 and score >= 0.8 else "FAIL"
    rep.add(status, f"OCR: {getattr(engine, 'version', engine.name)} hat {n} Zeile(n) gelesen, mittlere Sicherheit "
            f"{score:.2f}, {res['duration_ms'] / 1000:.1f} s")
    return res


def expected_facts(lex) -> set[tuple[str, str]]:
    return {(a, v) for line in TEST_LINES for a, v, _, _ in lex.match(line)}


def check_rules(settings: Settings, ocr: dict, rep: Report) -> None:
    from .evidence.observations import load_lexicon
    try:
        lex = load_lexicon(settings)
    except Exception as e:
        rep.add("FAIL", f"Wortliste: {type(e).__name__}: {e}")
        return
    want = expected_facts(lex)
    units = [b["text"] for b in ocr["blocks"]] + [ocr["full_text"]]      # like observe_ocr: lines + whole text
    got = {(a, v) for u in units for a, v, _, _ in lex.match(u)}
    missing = sorted(want - got)
    if len(want) < MIN_EXPECTED:
        rep.add("FAIL", f"Wortliste {lex.version}: kennt nur {len(want)} Befund(e) auf der Testseite "
                f"(erwartet mindestens {MIN_EXPECTED}) - config/ocr_lexicon.yaml geändert?")
    elif missing:
        rep.add("FAIL", f"Wortliste {lex.version}: {len(want) - len(missing)}/{len(want)} Befunde gefunden; es fehlen "
                + ", ".join(f"{a}={v}" for a, v in missing) + " | OCR-Text: "
                + ocr["full_text"].replace("\n", " / ")[:240])
    else:
        rep.add("PASS", f"Wortliste {lex.version}: alle {len(want)} erwarteten Befunde auf der Testseite gefunden")


# ----------------------------------------------------------------------------------------------------- API
def last_run(settings: Settings) -> tuple[str, str] | None:
    base = settings.path(settings.outputs_dir) / "run_book"
    runs = [p for p in base.glob("rb-*/run.json") if RUN_DIR.match(p.parent.name)] if base.is_dir() else []
    if not runs:
        return None
    newest = max(runs, key=lambda p: p.stat().st_mtime)
    try:
        return newest.parent.name, json.loads(newest.read_text(encoding="utf-8")).get("status") or "?"
    except (OSError, ValueError):
        return None


def check_api(settings: Settings, rep: Report, base: str, require: bool, client=None) -> None:
    import httpx
    own = client is None
    client = client or httpx.Client(base_url=base, timeout=10.0, trust_env=False)
    try:
        try:
            h = client.get("/v1/health")
        except httpx.HTTPError as e:
            msg = f"API unter {base} nicht erreichbar ({type(e).__name__})"
            hint = " - starten: docker compose up -d api" if in_container() else " - starten oder --api URL angeben"
            rep.add("FAIL" if require else "SKIP", msg + hint)
            return
        try:
            body = h.json()
        except ValueError:
            body = None
        ok = h.status_code == 200 and isinstance(body, dict) and body.get("status") == "ok"
        rep.add("PASS" if ok else "FAIL", f"API-Zustand unter {base}: HTTP {h.status_code}")
        token = os.environ.get("RUN_API_TOKEN", "")
        r = client.get("/v1/runs")
        rep.add("PASS" if r.status_code == 401 else "FAIL", f"API ohne Token: HTTP {r.status_code} (erwartet 401)")
        r = client.get("/v1/runs", headers={"Authorization": f"Bearer wrong-{secrets.token_hex(8)}"})
        rep.add("PASS" if r.status_code == 401 else "FAIL", f"API mit falschem Token: HTTP {r.status_code} "
                "(erwartet 401)")
        if not token:
            rep.add("FAIL" if require else "SKIP", "API mit Token: RUN_API_TOKEN ist hier nicht gesetzt (.env)")
            return
        auth = {"Authorization": f"Bearer {token}"}
        r = client.get("/v1/runs", headers=auth)
        rep.add("PASS" if r.status_code == 200 else "FAIL", f"API mit Token: HTTP {r.status_code} (erwartet 200"
                + ("; Token in .env weicht von dem der API ab?" if r.status_code == 401 else "") + ")")
        if r.status_code != 200:
            return
        r = client.get("/v1/run-book?asin=12", headers=auth)
        rep.add("PASS" if r.status_code == 422 else "FAIL", f"API lehnt eine ungültige ASIN ab: HTTP {r.status_code} "
                "(erwartet 422, kein Lauf gestartet)")
        r = client.get(f"/v1/runs/{UNKNOWN_RUN}", headers=auth)
        rep.add("PASS" if r.status_code == 404 else "FAIL", f"API unbekannter Lauf: HTTP {r.status_code} (erwartet 404)")
        prev = last_run(settings)
        if not prev:
            rep.add("SKIP", "API liefert frühere Läufe: noch kein Lauf (ein Buch laufen lassen, neu starten, selftest erneut ausführen)")
            return
        rid, st = prev
        r = client.get(f"/v1/runs/{rid}", headers=auth)
        try:
            same = r.status_code == 200 and r.json().get("status") == st
        except ValueError:
            same = False
        if not same and r.status_code == 404 and not in_container():
            rep.add("WARN", f"API kennt den letzten Lauf {rid} dieses Rechners nicht (HTTP 404) - läuft auf diesem Port "
                    "eine andere Installation, z. B. der Container mit eigenem bild-home? Dann ist das normal")
            return
        rep.add("PASS" if same else "FAIL", f"API liefert den letzten Lauf {rid} ({st}): HTTP {r.status_code}"
                + (" - Läufe überstehen einen Neustart" if same else ""))
    finally:
        if own:
            client.close()


def check_db_service(settings: Settings, rep: Report, transport=None) -> None:
    """Central MariaDB through the DB service: reachable and the key valid? One read call; nothing is sent."""
    from .evidence import db_service as dbs
    if not os.environ.get(dbs.KEY_ENV, "").strip():
        rep.add("SKIP", f"DB-Dienst: nicht eingerichtet ({dbs.KEY_ENV} ist hier nicht gesetzt; nur für send-db nötig)")
        return
    try:
        base = dbs.service_url(settings)
        with dbs.make_client(settings, base, dbs.read_key(), transport) as client:
            dbs.preflight(client, base)
    except dbs.ServiceError as e:
        rep.add("FAIL", f"DB-Dienst: {e}")
        return
    rep.add("PASS", f"DB-Dienst unter {base} erreichbar, Schlüssel angenommen (nur gelesen, nichts gesendet)")


# ------------------------------------------------------------------------------------------------------ main
def run_selftest(conn: sqlite3.Connection, settings: Settings, api: str | None = None, require_api: bool = False,
                 out: Callable[[str], None] = say) -> None:
    rep = Report(out=out)
    where = "Container" if in_container() else "dieser Rechner"
    out(f"Selbsttest Bild-Workflow ({where}) - kein VLB-TIX-Besuch, keine lizenzierten Bilder, nichts wird irgendwohin gesendet")
    check_folders(settings, rep)
    check_database(conn, rep)
    check_versions(settings, rep)
    report_config(settings, rep)
    with tempfile.TemporaryDirectory(prefix="bild_selftest_") as tmp:
        img = Path(tmp) / "testpage.png"
        if not render_test_page(img, rep):
            draw_test_image(img)
            rep.add("INFO", "OCR-Test läuft mit einem gezeichneten Testbild weiter")
        ocr = check_ocr(settings, img, rep)
        if ocr:
            check_rules(settings, ocr, rep)
    base = (api or os.environ.get("BILD_API_URL") or (CONTAINER_API if in_container() else LOCAL_API)).rstrip("/")
    check_api(settings, rep, base, require_api)
    check_db_service(settings, rep)
    c = rep.counts
    out(f"Ergebnis: {c['PASS']} bestanden, {c['FAIL']} fehlgeschlagen, {c['WARN']} Warnung(en), {c['SKIP']} übersprungen")
    if c["FAIL"]:
        raise SelftestFailed(f"{c['FAIL']} Prüfung(en) fehlgeschlagen - siehe die FEHLER-Zeilen oben")

"""Author overview from the collected VLB-TIX data (no internet, no paid service).

One Excel file with four tabs:
  README          - what is in the file and how it was derived
  Books           - every book in the database with its author
  Authors_Social  - one row per author: social platforms, usernames and follower counts the publisher shows
  Ambiguous_Lines - OCR lines that need interpretation (who/what they refer to), with book and author

Sources, strongest first: the VLB-TIX section names under which the publisher shows an author's channel
("Instagram 252K Follower*innen"), the OCR text of those profile screenshots, hand labels for logo-only images
(config/social_logo_labels.yaml) and @handles in banners/covers/marketing sheets. Nothing is looked up online:
usernames are as read from the images and follower counts as the publisher showed them (date unknown).
Empty cell = no information in our data (not "no account").
"""
from __future__ import annotations

import json
import re
import sqlite3
import unicodedata
from collections import defaultdict
from pathlib import Path

from ..config import Settings
from ..db import now
from ..util import log
from .captures import _SECTION

REPORT_VERSION = "authors-v1"
PLATFORMS = ["Instagram", "TikTok", "YouTube", "Facebook", "LinkedIn", "Twitch", "X", "Pinterest"]
WITH_FOLLOWERS = ["Instagram", "TikTok", "YouTube", "Facebook", "LinkedIn", "Twitch"]

SEC_PLATFORM = {
    "Instagram": r"insta(gram)?|\big\b", "TikTok": r"tik ?tok|booktok", "YouTube": r"you ?tube|abonnent",
    "Facebook": r"facebook", "LinkedIn": r"linked ?in", "Twitch": r"twitch", "X": r"twitter|\bx\.com",
    "Pinterest": r"pinterest",
}
SEC_EXTRA = {"Podcast": r"podcast", "Blog": r"blog"}
SOCIAL_SECTION = re.compile(r"social|follower|abonnent|community|onlinepr|kan.le? de[rs] autor", re.I)
NOT_AUTHOR_CHANNEL = re.compile(r"zeichnung des covers|dekoaufsteller|stimmen von followern|zu gast bei", re.I)
AUTHOR_PHOTO_SECTION = re.compile(r"^(autor|autorin|autor / autorin|übersetzer|illustrator)", re.I)

# OCR look of profile pages, for screenshots under generic "Social Media" sections
OCR_PLATFORM = {
    "Instagram": r"beitr.?ge.{0,60}follower.{0,40}gefolgt|follower.{0,30}gefolgt.{0,30}beitr",
    "TikTok": r"follower\*?innen.{0,40}likes|gefolgt.{0,40}follower\*?innen",
    "YouTube": r"abonnenten.{0,20}videos|@\S+\s*[·•]\s*[\d.,]+\s*(tsd\.?\s*)?abonnent",
    "LinkedIn": r"linkedin|kontakte",
}
UI_WORDS = re.compile(r"\b(folgen|beitr.?ge|follower|gefolgt|nachricht|abonn|abonnieren|following|posts)\b", re.I)
HANDLE_TOKEN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._]{2,29}")
STOP_TOKENS = {"instagram", "tiktok", "youtube", "folgen", "profil", "home", "suche", "search", "facebook",
               "linkedin", "anmelden", "registrieren", "follow", "message", "nachricht", "videos", "reels"}
EMAIL_OR_SITE = re.compile(r"\.(de|com|ch|at|net|org|io|eu|me|shop|store|info)$", re.I)
NOT_A_PERSON = re.compile(r"gmail|gmx|proton|outlook|icloud|yahoo|linktr|wonderl|netflix|hulu|paramount|primevideo|"
                          r"istock|pexels|pixabay|freepik|shutterstock|adobe|unsplash|getty|depositphotos|"
                          r"amazon|spotify|agency|verlag|"
                          r"books?_?de$|buecher|bucher|literatur|lesen|buchhandel", re.I)
PHOTO_CREDIT = re.compile(r"(foto|photo|bild|©|credit|copyright|illustration)\s*:?\s*$", re.I)

PAID_WORDS = re.compile(r"\bads?\b|(media|social|online|meta|tiktok|instagram|facebook|amazon)\s*-?\s*ads?\b|anzeige|werbung|paid|sponsor|targeting|kampagne|campaign|spots?\b", re.I)
PLATFORM_WORDS = re.compile(r"instagram|tiktok|facebook|youtube|social[ -]?media|meta\b|pinterest|booktok|"
                            r"bookstagram|threads", re.I)
MEDIA_WORDS = re.compile(r"netflix|prime video|disney\+?|verfilm|kinofilm|im kino|kinostart|zum film|zur serie|"
                         r"tv-serie|streaming|videospiel|zum spiel|h.rspiel|podcast", re.I)
COMPARISON = re.compile(r"f.r (alle )?fans von|f.r leser\*?innen von|im stil von|in der tradition von|"
                        r"f.r alle,? die .{0,30}(liebten|mochten|lieben)", re.I)
PRIORITY_UNCLEAR = re.compile(r"\b(top-?titel|lead-?titel|highlight-?titel|schwerpunkt(?!titel))", re.I)


def fold(s: str) -> str:
    s = unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]", "", s)


def parse_followers(text: str) -> int | None:
    """'252K' -> 252000, '1,1 Mio.' -> 1100000, '725.000' -> 725000, '43,3 Tausend' -> 43300. Likes and
    dates are ignored; numbers below 100 without a unit are not taken (too unsure)."""
    t = re.sub(r"\[?\s*stand[^\]]*\]?", " ", text or "", flags=re.I)
    t = re.sub(r"[\d.,]+\s*(k|m|mio\.?|tsd\.?|tausend)?\s*likes", " ", t, flags=re.I)
    m = re.search(r"(\d{1,3}(?:[.,]\d{3})+|\d+(?:[.,]\d+)?)\s*(mio\b\.?|millionen|million|m\b|k\b|tsd\b\.?|tausend)?",
                  t, re.I)
    if not m:
        return None
    num, unit = m.group(1), (m.group(2) or "").lower()
    if unit:
        val = float(num.replace(".", "").replace(",", ".")) if re.fullmatch(r"\d{1,3}([.,]\d{3})+", num) \
            else float(num.replace(",", "."))
        val *= 1_000_000 if unit.startswith("m") else 1_000
    else:
        val = float(re.sub(r"[.,]", "", num)) if re.fullmatch(r"\d{1,3}([.,]\d{3})+", num) else float(num.replace(",", "."))
        if val < 100:
            return None
    return int(round(val))


def _ocr_followers(text: str, platform: str) -> int | None:
    word = r"abonnent" if platform == "YouTube" else r"follower"
    m = re.search(r"([\d.,]+\s*(?:mio\.?|m|k|tsd\.?|tausend)?)\s*" + word, text or "", re.I)
    return parse_followers(m.group(1)) if m else None


def platforms_in_section(section: str) -> set[str]:
    s = section.lower()
    if NOT_AUTHOR_CHANNEL.search(s):
        return set()
    return {p for p, rx in SEC_PLATFORM.items() if re.search(rx, s)}


def handle_from_section(section: str) -> str | None:
    s = section.strip()
    for rx in (r"(?:instagram|insta|tiktok|youtube)(?:\.com)?\s*/\s*@?([A-Za-z0-9_.]{3,30})",
               r"@([A-Za-z0-9_.]{3,30})", r"profil\s+[\"„]?([a-z0-9_.]{3,30})"):
        m = re.search(rx, s, re.I)
        if m:
            return m.group(1).rstrip(".")
    return None


def handle_from_profile(blocks: list[dict], platform: str) -> str | None:
    """Username at the top of an Instagram/TikTok profile screenshot, or the @handle of a YouTube channel."""
    text = "\n".join(b["text"] for b in blocks)
    m = re.search(r"@([A-Za-z0-9_.\-]{3,40})\s*[·•.,]?\s*[\d.,]+\s*(?:tsd\.?\s*|mio\.?\s*)?abonnent", text, re.I)
    if m:
        return m.group(1)
    if platform == "YouTube" or not re.search(r"follower|abonnent|gefolgt|beitr.?ge", text, re.I):
        return None                                   # not a profile page (post, video, story ...)
    first_ui = next((i for i, b in enumerate(blocks) if UI_WORDS.search(b["text"])), None)
    head = blocks[: first_ui if first_ui is not None else 3][:6]
    for b in head:
        tok = (b["text"].split() or [""])[0].strip(".,:;·•|")
        # usernames are shown in lower case; a capitalised word is the display name ("Melanie Pignitter")
        if HANDLE_TOKEN.fullmatch(tok) and re.search(r"[a-z]", tok) and tok.lower() not in STOP_TOKENS \
                and (tok == tok.lower() or re.search(r"[._0-9]", tok)):
            return tok.lower()
    return None


def at_handles(text: str) -> list[tuple[str, str]]:
    """(@handle, platform hint) from free text; skips e-mail addresses, websites, photo credits ('© Name' read as
    '@ Name') and obvious non-person accounts."""
    out = []
    for m in re.finditer(r"@([A-Za-z0-9_.]{3,30})", text or ""):
        start = m.start()
        if start > 0 and re.match(r"[A-Za-z0-9._%+\-]", text[start - 1]):
            continue                                   # part of an e-mail address
        h = m.group(1).rstrip(".")
        if start > 0 and text[start - 1] == "/":       # link: keep only links to a platform profile
            dom = re.search(r"(instagram|tiktok|youtube)\.com/$", text[max(0, start - 15):start], re.I)
            if dom:
                out.append((h, {"instagram": "Instagram", "tiktok": "TikTok", "youtube": "YouTube"}[dom.group(1).lower()]))
            continue
        if EMAIL_OR_SITE.search(h) or NOT_A_PERSON.search(h) or PHOTO_CREDIT.search(text[max(0, start - 14):start]):
            continue
        ctx = text[max(0, start - 70): m.end() + 40].lower()
        hint = next((p for p, rx in (("Instagram", r"insta|\big\b|gram"), ("TikTok", r"tiktok"),
                                     ("YouTube", r"youtube"), ("X", r"twitter")) if re.search(rx, ctx)), "")
        out.append((h, hint))
    return out


def name_matches(handle: str, author: str) -> bool:
    h = fold(handle)
    parts = [fold(p) for p in re.split(r"[,\s\-]+", author or "") if len(fold(p)) >= 4]
    return any(p in h for p in parts) or (len(h) >= 5 and h in fold(author))


KEY_WORDS = ["spiegel", "bestseller", "spitzentitel", "schwerpunkttitel", "instagram", "tiktok", "facebook",
             "youtube", "netgalley", "vorablesen", "lovelybooks", "plakat", "aufsteller", "kampagne", "influencer",
             "newsletter", "verfilmung", "netflix", "podcast", "leseexemplar", "anzeige", "werbung", "display",
             "lesereise", "booktok", "bookstagram", "leserunde", "gewinnspiel"]


def possible_misread(line: str) -> str | None:
    """A key word that OCR probably misread ('SPIEEL' -> spiegel, 'Spltzentitel' -> spitzentitel). Exact hits are
    not returned: those are already readable."""
    from difflib import SequenceMatcher
    sq = fold(line)
    if any(k in sq for k in KEY_WORDS):
        return None
    for tok in re.findall(r"[A-Za-zÄÖÜäöüß0-9]{5,}", line):
        t = fold(tok)
        for k in KEY_WORDS:
            if abs(len(t) - len(k)) <= 2 and t[0] == k[0] and SequenceMatcher(None, t, k).ratio() >= 0.8:
                return k
    return None


def load_logo_labels(settings: Settings) -> dict[str, list[str]]:
    p = settings.path("config/social_logo_labels.yaml")
    if not p.exists():
        return {}
    import yaml
    data = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    return {sha: list(v.get("platforms") or []) for sha, v in (data.get("images") or {}).items()}


def _read_lists(paths: list[Path]) -> tuple[dict[str, dict], list[str]]:
    """Optional book lists (weekly report, NOVI list, ...): title/author/SKU by ASIN and EAN, plus list name."""
    import openpyxl
    from ..util import read_table
    by_key: dict[str, dict] = {}
    names = []
    for path in paths:
        label = re.sub(r"^[0-9a-f]{8}-", "", path.stem)
        label = re.sub(r"[_\-\s]*\d{4}[-.]\d{2}[-.]\d{2}.*$|[_\-\s]*\d{2}\.\d{2}\.\d{4}.*$", "", label).strip(" -_")
        names.append(label)
        tables = []
        if path.suffix.lower() in (".xlsx", ".xlsm"):
            wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
            for ws in wb.worksheets:
                rows = list(ws.iter_rows(values_only=True))
                for i, r in enumerate(rows[:6]):
                    hdr = [str(x or "").strip().lower() for x in r]
                    if {"asin", "ean"} & set(hdr) or "isbn" in hdr:
                        tables.append([dict(zip(hdr, rr)) for rr in rows[i + 1:]])
                        break
        else:
            tables.append(read_table(path))
        for rows in tables:
            for r in rows:
                get = lambda *ks: next((str(r[k]).strip() for k in ks if r.get(k) not in (None, "")), "")
                asin, ean = get("asin"), re.sub(r"\D", "", get("ean", "isbn13", "isbn", "gtin"))
                if not (asin or ean):
                    continue
                rec = {"title": get("title", "titel", "buchtitel"), "author": get("author", "autor", "authors"),
                       "sku": get("sku"), "lists": {label}}
                for k in filter(None, [asin, ean]):
                    cur = by_key.setdefault(k, {"title": "", "author": "", "sku": "", "lists": set()})
                    for f in ("title", "author", "sku"):
                        cur[f] = cur[f] or rec[f]
                    cur["lists"] |= rec["lists"]
    return by_key, names


WEB_CHECK_FILE = "data/social_web_checks.csv"
PROFILE_URL = {"Instagram": "https://www.instagram.com/{h}/", "TikTok": "https://www.tiktok.com/@{h}",
               "YouTube": "https://www.youtube.com/@{h}", "X": "https://x.com/{h}",
               "Pinterest": "https://www.pinterest.com/{h}/", "Twitch": "https://www.twitch.tv/{h}"}
VERIFIED, DIFFER, NOT_FOUND, OTHER_PERSON = ("verified", "username verified, followers differ",
                                            "not found on the web", "username belongs to someone else")


def load_web_checks(settings: Settings) -> dict[tuple[str, str, str], dict]:
    """Results of checking usernames/followers against public web sources (data/social_web_checks.csv, kept
    between runs; one row per author + platform + username, newest check wins)."""
    from ..util import read_table
    p = settings.path(WEB_CHECK_FILE)
    if not p.exists():
        return {}
    out = {}
    for r in read_table(p):
        key = (fold(r.get("author", "")), r.get("platform", "").strip(), r.get("username", "").strip().lstrip("@").lower())
        if key[1] and key[2] and (key not in out or r.get("checked_on", "") >= out[key].get("checked_on", "")):
            out[key] = r
    return out


def check_result(ours: int | None, web: int | None, result: str) -> str:
    """'verified' needs the username confirmed and, if both numbers exist, the web count within -33 %/+50 % of ours
    (screenshots and trackers are from different dates)."""
    if result in (VERIFIED, DIFFER) and ours and web:
        return VERIFIED if 0.67 <= web / ours <= 1.5 else DIFFER
    return result


def _section_kind(section: str, sha: str, logos: dict) -> str:
    if sha in logos or platforms_in_section(section) or SOCIAL_SECTION.search(section):
        return "social"
    if AUTHOR_PHOTO_SECTION.search(section.strip()):
        return "author_photo"
    return "content"


def collect(conn: sqlite3.Connection, settings: Settings, lists: dict[str, dict] | None = None) -> dict:
    lists = lists or {}
    logos = load_logo_labels(settings)
    books = {}
    for isbn, asin, title, author, publisher, pub, status, page, n_img in conn.execute(
            "SELECT b.isbn13, b.asin, b.title, b.author, b.publisher, b.publication_date, l.status, l.product_page, "
            "(SELECT COUNT(*) FROM images i WHERE i.isbn13=b.isbn13) FROM books b "
            "LEFT JOIN vlbtix_lookups l ON l.isbn13=b.isbn13 ORDER BY b.isbn13"):
        extra = lists.get(asin or "") or lists.get(isbn) or {}
        books[isbn] = {"isbn": isbn, "asin": asin or "", "title": title or extra.get("title") or "",
                       "title_hint": "" if (title or extra.get("title")) else extra.get("sku", ""),
                       "author": (author or extra.get("author") or "").strip(), "publisher": publisher or "",
                       "pub": pub or "", "status": status or "not checked", "page": page or "", "images": n_img,
                       "ocr": 0, "lists": sorted(extra.get("lists", []))}

    authors: dict[str, dict] = {}

    def akey(b: dict) -> str:
        return fold(b["author"]) or f"~missing-{b['isbn']}"   # books without author are never merged

    def A(b: dict) -> dict:
        key = akey(b)
        if key not in authors:
            authors[key] = {"name": b["author"] or f"(author missing) EAN {b['isbn']}", "books": [], "platforms": defaultdict(set),
                            "followers": {}, "total": None, "extra": defaultdict(set), "other": {}, "src": set(),
                            "refs": []}
        return authors[key]

    for b in books.values():
        A(b)["books"].append(b["isbn"])

    publishers = {fold(t) for b in books.values() for t in re.split(r"[\s()&,]+", b["publisher"])
                  if len(fold(t)) >= 3 and fold(t) not in {"verlag", "und", "der", "die", "das", "gmbh", "edition"}}
    ambiguous = []
    rows = conn.execute(
        "SELECT i.isbn13, i.image_id, i.rights_note, i.sha256, i.local_path, o.full_text, o.blocks_json "
        "FROM images i LEFT JOIN ocr_results o ON o.sha256=i.sha256 AND o.status='completed' AND o.params_version=? "
        "ORDER BY i.isbn13, i.image_id", (settings.ocr_params_version,)).fetchall()
    seen_img = set()
    for isbn, img, note, sha, path, text, blocks_json in rows:
        if (isbn, img) in seen_img:
            continue
        seen_img.add((isbn, img))
        b = books.get(isbn)
        if not b:
            continue
        m_sec = _SECTION.search(note or "")
        sec = m_sec.group(1).strip() if m_sec else ""   # full name incl. "über 725.000 Follower*innen"
        blocks = json.loads(blocks_json) if blocks_json else []
        if text is not None:
            b["ocr"] += 1
        a = A(b)
        kind = _section_kind(sec, sha, logos)
        ref = f"{isbn}/{img}"
        if kind == "social" and not NOT_AUTHOR_CHANNEL.search(sec):
            plats = platforms_in_section(sec)
            if not plats and sha in logos:
                plats = set(logos[sha])
            if not plats and text:
                plats = {p for p, rx in OCR_PLATFORM.items() if re.search(rx, text, re.I | re.S)}
            for p in sorted(SEC_EXTRA):
                if re.search(SEC_EXTRA[p], sec, re.I):
                    a["extra"][p].add(sec)
            sec_num = re.sub(r"\S*(\.com/|@)\S*", " ", sec)   # 'youtube.com/@kuni331' holds no count
            num = parse_followers(sec_num) if re.search(r"follower|abonnent|\d", sec_num, re.I) else None
            head = " | ".join(bl["text"] for bl in blocks[:6]) if blocks else ""
            if len(plats) == 1:
                p = next(iter(plats))
                hs = handle_from_section(sec)
                h = hs or (handle_from_profile(blocks, p) if blocks else None)
                a["platforms"][p].add(h or "")
                n = num if num is not None else (_ocr_followers(text, p) if text else None)
                if n is not None and p in WITH_FOLLOWERS:
                    a["followers"][p] = max(a["followers"].get(p, 0), n)
                a["src"].add(ref)
                a["refs"].append({"kind": ("section" if hs else "profile") if h else "no_username", "platform": p,
                                  "handle": h, "followers": n, "isbn": isbn, "img": img, "section": sec, "path": path,
                                  "text": head, "ocr": text is not None})
            elif plats:
                for p in plats:
                    a["platforms"][p].add("")
                if num is not None:
                    a["total"] = max(a["total"] or 0, num)
                a["src"].add(ref)
                cand = handle_from_profile(blocks, "Instagram") if blocks else None   # a profile is visible
                a["refs"].append({"kind": "several_platforms", "platform": ", ".join(sorted(plats)), "handle": cand,
                                  "followers": num, "isbn": isbn, "img": img, "section": sec, "path": path,
                                  "text": head, "ocr": text is not None})
            # other accounts named inside profile screenshots (book account, podcast account, ...)
            main = {h.lower() for hs in a["platforms"].values() for h in hs if h}
            for h, hint in at_handles(text or ""):
                if h.lower() not in main:
                    a["other"].setdefault(h, hint)
                    a["refs"].append({"kind": "bio", "platform": hint, "handle": h, "followers": None, "isbn": isbn,
                                      "img": img, "section": sec, "path": path, "text": _context(text, h),
                                      "ocr": True})
            continue
        if not text:
            continue
        # ----- banners, covers, marketing sheets: @handles and lines that need interpretation
        if kind == "author_photo":
            continue
        lines = [bl["text"] for bl in blocks] or text.split("\n")
        scores = [bl.get("score") for bl in blocks] or [None] * len(lines)
        for h, hint in at_handles(text):
            if fold(h) in publishers:
                continue                               # the publisher's own account
            a["other"].setdefault(h, hint)
            a["refs"].append({"kind": "banner", "platform": hint, "handle": h, "followers": None, "isbn": isbn,
                              "img": img, "section": sec, "path": path, "text": _context(text, h), "ocr": True})
            if not name_matches(h, b["author"]):
                i = next((k for k, ln in enumerate(lines) if "@" + h in ln), 0)
                ambiguous.append(_amb("handle_unclear", "Whose account is this (author, co-author, influencer, "
                                      "publisher, photographer) and on which platform?", lines, i, scores, b, img, sec, path))
        joined = [ln for ln in lines]
        for i, ln in enumerate(joined):
            low = ln.lower()
            win = " ".join(joined[max(0, i - 2): i + 3]).lower()
            if "bestseller" in low and not re.search(r"bestseller\W{0,3}\s*autor", win.replace(" / ", "")):
                q = ("Campaign name or a real bestseller claim?" if "kampagne" in win else
                     "Series, not this title?" if "reihe" in win or "serie" in win else
                     "Which book is the bestseller: this title, an earlier book of the author, or another book? "
                     "Was it shown before release?")
                ambiguous.append(_amb("bestseller_reference", q, joined, i, scores, b, img, sec, path))
            if COMPARISON.search(low):
                ambiguous.append(_amb("comparison_title", "Comparison with another book/author - which one? "
                                      "(not a claim about this title)", joined, i, scores, b, img, sec, path))
            # standard box of the publishing group: 'Begleitung auf den Plattformen der Verlagsgruppe: Social Media,
            # Website/Newsletter, Radio/Podcast' - the publisher's own channels, not open
            group_block = bool(re.search(r"verlagsgruppe|website\s*/\s*newsletter", win))
            if PLATFORM_WORDS.search(low) and not PAID_WORDS.search(win) and not group_block:
                ambiguous.append(_amb("social_paid_or_own", "Paid ads by the publisher, or the author's/publisher's "
                                      "own posts?", joined, i, scores, b, img, sec, path))
            if MEDIA_WORDS.search(low) and not group_block and not ("podcast" in low and PAID_WORDS.search(win)):
                q = ("Author's own podcast, a guest appearance, podcast ads - or a book that belongs to a podcast?"
                     if "podcast" in low else "Does this title belong to a film/series/game, or is it only mentioned?")
                ambiguous.append(_amb("media_tie_in", q, joined, i, scores, b, img, sec, path))
            if PRIORITY_UNCLEAR.search(low):
                ambiguous.append(_amb("priority_label_unclear", "Is this the publisher's priority label "
                                      "(Spitzentitel/Schwerpunkttitel) or just wording?", joined, i, scores, b, img,
                                      sec, path))
            kw = possible_misread(ln)
            if kw:
                ambiguous.append(_amb("possible_misread", f"Probably '{kw}' misread by OCR - check the image",
                                      joined, i, scores, b, img, sec, path))
    return {"books": books, "authors": authors, "ambiguous": ambiguous, "akey": akey}


def _context(text: str, handle: str, width: int = 90) -> str:
    t = (text or "").replace("\n", " | ")
    i = t.find("@" + handle)
    i = t.lower().find(handle.lower()) if i < 0 else i
    return t[max(0, i - width): i + len(handle) + width] if i >= 0 else t[:2 * width]


def _amb(cat, question, lines, i, scores, b, img, sec, path):
    sc = scores[i] if i < len(scores) else None
    return {"category": cat, "question": question, "line": lines[i] if lines else "",
            "before": " | ".join(lines[max(0, i - 2): i]), "after": " | ".join(lines[i + 1: i + 3]),
            "score": round(sc, 2) if isinstance(sc, (int, float)) else None, "asin": b["asin"], "isbn": b["isbn"],
            "author": b["author"], "title": b["title"] or (f"[SKU] {b['title_hint']}" if b["title_hint"] else ""),
            "image": img, "section": sec, "path": path}


# ------------------------------------------------------------------ Excel
def _write(path: Path, readme: list[list], sheets: list[tuple[str, list[str], list[list], dict]],
           readme_title: str = "README", readme_last: bool = False) -> Path:
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter
    from ..util import _replace_or_fallback
    base, bold = Font(name="Arial", size=10), Font(name="Arial", size=10, bold=True)
    link = Font(name="Arial", size=10, color="0563C1", underline="single")
    fill = PatternFill("solid", fgColor="DDE5F0")
    wb = Workbook()
    ws = wb.active
    ws.title = readme_title
    for r in readme:
        ws.append(r)
    for row in ws.iter_rows():
        for c in row:
            c.font = bold if c.column == 1 else base
            c.alignment = Alignment(wrap_text=True, vertical="top")
    ws.column_dimensions["A"].width, ws.column_dimensions["B"].width = 30, 110
    for name, header, rows, opts in sheets:
        ws = wb.create_sheet(name)
        ws.append(header)
        for c in ws[1]:
            c.font, c.fill = bold, fill
            c.alignment = Alignment(wrap_text=True, vertical="center")
        widths = [min(max(len(h), 8), 30) for h in header]
        for r_i, r in enumerate(rows, start=2):
            ws.append(r)
            for j, v in enumerate(r):
                cell = ws.cell(row=r_i, column=j + 1)
                cell.font = base
                if isinstance(v, str):
                    if v[:1] in ("=", "+", "-", "@"):
                        cell.data_type = "s"           # text, never a formula
                    widths[j] = max(widths[j], min(len(v), opts.get("maxw", {}).get(header[j], 50)))
                elif isinstance(v, (int, float)) and header[j] in opts.get("pct", []):
                    cell.number_format = "+0%;-0%;0%"
                elif isinstance(v, int) and re.search(r"followers|subscribers", header[j], re.I):
                    cell.number_format = "#,##0"
            for col, target in opts.get("links", {}).items():
                j = header.index(col)
                tgt = target(r)
                if tgt:
                    cell = ws.cell(row=r_i, column=j + 1)
                    cell.hyperlink, cell.font = tgt, link
        for j, w in enumerate(widths):
            ws.column_dimensions[get_column_letter(j + 1)].width = w + 2
        ws.freeze_panes = opts.get("freeze", "B2")
        ws.auto_filter.ref = ws.dimensions
    if readme_last:
        wb.move_sheet(readme_title, offset=len(wb.sheetnames) - 1)
        wb.active = 0
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp.xlsx")
    wb.save(tmp)
    return _replace_or_fallback(tmp, path)


CONFUSABLE = re.compile(r"[a-zA-Z]0[a-z]|[a-z]1[a-z]")
OPEN_REASONS = {   # order = order in the tab
    "not_like_name": "Username does not look like the author's name - shown in the author's follower section, "
                     "check it is really theirs",
    "misread": "Possible OCR misread (0/O, 1/l) - check the spelling on the image",
    "web_differs": "Follower count on the web differs a lot from the publisher's number",
    "banner_author": "Author's account seen only on a banner/cover/marketing sheet, not on a profile screenshot",
    "banner_unclear": "Account on a banner/cover/marketing sheet - owner unclear (author, co-author, influencer, "
                      "illustrator, photographer?)",
    "bio": "Another account named in the profile text (book, podcast or partner account?)",
    "no_username": "Platform shown, but no username readable in the image",
    "several_platforms": "Several platforms in one image (logos or a total) - which username belongs to which "
                         "platform is not shown",
}


def _web_check(checks: dict, a: dict, p: str, h: str | None):
    c = checks.get((fold(a["name"]), p, (h or "").lower()))
    if not c:
        return None, None, None, None
    try:
        web = int(float(str(c.get("web_followers") or "").replace(",", "")))
    except ValueError:
        web = None
    return (check_result(a["followers"].get(p), web, c.get("result", "").strip()), web, c.get("checked_on"),
            c.get("source_url") or None)


def open_cases(data: dict, settings: Settings) -> list[dict]:
    """Username cases a person (or the Gemini follow-up) should look at: one dict per author + reason + username
    (+ platform for cases without a username) with the first image it was seen in ('r') and how often."""
    books, authors = data["books"], data["authors"]
    checks = load_web_checks(settings)
    out = []
    for key, a in authors.items():
        if key.startswith("~") and not a["platforms"]:
            continue
        mains = {h.lower() for hs in a["platforms"].values() for h in hs if h}
        cases: dict[tuple, dict] = {}
        for r in a["refs"]:
            h, p = r["handle"], r["platform"]
            reasons = []
            if r["kind"] == "no_username" and not any(x for x in a["platforms"].get(p, set()) if x):
                reasons.append("no_username")
            elif r["kind"] == "several_platforms" and not (h and h.lower() in mains) and not all(
                    any(x for x in a["platforms"].get(q.strip(), set()) if x) for q in p.split(",")):
                reasons.append("several_platforms")
            elif r["kind"] in ("profile", "section") and h:
                if not name_matches(h, a["name"]):
                    reasons.append("not_like_name")
                if CONFUSABLE.search(h):
                    reasons.append("misread")
                if _web_check(checks, a, p, h)[0] == DIFFER:
                    reasons.append("web_differs")
            elif r["kind"] == "bio" and h and h.lower() not in mains:
                reasons.append("bio")
            elif r["kind"] == "banner" and h and h.lower() not in mains:
                reasons.append("banner_author" if name_matches(h, a["name"]) else "banner_unclear")
            for why in reasons:
                k = (why, (h or "").lower(), p if why in ("no_username", "several_platforms") else "")
                if k in cases:
                    cases[k]["seen"] += 1
                    continue
                cases[k] = {"why": why, "r": r, "seen": 1}
        for c in cases.values():
            b = books[c["r"]["isbn"]]
            out.append(c | {"akey": key, "author": a["name"],
                            "title": b["title"] or (f"[SKU] {b['title_hint']}" if b["title_hint"] else "")})
    return out


G_PLATFORM = {"instagram": "Instagram", "tiktok": "TikTok", "youtube": "YouTube", "facebook": "Facebook",
              "linkedin": "LinkedIn", "twitch": "Twitch", "x": "X", "pinterest": "Pinterest"}


def _norm_handle(h: str | None) -> str:
    return re.sub(r"[^a-z0-9]", "", (h or "").lower().lstrip("@"))


def _gemini_status(case: dict, accounts: list[dict] | None) -> tuple[str | None, str]:
    """(Gemini's answer for the case's image, status)."""
    if accounts is None:
        return None, "open"
    if not accounts:
        return "no account found", "Gemini: nothing found"
    ans = "; ".join(f"@{x['username'] or '?'} {G_PLATFORM.get(x['platform'], x['platform'])} - {x['owner']}"
                    + (f" ({x['owner_name']})" if x.get("owner_name") else "")
                    + (f", {x['followers']:,} followers" if x.get("followers") else "") for x in accounts)
    r, why = case["r"], case["why"]
    if why in ("no_username", "several_platforms"):
        plats = {q.strip() for q in (r["platform"] or "").split(",")}
        hit = any(x["username"] and G_PLATFORM.get(x["platform"]) in plats for x in accounts)
    else:
        hit = any(_norm_handle(x["username"]) == _norm_handle(r["handle"]) and x["owner"] != "unclear"
                  for x in accounts)
    return ans, "answered by Gemini" if hit else "Gemini: still unclear"


def author_report(conn: sqlite3.Connection, settings: Settings, list_files: list[Path] | None = None,
                  all_tabs: bool = False) -> dict:
    """Excel with three tabs: Authors (usernames + followers per platform), Author_Books (the books of each author
    in our lists) and Open_Usernames (usernames that need a check, with everything we know about each case).
    all_tabs=True adds the older tabs Books, Web_Check and Ambiguous_Lines."""
    lists, list_names = _read_lists(list_files or [])
    data = collect(conn, settings, lists)
    books, authors, amb = data["books"], data["authors"], data["ambiguous"]
    checks = load_web_checks(settings)
    img_rel = lambda p: ("..\\" + settings.images_dir.replace("/", "\\") + "\\" + p.replace("/", "\\")) if p else ""
    title_of = lambda b: b["title"] or (f"[SKU] {b['title_hint']}" if b["title_hint"] else "")

    def plat_list(a):
        return [p for p in PLATFORMS if p in a["platforms"]]

    def web_check(a, p, h):
        return _web_check(checks, a, p, h)

    from .gemini_accounts import gemini_accounts
    gacc = gemini_accounts(conn, settings)
    cases_by = defaultdict(list)
    for c in open_cases(data, settings):
        cases_by[c["akey"]].append(c)

    author_rows, book_rows, open_rows, check_rows = [], [], [], []
    for key, a in sorted(authors.items(), key=lambda x: (x[0].startswith("~"), fold(x[1]["name"]))):
        bs = sorted((books[i] for i in a["books"]), key=lambda x: x["pub"] or "")
        real = not key.startswith("~")
        for b in bs:
            book_rows.append([a["name"], title_of(b), b["asin"], b["isbn"], b["publisher"], b["pub"],
                              ", ".join(b["lists"]), b["status"], b["images"], len(bs)])
        if not real and not a["platforms"]:
            continue
        # web checks per username
        status, dates = [], []
        for p in PLATFORMS:
            for h in sorted(x for x in a["platforms"].get(p, set()) if x):
                res, web, on, src = web_check(a, p, h)
                if res:
                    status.append(f"{p}: {res}")
                    dates.append(on or "")
                check_rows.append([a["name"], p, "@" + h, PROFILE_URL.get(p, "").format(h=h) or None,
                                   a["followers"].get(p), web, (round(web / a["followers"][p] - 1, 2)
                                   if (web and a["followers"].get(p)) else None), res or "not checked", src, on])
        # Gemini username check: fill platforms OCR could not read, note what Gemini confirmed
        g_fill, g_note = {}, []
        mains = {h.lower() for hs in a["platforms"].values() for h in hs if h}
        for b in bs:
            for (gi, gimg), accs in gacc.items():
                if gi != b["isbn"]:
                    continue
                for x in accs:
                    p = G_PLATFORM.get(x["platform"])
                    if x["owner"] not in ("author", "co_author") or not p or not x["username"]:
                        continue
                    if not any(h for h in a["platforms"].get(p, set()) if h) and p not in g_fill:
                        g_fill[p] = (x["username"], x.get("followers"))
                        g_note.append(f"{p} @{x['username']} added")
                    elif x["username"].lower() in mains:
                        g_note.append(f"{p} @{x['username']} confirmed")
        # open cases
        cases = cases_by.get(key, [])
        for c in cases:
            r, b = c["r"], books[c["r"]["isbn"]]
            h, p = r["handle"], r["platform"] or ""
            res, web, on, _src = web_check(a, p, h) if h and p in PLATFORMS else (None, None, None, None)
            g_ans, g_status = _gemini_status(c, gacc.get((r["isbn"], r["img"])))
            open_rows.append([c["why"], a["name"], p or "not stated", ("@" + h) if h else None, g_status,
                              OPEN_REASONS[c["why"]], r["followers"] if r["followers"] is not None else
                              (a["followers"].get(p) if p in WITH_FOLLOWERS else None), g_ans, r["section"],
                              c["title"], b["asin"], b["isbn"], (r["text"] or "")[:300] or None, c["seen"],
                              PROFILE_URL.get(p, "").format(h=h) if (h and p in PROFILE_URL) else None,
                              f"{res} ({on})" if res else None, img_rel(r["path"])])
        verified = "; ".join(status) or ("not checked" if mains else "")
        row = [a["name"], len(bs), ", ".join(plat_list(a)), len(plat_list(a)) or None, verified,
               max(dates) if dates else None]
        for p in PLATFORMS:
            hs = sorted(h for h in a["platforms"].get(p, set()) if h)
            if not hs and p in g_fill:
                hs = [g_fill[p][0]]
            row.append(" / ".join(("@" + h) if not h.startswith("@") else h for h in hs))
            if p in WITH_FOLLOWERS:
                f = a["followers"].get(p)
                row.append(f if f is not None else (g_fill.get(p, (None, None))[1]))
        row += [a["total"], "; ".join(sorted(a["extra"].get("Podcast", []))),
                "; ".join(sorted(a["extra"].get("Blog", []))),
                "; ".join(dict.fromkeys(g_note)) or None,
                sum(1 for c in cases if _gemini_status(c, gacc.get((c["r"]["isbn"], c["r"]["img"])))[1]
                    != "answered by Gemini") or None,
                ", ".join(sorted({x["publisher"] for x in bs if x["publisher"]})), ", ".join(sorted(a["src"]))]
        author_rows.append(row)
    order = list(OPEN_REASONS)
    open_rows.sort(key=lambda r: (r[4] == "answered by Gemini", order.index(r[0]), fold(r[1])))
    open_rows = [r[1:] for r in open_rows]
    author_header = ["Author", "Books in our lists", "Platforms shown", "Number of platforms", "Verified (web check)",
                     "Last checked on"]
    for p in PLATFORMS:
        author_header.append(f"{p} username")
        if p in WITH_FOLLOWERS:
            author_header.append(f"{p} {'subscribers' if p == 'YouTube' else 'followers'}")
    author_header += ["Total followers (only a total given)", "Podcast (section shown)", "Blog (section shown)",
                      "Read by Gemini (username check)", "Open username cases (tab Open_Usernames)", "Publisher(s)",
                      "Source images"]
    open_header = ["Author", "Platform", "Username", "Status", "Why open", "Followers (publisher)", "Gemini answer",
                   "Section on VLB-TIX", "Book", "ASIN", "EAN", "Text around it (OCR)", "Seen in images",
                   "Profile link", "Web check", "Image file"]
    book_header = ["Author", "Title", "ASIN", "EAN", "Publisher", "Release date", "In book lists", "VLB-TIX status",
                   "Images saved", "Books by this author"]
    n_auth = len([k for k in authors if not k.startswith("~")])
    n_missing = len([k for k in authors if k.startswith("~")])
    real = [a for k, a in authors.items() if not k.startswith("~")]
    n_social = len([a for a in real if a["platforms"]])
    n_user = len([a for a in real if any(h for hs in a["platforms"].values() for h in hs if h)])
    counts = {p: sum(1 for a in real if p in a["platforms"]) for p in PLATFORMS}
    n_img = sum(b["images"] for b in books.values())
    n_ocr = sum(b["ocr"] for b in books.values())
    why_counts = {w: sum(1 for r in open_rows if r[4] == OPEN_REASONS[w]) for w in OPEN_REASONS}
    status_counts = {st: sum(1 for r in open_rows if r[3] == st) for st in
                     ("open", "answered by Gemini", "Gemini: still unclear", "Gemini: nothing found")}
    stamp = now()[:10]
    readme = [
        ["Author overview from VLB-TIX data", f"Created {stamp} by `python -m bild_service author-report` ({REPORT_VERSION}). "
         "Re-run it to refresh; it never changes the database."],
        ["Coverage", f"{len(books)} books, {n_auth} authors, {n_missing} books without an author name in our data. "
         f"{n_img} saved images, {n_ocr} read by OCR ({n_ocr / max(n_img, 1):.0%})."],
        ["Tab Authors", f"One row per author. {n_social} authors show at least one platform, {n_user} with a readable "
         "username. " + ", ".join(f"{p}: {n}" for p, n in counts.items() if n) + ". Usernames are read from the "
         "publisher's profile screenshots or section names; follower counts are the publisher's numbers (date of "
         "the screenshot unknown). Empty = no information in our data (not 'no account', not 0)."],
        ["Tab Author_Books", "Every book in our lists with its author, sorted by author and release date. Titles from "
         "the database or book lists (" + (", ".join(list_names) or "none") + "); '[SKU] ...' = only the "
         "weekly-report SKU was available."],
        ["Tab Open_Usernames", f"{len(open_rows)} cases that need a person's check, with everything we know: "
         + "; ".join(f"{OPEN_REASONS[w].split(' - ')[0]}: {n}" for w, n in why_counts.items() if n) +
         ". Status: " + ", ".join(f"{k}: {v}" for k, v in status_counts.items() if v) +
         ". 'Image file' opens the picture (when this file stays in the outputs folder)."],
        ["Gemini username check", "`python -m bild_service gemini-usernames` sends only the images behind open cases "
         "and asks which accounts are shown, on which platform and whose (from the text, never from a face). "
         "Usernames it reads for the author fill empty cells in Authors (listed in 'Read by Gemini')."],
        ["Verified / Last checked on", f"Results of checking usernames on the web ({WEB_CHECK_FILE}, {len(checks)} "
         "checks). Add checks there and re-run."],
        ["Not counted as the author's account", "Ad channels named on marketing sheets, guest appearances on other "
         "people's channels, cover illustrators, e-mail addresses, photo credits ('Foto: (c) Name') and the "
         "publisher's own accounts."],
        ["Security", "Contains licensed VLB-TIX content - approved team only. Cells starting with = + - @ are text."],
    ]
    sheets = [
        ("Authors", author_header, author_rows, {"maxw": {"Source images": 30, "Publisher(s)": 30}}),
        ("Author_Books", book_header, book_rows, {"maxw": {"Title": 60}}),
        ("Open_Usernames", open_header, open_rows,
         {"links": {"Profile link": lambda r: r[13], "Image file": lambda r: r[15] or None}, "freeze": "D2",
          "maxw": {"Why open": 55, "Text around it (OCR)": 60, "Book": 40, "Section on VLB-TIX": 35,
                   "Gemini answer": 60}}),
    ]
    if all_tabs:
        order_amb = {"handle_unclear": 0, "bestseller_reference": 1, "social_paid_or_own": 2, "media_tie_in": 3,
                     "comparison_title": 4, "priority_label_unclear": 5, "possible_misread": 6}
        sheets += [
            ("Web_Check", ["Author", "Platform", "Username", "Profile link", "Followers (publisher)",
                           "Followers (web)", "Difference", "Result", "Web source", "Checked on"], check_rows,
             {"links": {"Profile link": lambda r: r[3], "Web source": lambda r: r[8]}, "pct": ["Difference"]}),
            ("Ambiguous_Lines", ["Category", "Question to decide", "Line", "Lines before", "Lines after",
                                 "OCR confidence", "ASIN", "EAN", "Author", "Title", "Image", "Section", "Image file"],
             [[x["category"], x["question"], x["line"], x["before"], x["after"], x["score"], x["asin"], x["isbn"],
               x["author"], x["title"], x["image"], x["section"], img_rel(x["path"])]
              for x in sorted(amb, key=lambda x: (order_amb.get(x["category"], 9), fold(x["author"])))],
             {"links": {"Image file": lambda r: r[-1] or None}, "freeze": "C2"}),
        ]
    out = settings.path(settings.outputs_dir) / f"authors_social_{stamp}.xlsx"
    written = _write(out, readme, sheets, readme_title="Notes", readme_last=True)
    log.info("Autor*innen-Bericht: %d Autor*innen (%d mit Plattformen, %d mit Nutzernamen), %d Bücher, %d offene Fälle -> %s",
             n_auth, n_social, n_user, len(book_rows), len(open_rows), written)
    return {"file": str(written), "authors": n_auth, "authors_with_platform": n_social,
            "authors_with_username": n_user, "author_book_rows": len(book_rows), "open_username_cases": len(open_rows),
            "open_by_reason": {w: n for w, n in why_counts.items() if n}, "open_by_status": status_counts,
            "platform_counts": counts,
            "web_checks": len(checks)}

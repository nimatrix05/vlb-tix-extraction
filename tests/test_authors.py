"""Author report: platforms/usernames/followers from section names, profile screenshots and logo labels; photo
credits, e-mails and publisher accounts are not usernames; ambiguous lines; Excel output. No network."""
from __future__ import annotations

import json
import shutil

import openpyxl
import pytest

from conftest import ROOT, write
from bild_service.books import import_books
from bild_service.evidence import authors as au
from bild_service.isbn import make_isbn13
from test_evidence import add_image

B1, B2, B3 = make_isbn13("978399992000"), make_isbn13("978399992001"), make_isbn13("978399992002")


def ocr(conn, sha, lines, score=0.95):
    blocks = [{"text": t, "score": score, "box": [10, 10 + 30 * i, 300, 35 + 30 * i]} for i, t in enumerate(lines)]
    conn.execute("INSERT INTO ocr_results(sha256, engine, engine_version, params_version, status, full_text, "
                 "blocks_json, mean_score, word_count, duration_ms, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                 (sha, "fake", "fake 1", "ocr-v1", "completed", "\n".join(lines), json.dumps(blocks), score,
                  len(" ".join(lines).split()), 1, "2026-11-27"))


@pytest.fixture
def rep(project, tmp_path):
    s, conn = project
    shutil.copytree(ROOT / "config", s.root / "config", dirs_exist_ok=True)
    import_books(conn, write(tmp_path / "b.csv", "isbn13,asin,title,author,publisher,publication_date\n"
                             f"{B1},3999920006,Titel A,\"Muster, Mia\",Knaur Verlag,2026-04-01\n"
                             f"{B2},399992001X,,\"Beispiel, Ben\",dtv Verlag,2026-05-01\n"
                             f"{B3},3999920022,Titel C,,Kosmos Verlag,2026-06-01\n"))
    for isbn in (B1, B2):
        conn.execute("INSERT INTO vlbtix_lookups(isbn13, status, product_page, images_saved, checked_at) "
                     "VALUES (?, 'found', 'https://www.vlbtix.de/app/products/x', 1, '2026-11-26')", (isbn,))
    _, sha = add_image(conn, s, B1, "img_005", "Instagram: über 725.000 Follower*innen", (10, 20, 30))
    ocr(conn, sha, ["miamuster", "Folgen", "Nachricht senden", "43 Beiträge", "725.000 Follower", "198 Gefolgt",
                    "Mia Muster", "Buchaccount @mia_liest"])
    _, sha = add_image(conn, s, B1, "img_006", "TikTok 1,1 Mio. Follower*innen", (11, 20, 30))
    ocr(conn, sha, ["Mia Muster", "Folgen", "1.1M Follower*innen", "9M Likes"])          # display name only
    _, sha = add_image(conn, s, B1, "img_007", "YouTube 20.800 Abonnent*innen", (12, 20, 30))
    ocr(conn, sha, ["Mia Muster", "@MiaMusterTV · 20.800 Abonnenten · 43 Videos"])
    _, sha = add_image(conn, s, B1, "img_001", "Bühne: Herbst", (13, 20, 30))
    ocr(conn, sha, ["Foto: @ Paula Winkler", "kontakt@miamuster.de", "Die SPIEGEL Bestseller", "Platz 1",
                    "Social Media", "Für Fans von Sally Rooney", "@dtv", "Jetzt auf NETFLIX", "SPIESEL",
                    "=HYPERLINK(\"http://x\")", "@fremder_account"])
    _, sha = add_image(conn, s, B2, "img_003", "Follower:innen Social Media", (14, 20, 30))      # logo only
    add_image(conn, s, B2, "img_005", "Youtube.com/@ben331", (16, 20, 30))                  # no OCR, no count
    _, sha2 = add_image(conn, s, B2, "img_004", "Marketing", (15, 20, 30))
    ocr(conn, sha2, ["Begleitung auf den Plattformen der Verlagsgruppe:", "Social Media", "Website/Newsletter",
                     "Social Media Ads (Facebook und Instagram)", "Bestseller-Autor"])
    (s.root / "config" / "social_logo_labels.yaml").write_text(
        f"images:\n  {sha}:\n    platforms: [LinkedIn]\n", encoding="utf-8")
    return s, conn


def test_parse_followers():
    assert au.parse_followers("Instagram: über 725.000 Follower*innen") == 725000
    assert au.parse_followers("TikTok 532.4K Follower*innen") == 532400
    assert au.parse_followers("1,1 Mio. Follower") == 1100000
    assert au.parse_followers("Instagram: 43,3 Tausend Follower*innen") == 43300
    assert au.parse_followers("Follower*innen Instagram: mehr als 59.000 [Stand Jan. 2025]") == 59000
    assert au.parse_followers("TikTok 1.2M Followers, 3M Likes") == 1200000
    assert au.parse_followers("26 TEX Follower Instagram") is None          # too unsure
    assert au.parse_followers("Instagram") is None


def test_handles_and_followers(rep):
    s, conn = rep
    d = au.collect(conn, s)
    mia = d["authors"][au.fold("Muster, Mia")]
    assert mia["platforms"]["Instagram"] == {"miamuster"}
    assert mia["platforms"]["TikTok"] == {""}                # display name is not taken as username
    assert mia["platforms"]["YouTube"] == {"MiaMusterTV"}
    assert mia["followers"] == {"Instagram": 725000, "TikTok": 1100000, "YouTube": 20800}
    other = set(mia["other"])
    assert {"mia_liest", "fremder_account"} <= other
    assert not other & {"Paula", "miamuster.de", "dtv"}       # photo credit, e-mail, publisher account
    ben = d["authors"][au.fold("Beispiel, Ben")]
    assert set(ben["platforms"]) == {"LinkedIn", "YouTube"}  # logo label + section link
    assert ben["platforms"]["YouTube"] == {"ben331"} and "YouTube" not in ben["followers"]   # 331 is not a count
    assert d["books"][B3]["author"] == ""                    # unknown stays empty, nothing invented


def test_ambiguous_lines(rep):
    s, conn = rep
    cats = {}
    for x in au.collect(conn, s)["ambiguous"]:
        cats.setdefault(x["category"], []).append(x["line"])
    assert cats["bestseller_reference"] == ["Die SPIEGEL Bestseller"]   # 'Bestseller-Autor' is clear
    assert cats["social_paid_or_own"] == ["Social Media"]              # group box and 'Ads' lines are clear
    assert cats["media_tie_in"] == ["Jetzt auf NETFLIX"]
    assert cats["comparison_title"] == ["Für Fans von Sally Rooney"]
    assert cats["possible_misread"] == ["SPIESEL"]
    assert cats["handle_unclear"] == ["@fremder_account"]


def test_report_file(rep):
    s, conn = rep
    res = au.author_report(conn, s)
    wb = openpyxl.load_workbook(res["file"])
    assert wb.sheetnames == ["Authors", "Author_Books", "Open_Usernames", "Notes"]
    ws = wb["Authors"]
    hdr = [c.value for c in ws[1]]
    rec = dict(zip(hdr, next(r for r in ws.iter_rows(min_row=2, values_only=True) if r[0] == "Muster, Mia")))
    assert rec["Instagram username"] == "@miamuster" and rec["Instagram followers"] == 725000
    assert rec["TikTok username"] is None and rec["TikTok followers"] == 1100000
    assert rec["Facebook followers"] is None                  # no information -> empty
    books = [dict(zip([c.value for c in wb["Author_Books"][1]], r))
             for r in wb["Author_Books"].iter_rows(min_row=2, values_only=True)]
    assert {b["EAN"] for b in books} == {B1, B2, B3} and next(b for b in books if b["EAN"] == B1)["Author"] == "Muster, Mia"
    opn = [dict(zip([c.value for c in wb["Open_Usernames"][1]], r))
           for r in wb["Open_Usernames"].iter_rows(min_row=2, values_only=True)]
    why = {(o["Username"], o["Why open"].split(" - ")[0].split(",")[0]) for o in opn}
    assert ("@fremder_account", "Account on a banner/cover/marketing sheet") in why
    assert ("@mia_liest", "Another account named in the profile text (book") in why
    assert any(o["Platform"] == "TikTok" and o["Username"] is None and o["Followers (publisher)"] == 1100000
               for o in opn)                                   # platform shown, no username readable
    assert not any(o["Username"] in ("@miamuster", "@MiaMusterTV") for o in opn)   # clear cases stay out
    assert res["authors_with_platform"] == 2
    cells = [c for c in wb["Open_Usernames"]["J"] if isinstance(c.value, str) and c.value.startswith("=")]
    assert all(c.data_type == "s" for c in cells)
    old = openpyxl.load_workbook(au.author_report(conn, s, all_tabs=True)["file"])
    assert old.sheetnames == ["Authors", "Author_Books", "Open_Usernames", "Web_Check", "Ambiguous_Lines", "Notes"]


def test_web_checks(rep):
    s, conn = rep
    write(s.root / "data" / "social_web_checks.csv",
          "author;platform;username;web_followers;result;source_url;source_date;checked_on;note\n"
          "Muster, Mia;Instagram;miamuster;700000;verified;https://example.org/a;2026-02;2026-11-27;tracker\n"
          "Muster, Mia;YouTube;@MiaMusterTV;2000;verified;https://example.org/b;;2026-11-27;\n"
          "Muster, Mia;Instagram;miamuster;1;verified;https://example.org/old;;2026-01-01;older check\n")
    assert au.check_result(725000, 700000, au.VERIFIED) == au.VERIFIED
    assert au.check_result(20800, 2000, au.VERIFIED) == au.DIFFER
    res = au.author_report(conn, s, all_tabs=True)
    wb = openpyxl.load_workbook(res["file"])
    ws = wb["Authors"]
    hdr = [c.value for c in ws[1]]
    rec = dict(zip(hdr, next(r for r in ws.iter_rows(min_row=2, values_only=True) if r[0] == "Muster, Mia")))
    assert rec["Verified (web check)"] == "Instagram: verified; YouTube: username verified, followers differ"
    assert rec["Last checked on"] == "2026-11-27"
    rows = [dict(zip([c.value for c in wb["Web_Check"][1]], r)) for r in wb["Web_Check"].iter_rows(min_row=2,
                                                                                               values_only=True)]
    ig = next(r for r in rows if r["Username"] == "@miamuster")
    assert ig["Followers (web)"] == 700000 and ig["Profile link"] == "https://www.instagram.com/miamuster/"
    ben = next(r for r in rows if r["Username"] == "@ben331")
    assert ben["Result"] == "not checked" and ben["Followers (publisher)"] is None


def test_gemini_username_followup(rep):
    pytest.importorskip("google.genai")
    from types import SimpleNamespace
    from bild_service.evidence import gemini_accounts as ga
    s, conn = rep
    s.gemini_enabled, s.gemini_permission_reference, s.gemini_min_interval_s = True, "IT/legal test", 0

    class G:
        def __init__(self):
            self.models, self.prompts = self, []

        def generate_content(self, model, contents, config):
            prompt = contents[0].parts[0].text
            self.prompts.append(prompt)
            accs = []
            if "fremder_account" in prompt:
                accs = [{"username": "fremder_account", "platform": "instagram", "owner": "illustrator",
                         "owner_name": "Ina Bild", "followers": None, "evidence_text": "Illustration: @fremder_account"}]
            if "TikTok is shown" in prompt:
                accs = [{"username": "mia.tok", "platform": "tiktok", "owner": "author", "owner_name": "Mia Muster",
                         "followers": 1100000, "evidence_text": "mia.tok Mia Muster"}]
            return SimpleNamespace(text=json.dumps({"unreadable": False, "accounts": accs}),
                                   usage_metadata=SimpleNamespace(prompt_token_count=1500, candidates_token_count=120))

    sel = ga.select_images(conn, s)
    assert {i["image_id"] for i in sel} >= {"img_001", "img_006"}      # banner with @fremder_account, TikTok w/o name
    assert ga.run_username_check(conn, s, "u1", client=G(), dry_run=True)["sent"] == 0
    r = ga.run_username_check(conn, s, "u1", client=G(), confirmed=True, sleep=lambda x: None)
    assert r["sent"] == len(sel) and r["accounts_found"] == 2
    assert ga.select_images(conn, s) == []                             # answered once
    wb = openpyxl.load_workbook(au.author_report(conn, s)["file"])
    ws = wb["Authors"]
    hdr = [c.value for c in ws[1]]
    rec = dict(zip(hdr, next(r for r in ws.iter_rows(min_row=2, values_only=True) if r[0] == "Muster, Mia")))
    assert rec["TikTok username"] == "@mia.tok" and "TikTok @mia.tok added" in rec["Read by Gemini (username check)"]
    opn = [dict(zip([c.value for c in wb["Open_Usernames"][1]], r))
           for r in wb["Open_Usernames"].iter_rows(min_row=2, values_only=True)]
    banner = next(o for o in opn if o["Username"] == "@fremder_account")
    assert banner["Status"] == "answered by Gemini" and "illustrator (Ina Bild)" in banner["Gemini answer"]

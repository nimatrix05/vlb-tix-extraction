"""send-db: the image workflow writes to the central MariaDB only through the DB service (BAI).
Offline: a fake DB service behind httpx.MockTransport follows the integration guide (uploads, envelope, replay, 409,
quarantine, status polling). No network, no real key, no licensed image."""
from __future__ import annotations

import hashlib
import json
import logging
import re
import uuid
from email.parser import BytesParser
from email.policy import HTTP

import httpx
import pytest

from bild_service.cli import build_parser
from bild_service.evidence import db_service as dbs
from bild_service.evidence import katalog_export as kx
from test_evidence import B1, B2, B3, ev  # noqa: F401  (ev is a fixture)
from test_katalog_export import kproj  # noqa: F401  (kproj is a fixture)

KEY = "bai_test_" + "k" * 30
ENVELOPE_FIELDS = {"schema_version", "workflow", "payload_version", "run_id", "idempotency_key", "produced_at",
                   "entity", "payload"}


class FakeService:
    """What the guide promises, as far as the workflow can see it."""

    def __init__(self, key=KEY, final="IMPORTED", polls=1):
        self.key, self.final, self.polls = key, final, polls
        self.files: dict[str, bytes] = {}
        self.by_key: dict[str, tuple[str, str]] = {}          # idempotency_key -> (body hash, submission_id)
        self.subs: dict[str, dict] = {}
        self.calls: list[tuple[str, str]] = []
        self.envelopes: list[dict] = []
        self.fail: dict[tuple[str, str], list] = {}           # (method, path prefix) -> list of failures to play
        self.quarantine = False
        self.uploads_at_delivery: list[set[str]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        request.read()
        path, m = request.url.path, request.method
        self.calls.append((m, path))
        if request.headers.get("x-api-key") != self.key:
            return httpx.Response(401, json={"error": {"code": "UNAUTHORIZED", "message": "missing or wrong key"}})
        for (fm, prefix), plays in self.fail.items():
            if fm == m and path.startswith(prefix) and plays:
                play = plays.pop(0)
                if play == "timeout":
                    raise httpx.ReadTimeout("timed out", request=request)
                if play == "store_then_timeout":
                    self._ingest(request)
                    raise httpx.ReadTimeout("timed out", request=request)
                return httpx.Response(play, json={"error": "busy"})
        if m == "GET" and path == "/api/v1/ingestions":
            return httpx.Response(200, json={"items": [], "limit": int(request.url.params.get("limit", 50))})
        if m == "POST" and path == "/api/v1/files":
            return self._upload(request)
        if m == "POST" and path == "/api/v1/ingestions":
            return self._ingest(request)
        if m == "GET" and path.startswith("/api/v1/ingestions/"):
            info = self.subs.get(path.rsplit("/", 1)[1])
            if info is None:
                return httpx.Response(404, json={"error": "unknown"})
            info["polled"] += 1
            if info["status"] in dbs.OPEN and info["polled"] >= self.polls:
                info["status"] = self.final
                info["processing_summary"] = {"units_imported": 1, "counts": {"books_created": 1},
                                              "units_deferred": int(self.final == "PARTIAL"),
                                              "deferred_items": [{"code": "AUTHOR_FIELD_AMBIGUOUS"}]
                                              if self.final == "PARTIAL" else [], "notes": []}
            elif info["status"] in dbs.OPEN:
                info["status"] = "PROCESSING"
            return httpx.Response(200, json={k: v for k, v in info.items() if k != "polled"})
        return httpx.Response(404, json={"error": "no route"})

    def _upload(self, request):
        msg = BytesParser(policy=HTTP).parsebytes(b"Content-Type: " + request.headers["content-type"].encode()
                                                  + b"\r\n\r\n" + request.content)
        form = {p.get_param("name", header="content-disposition"): p.get_payload(decode=True) for p in msg.iter_parts()}
        data = form["file"]
        sha = hashlib.sha256(data).hexdigest()
        if form["category"] != b"image" or form.get("archive_allowed") != b"true":
            return httpx.Response(422, json={"error": "images need archive_allowed=true"})
        if form.get("sha256") and form["sha256"].decode() != sha:
            return httpx.Response(422, json={"error": "sha256 differs"})
        known = sha in self.files
        self.files[sha] = data
        return httpx.Response(200 if known else 201, json={
            "storage_uri": f"bai-storage://images/sha256/{sha[:2]}/{sha[2:4]}/{sha}", "sha256": sha,
            "size_bytes": len(data), "file_format": "png", "deduplicated": known})

    def _ingest(self, request):
        if request.headers.get("content-type") != "application/json":
            return httpx.Response(415, json={"error": "not json"})
        env = json.loads(request.content)
        if set(env) - ENVELOPE_FIELDS:
            return httpx.Response(422, json={"error": f"unknown fields {sorted(set(env) - ENVELOPE_FIELDS)}"})
        if env["workflow"] != "bild_extraktion":
            return httpx.Response(403, json={"error": "workflow does not match the key"})
        assert re.fullmatch(r"[A-Za-z0-9._:/-]{1,191}", env["idempotency_key"])
        h = hashlib.sha256(request.content).hexdigest()
        k = env["idempotency_key"]
        if k in self.by_key:
            if self.by_key[k][0] != h:
                return httpx.Response(409, json={"error": {"code": "IDEMPOTENCY_CONFLICT"}})
            sid = self.by_key[k][1]
            return httpx.Response(200, json={"submission_id": sid, "status": self.subs[sid]["status"], "replay": True})
        sid = str(uuid.uuid4())
        self.by_key[k] = (h, sid)
        self.envelopes.append(env)
        self.uploads_at_delivery.append(set(self.files))
        status = "QUARANTINED" if self.quarantine else "RECEIVED"
        self.subs[sid] = {"submission_id": sid, "status": status, "polled": 0,
                          **({"validation_errors": [{"code": "DUPLICATE_SOURCE_KEY"}]} if self.quarantine else {})}
        return httpx.Response(202, json={"submission_id": sid, "status": status, "status_url": f"/api/v1/ingestions/{sid}",
                                         **({"validation_errors": self.subs[sid]["validation_errors"]}
                                            if self.quarantine else {})})

    def count(self, m, path):
        return sum(1 for c in self.calls if c == (m, path))


@pytest.fixture
def dproj(kproj, monkeypatch):  # noqa: F811
    s, conn = kproj
    for v in ("BAI_URL", "BAI_ALLOW_HTTP", "BILD_CONTAINER"):
        monkeypatch.delenv(v, raising=False)
    monkeypatch.setenv(dbs.KEY_ENV, KEY)
    # B1 img_001 and B3 img_001 are the same file: both released; the other images stay "basis: test approval"
    conn.execute("UPDATE images SET rights_note=REPLACE(rights_note, 'basis: test approval', 'basis: approved') "
                 "WHERE image_id='img_001' AND isbn13 IN (?, ?)", (B1, B3))
    conn.commit()
    return s, conn


def send(s, conn, svc, **kw):
    return dbs.send_books(conn, s, transport=httpx.MockTransport(svc), sleep=lambda _: None, **kw)


def entries(payload):
    return [(src, f, e) for src in payload["sources"] for f in src["findings"] for e in f["found_by"]]


# ------------------------------------------------------------------------------------------------ the delivery
def test_delivery_puts_back_what_the_service_reads_per_entry_and_changes_no_value(dproj, tmp_path):
    s, conn = dproj
    kx.export_katalog(conn, s, isbns=[B1], out_dir=str(tmp_path / "k"), archive=False)
    doc = json.loads((tmp_path / "k" / "produkte" / f"{B1}.json").read_text(encoding="utf-8"))
    p = dbs.to_delivery(doc)
    assert "export" not in p and "schema_version" not in p and p["product"]["ean"] == p["product"]["isbn13"] == B1
    assert dbs.precheck(p) == ([], [])
    rows = {r["obs_key"]: r for r in kx.restore_observations(doc)}
    es = entries(p)
    assert es and len(es) == len(rows)
    for src, f, e in es:
        r = rows[e["obs_key"]]
        assert e["collected_at"] == r["collected_at"] and e["collected_at"]          # every entry has its time
        assert e.get("evidence") == r["evidence"] and e.get("value", f["value"]) == r["value"]
        assert e["evidence_type"] in ("visible_text", "structured_field", "visual_observation")
        if src["source_type"] == "vlbtix_image":
            assert e["collected_at"] == src["downloaded_at"]
    images = [src for src in p["sources"] if src["source_type"] == "vlbtix_image" and "sha256" in src]
    assert images
    for src in images:
        assert "storage_ref" not in src and "archive_status" not in src             # local archive fields gone
        assert src["archive_allowed"] is ("basis: approved" in src["rights_note"])
        for o in src.get("ocr", []):
            assert o["full_text"] == "\n".join(b["text"] for b in o.get("blocks", [])) and "word_count" in o
    assert sum(src["archive_allowed"] for src in images) == 1
    assert doc["product"].get("ean") is None                                          # the export file is untouched


def test_precheck_finds_what_the_service_would_quarantine():
    p = {"product": {"isbn13": B1}, "captures": [{"capture_id": 1}, {"capture_id": 1}],
         "sources": [{"source_key": "a", "source_type": "vlbtix_image", "captures": [7], "findings": [{"value": 1}]},
                     {"source_key": "a", "source_type": "vlbtix_image", "downloaded_at": "2026-11-18T10:00:00"}]}
    errors, warnings = dbs.precheck(p)
    assert any("source_key" in e for e in errors) and any("capture_id" in e for e in errors)
    assert any("attribute" in e for e in errors)
    assert any("unbekannte Besuche" in w for w in warnings) and any("ohne Zeitzone" in w for w in warnings)


# ------------------------------------------------------------------------------------------------ sending
def test_released_images_first_then_one_delivery_per_book_then_the_import_result(dproj, caplog):
    s, conn = dproj
    svc = FakeService(polls=2)
    caplog.set_level(logging.DEBUG)
    res = send(s, conn, svc, isbns=[B1, B3], run_id="sd-20261209-101500-abc123")
    assert res["counts"] == {"IMPORTED": 2} and res["books"] == 2
    released_sha = conn.execute("SELECT sha256 FROM images WHERE isbn13=? AND image_id='img_001'", (B1,)).fetchone()[0]
    assert set(svc.files) == {released_sha}                                       # only the released picture
    assert svc.count("POST", "/api/v1/files") == 1                               # shared by B1 and B3: once
    assert all(released_sha in seen for seen in svc.uploads_at_delivery)         # uploaded BEFORE each delivery
    assert res["images"]["uploaded"] == 1 and res["images"]["already_stored"] == 1
    assert res["images"]["not_released"] == 2                                     # B1 img_002, img_003
    for env in svc.envelopes:
        isbn = env["payload"]["product"]["isbn13"]
        assert set(env) == ENVELOPE_FIELDS and env["schema_version"] == "1.0" and env["workflow"] == "bild_extraktion"
        assert env["payload_version"] == "katalogprodukt-v2" and env["entity"] == {"entity_type": "book", "isbn13": isbn}
        assert env["idempotency_key"] == f"bild_sd-20261209-101500-abc123_{isbn}"
        assert re.search(r"[+-]\d\d:\d\d$|Z$", env["produced_at"])
        img = [x for x in env["payload"]["sources"] if x.get("sha256") == released_sha]
        assert img and img[0]["archive_status"] == "archived" and img[0]["archive_allowed"] is True
        others = [x for x in env["payload"]["sources"] if x.get("sha256") not in (None, released_sha)]
        assert all(x["archive_allowed"] is False and "archive_status" not in x for x in others)
    log = conn.execute("SELECT isbn13, status, submission_id, summary_json, images_uploaded FROM db_service_deliveries "
                       "ORDER BY delivery_id").fetchall()
    assert [(r[0], r[1]) for r in log] == [(B1, "IMPORTED"), (B3, "IMPORTED")]
    assert all(r[2] and json.loads(r[3])["units_imported"] == 1 for r in log)
    # the key is nowhere: result, report, saved files, log output
    report = (s.path(s.outputs_dir) / "db_service" / "sd-20261209-101500-abc123" / "report.json").read_text("utf-8")
    assert KEY not in json.dumps(res, default=str) and KEY not in report and KEY not in caplog.text
    assert "IMPORTED" in res["summary_text"] and "1 hochgeladen" in res["summary_text"]


def test_unchanged_books_are_skipped_force_sends_again_and_a_timeout_resend_is_a_replay(dproj):
    s, conn = dproj
    svc = FakeService()
    assert send(s, conn, svc, isbns=[B1])["counts"] == {"IMPORTED": 1}
    again = send(s, conn, svc, isbns=[B1])
    assert again["counts"] == {"UNCHANGED": 1} and len(svc.envelopes) == 1          # nothing sent twice
    assert send(s, conn, svc, isbns=[B1], images=False)["counts"] == {"IMPORTED": 1}  # other data: sent
    # the service stored the delivery but the answer was lost: the same JSON is sent again -> replay, not twice
    svc.fail[("POST", "/api/v1/ingestions")] = ["store_then_timeout"]
    r = send(s, conn, svc, isbns=[B1], force=True)
    assert r["counts"] == {"IMPORTED": 1} and r["results"][0]["replay"] is True
    assert len(svc.envelopes) == 3 and svc.count("POST", "/api/v1/ingestions") == 4


def test_partial_quarantined_conflict_and_open_deliveries(dproj):
    s, conn = dproj
    svc = FakeService(final="PARTIAL")
    r = send(s, conn, svc, isbns=[B1])["results"][0]
    assert r["status"] == "PARTIAL" and r["processing_summary"]["deferred_items"][0]["code"] == "AUTHOR_FIELD_AMBIGUOUS"
    svc2 = FakeService()
    svc2.quarantine = True
    r = send(s, conn, svc2, isbns=[B2])["results"][0]
    assert r["status"] == "QUARANTINED" and r["errors"][0]["code"] == "DUPLICATE_SOURCE_KEY"
    svc2.quarantine = False
    assert send(s, conn, svc2, isbns=[B2])["counts"] == {"IMPORTED": 1}            # quarantined: not skipped
    # same idempotency key, different content -> 409
    svc3 = FakeService()
    send(s, conn, svc3, isbns=[B3], run_id="sd-fixed", images=False)
    r = send(s, conn, svc3, isbns=[B3], run_id="sd-fixed", force=True)["results"][0]
    assert r["status"] == "CONFLICT" and r["http_status"] == 409
    # without waiting: RECEIVED, later --check-open asks for the result
    svc4 = FakeService(polls=1)
    conn.execute("DELETE FROM db_service_deliveries")
    r = send(s, conn, svc4, isbns=[B1, B2], wait=False)
    assert r["counts"] == {"RECEIVED": 2} and "check-open" in r["summary_text"]
    chk = dbs.refresh_open(conn, s, transport=httpx.MockTransport(svc4), sleep=lambda _: None)
    assert chk["counts"] == {"IMPORTED": 2}
    assert {x[0] for x in conn.execute("SELECT status FROM db_service_deliveries")} == {"IMPORTED"}


def test_upload_problems_stay_visible_and_a_silent_service_stops_the_book(dproj):
    s, conn = dproj
    svc = FakeService()
    img = conn.execute("SELECT local_path FROM images WHERE isbn13=? AND image_id='img_001'", (B1,)).fetchone()[0]
    path = s.path(s.images_dir) / img
    path.write_bytes(path.read_bytes() + b"changed")                             # file no longer matches its hash
    r = send(s, conn, svc, isbns=[B1])["results"][0]
    assert r["status"] == "IMPORTED" and r["images"]["problem"] == 1 and not svc.files
    src = [x for x in svc.envelopes[0]["payload"]["sources"] if x.get("image_id") == "img_001"][0]
    assert src["archive_status"] == "hash_mismatch"                             # the service marks it UNAVAILABLE
    b3 = conn.execute("SELECT local_path FROM images WHERE isbn13=? AND image_id='img_001'", (B3,)).fetchone()[0]
    (s.path(s.images_dir) / b3).unlink()
    r = send(s, conn, svc, isbns=[B3], force=True)["results"][0]
    assert r["status"] == "IMPORTED" and r["images"]["problems"][0]["problem"] == "missing"
    # the service keeps failing on uploads: the book is not delivered (order: images first), the run goes on
    svc2 = FakeService()
    svc2.fail[("POST", "/api/v1/files")] = [503] * 4
    other = s.path(s.images_dir) / img
    other.write_bytes(b"x")
    conn.execute("UPDATE images SET sha256=?, rights_note='basis: approved' WHERE isbn13=? AND image_id='img_002'",
                 (hashlib.sha256(b"x").hexdigest(), B1))
    conn.execute("UPDATE images SET local_path=? WHERE isbn13=? AND image_id='img_002'", (img, B1))
    conn.commit()
    res = send(s, conn, svc2, isbns=[B1, B2])
    assert [x["status"] for x in res["results"]] == ["ERROR", "IMPORTED"]
    assert "keine Antwort" in res["results"][0]["errors"][0]
    assert [e["payload"]["product"]["isbn13"] for e in svc2.envelopes] == [B2]
    assert send(s, conn, FakeService(), isbns=[B1])["counts"] == {"IMPORTED": 1}  # an ERROR is tried again


def test_wrong_or_missing_key_stops_before_anything_is_sent(dproj, monkeypatch):
    s, conn = dproj
    svc = FakeService(key="another-key")
    with pytest.raises(dbs.ServiceError, match="401"):
        send(s, conn, svc, isbns=[B1])
    assert svc.calls == [("GET", "/api/v1/ingestions")]                          # only the read check
    monkeypatch.delenv(dbs.KEY_ENV)
    with pytest.raises(dbs.ServiceError, match=dbs.KEY_ENV):
        send(s, conn, FakeService(), isbns=[B1])
    monkeypatch.setenv(dbs.KEY_ENV, "two words")
    with pytest.raises(dbs.ServiceError, match="Leerzeichen"):
        send(s, conn, FakeService(), isbns=[B1])

    def down(request):
        raise httpx.ConnectError("refused", request=request)
    monkeypatch.setenv(dbs.KEY_ENV, KEY)
    with pytest.raises(dbs.ServiceError, match="nicht erreichbar"):
        dbs.send_books(conn, s, isbns=[B1], transport=httpx.MockTransport(down), sleep=lambda _: None)


def test_address_rules(dproj, monkeypatch):
    s, conn = dproj
    assert dbs.service_url(s) == "http://127.0.0.1:8000"
    monkeypatch.setenv("BILD_CONTAINER", "1")
    assert dbs.service_url(s) == "http://host.docker.internal:8000"
    monkeypatch.setenv("BAI_URL", '"http://127.0.0.1:8010/"')
    assert dbs.service_url(s) == "http://127.0.0.1:8010"
    assert dbs.service_url(s, "https://bai.example.org") == "https://bai.example.org"
    for bad in ("http://bai-db-service:8000", "http://user:pw@127.0.0.1:8000", "http://127.0.0.1:8000?key=1", "ftp://x"):
        with pytest.raises(dbs.ServiceError):
            dbs.service_url(s, bad)
    monkeypatch.setenv("BAI_ALLOW_HTTP", "1")
    assert dbs.service_url(s, "http://bai-db-service:8000") == "http://bai-db-service:8000"


def test_dry_run_builds_and_checks_without_network_or_key(dproj, monkeypatch):
    s, conn = dproj
    monkeypatch.delenv(dbs.KEY_ENV)

    def no_network(request):
        raise AssertionError("dry run must not call the service")
    res = dbs.send_books(conn, s, all_books=True, dry_run=True, transport=httpx.MockTransport(no_network))
    assert res["counts"] == {"DRY_RUN": 3} and res["images"]["not_uploaded"] == 2
    files = sorted((s.path(s.outputs_dir) / "db_service" / res["run_id"] / "lieferungen").glob("*.json"))
    assert [f.stem for f in files] == sorted([B1, B2, B3])
    env = json.loads(files[0].read_text(encoding="utf-8"))
    assert set(env) == ENVELOPE_FIELDS and env["idempotency_key"] == f"bild_{res['run_id']}_{files[0].stem}"
    assert not conn.execute("SELECT COUNT(*) FROM db_service_deliveries").fetchone()[0]
    assert "Probelauf" in res["summary_text"]


def test_cli_parses_send_db():
    a = build_parser().parse_args(["send-db", "--isbn", B1, "--isbn", B2, "--no-images", "--no-wait", "--dry-run"])
    assert a.cmd == "send-db" and a.isbn == [B1, B2] and a.no_images and a.no_wait and a.dry_run and not a.force
    assert build_parser().parse_args(["send-db", "--check-open"]).check_open


def test_a_service_that_stops_answering_ends_the_run(dproj):
    s, conn = dproj
    svc = FakeService()
    svc.fail[("POST", "/api/v1/ingestions")] = [503] * 12
    with pytest.raises(dbs.ServiceError, match="3 Büchern hintereinander"):
        send(s, conn, svc, isbns=[B1, B2, B3], images=False)
    assert [r[0] for r in conn.execute("SELECT status FROM db_service_deliveries")] == ["ERROR"] * 3
    assert send(s, conn, FakeService(), isbns=[B1, B2, B3], images=False)["counts"] == {"IMPORTED": 3}

"""Tables of the evidence layer (created on top of the existing pipeline schema; safe to run repeatedly)."""
from __future__ import annotations

import sqlite3

EVIDENCE_SCHEMA = """
CREATE TABLE IF NOT EXISTS captures (
    capture_id    INTEGER PRIMARY KEY,
    isbn13        TEXT NOT NULL,
    captured_at   TEXT NOT NULL,              -- UTC time of the visit
    capture_date  TEXT NOT NULL,              -- YYYY-MM-DD, the DATE of the NOVI export
    product_page  TEXT,
    sections_json TEXT,                       -- page sections seen during the visit
    method        TEXT NOT NULL,              -- vlbtix_visit | backfill_from_lookup
    UNIQUE (isbn13, captured_at)
);
CREATE TABLE IF NOT EXISTS capture_images (
    capture_id INTEGER NOT NULL REFERENCES captures(capture_id),
    isbn13     TEXT NOT NULL,
    image_id   TEXT NOT NULL,
    sha256     TEXT NOT NULL,
    section    TEXT,
    PRIMARY KEY (capture_id, image_id)
);
CREATE INDEX IF NOT EXISTS ix_capimg_sha ON capture_images(sha256);
CREATE TABLE IF NOT EXISTS image_hashes (
    sha256      TEXT PRIMARY KEY,
    dhash       TEXT NOT NULL,                -- 64-bit difference hash, hex
    width       INTEGER, height INTEGER,
    computed_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS image_similarity (
    sha256          TEXT NOT NULL,
    similar_to      TEXT NOT NULL,
    distance        INTEGER NOT NULL,         -- Hamming distance of the dHash (0-64)
    text_overlap    REAL,                     -- OCR word overlap, NULL until both are read
    decision        TEXT NOT NULL,            -- candidate | reuse_extraction | keep_distinct
    decision_reason TEXT,
    filter_version  TEXT NOT NULL,
    created_at      TEXT NOT NULL,
    PRIMARY KEY (sha256, similar_to, filter_version)
);
CREATE TABLE IF NOT EXISTS ocr_results (
    ocr_id         INTEGER PRIMARY KEY,
    sha256         TEXT NOT NULL,
    engine         TEXT NOT NULL,
    engine_version TEXT,
    params_version TEXT NOT NULL,
    status         TEXT NOT NULL,             -- completed | failed
    full_text      TEXT,
    blocks_json    TEXT,                      -- [{text, score, box:[x1,y1,x2,y2]}] in original pixels
    mean_score     REAL,                      -- OCR recognition score, not a probability of correctness
    word_count     INTEGER,
    duration_ms    INTEGER,
    error          TEXT,
    created_at     TEXT NOT NULL,
    UNIQUE (sha256, engine, params_version)
);
CREATE TABLE IF NOT EXISTS image_filter_decisions (
    isbn13         TEXT NOT NULL,
    image_id       TEXT NOT NULL,
    sha256         TEXT NOT NULL,
    policy_version TEXT NOT NULL,
    decision       TEXT NOT NULL,             -- process | ocr_only | archive | reuse | uncertain
    reasons_json   TEXT,
    created_at     TEXT NOT NULL,
    PRIMARY KEY (isbn13, image_id, policy_version)
);
CREATE TABLE IF NOT EXISTS observations (
    observation_id          INTEGER PRIMARY KEY,
    obs_key                 TEXT NOT NULL UNIQUE,   -- makes every import idempotent
    logical_key             TEXT NOT NULL,          -- same fact from several sources -> same key
    isbn13                  TEXT NOT NULL,
    asin                    TEXT,
    sha256                  TEXT,
    image_id                TEXT,
    capture_id              INTEGER,
    source_type             TEXT NOT NULL,          -- vlbtix_image | vlbtix_page_text | vlbtix_page_snapshot | vlbtix_structured_field
    source_id               TEXT,
    source_url              TEXT,
    collected_at            TEXT,
    source_available_at     TEXT,
    attribute               TEXT NOT NULL,
    value_json              TEXT,
    raw_text                TEXT,
    evidence_json           TEXT,
    reference_level         TEXT,                   -- current_book | author | earlier_book | series | comparison_title | publisher | other | unknown
    applies_to_current_book INTEGER,
    extraction_method       TEXT NOT NULL,          -- ocr_rule | page_structure | gemini | llm_manual | colleague_import
    method_version          TEXT NOT NULL,
    ambiguity               TEXT,                   -- why a model or a person should look at it
    review_status           TEXT NOT NULL DEFAULT 'candidate',
    created_at              TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_obs_book ON observations(isbn13, attribute);
CREATE INDEX IF NOT EXISTS ix_obs_sha ON observations(sha256);
CREATE INDEX IF NOT EXISTS ix_obs_logical ON observations(logical_key);
CREATE TABLE IF NOT EXISTS gemini_cache (
    cache_key      TEXT PRIMARY KEY,
    sha256         TEXT NOT NULL,
    isbn13         TEXT NOT NULL,
    model          TEXT NOT NULL,
    prompt_version TEXT NOT NULL,
    response_json  TEXT NOT NULL,
    created_at     TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS api_usage (
    usage_id      INTEGER PRIMARY KEY,
    run_id        TEXT,
    provider      TEXT NOT NULL,
    model         TEXT NOT NULL,
    sha256        TEXT,
    input_tokens  INTEGER,
    output_tokens INTEGER,
    cost_usd      REAL,
    status        TEXT NOT NULL,
    created_at    TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS feature_definitions (
    name            TEXT NOT NULL,
    version         TEXT NOT NULL,
    def_hash        TEXT NOT NULL,
    definition_json TEXT NOT NULL,
    created_at      TEXT NOT NULL,
    PRIMARY KEY (name, version)
);
CREATE TABLE IF NOT EXISTS feature_values (
    capture_id        INTEGER NOT NULL,
    capture_date      TEXT NOT NULL,
    isbn13            TEXT NOT NULL,
    feature           TEXT NOT NULL,
    version           TEXT NOT NULL,
    value_json        TEXT,                   -- NULL = unknown
    status            TEXT NOT NULL,          -- value | null_no_evidence | null_incomplete_source
    evidence_ids_json TEXT,
    run_id            TEXT,
    computed_at       TEXT NOT NULL,
    PRIMARY KEY (capture_id, feature, version)
);
CREATE TABLE IF NOT EXISTS extraction_runs (
    run_id      TEXT PRIMARY KEY,
    started_at  TEXT NOT NULL,
    finished_at TEXT,
    status      TEXT NOT NULL,
    stages_json TEXT,
    report_json TEXT
);
"""


def ensure(conn: sqlite3.Connection) -> None:
    conn.executescript(EVIDENCE_SCHEMA)

-- Shared fact store, phase 1: books, snapshots (book x producer x DATE), append-only observations, coverage.
-- Feature tables come in a later migration.

CREATE TABLE producers (
    name        TEXT PRIMARY KEY,                 -- bild | text | ...
    description TEXT,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);
INSERT INTO producers(name, description) VALUES
    ('bild', 'Image workflow: VLB-TIX images -> OCR -> word rules -> Gemini'),
    ('text', 'Text workflow: VLB-TIX page text -> page parser');

CREATE TABLE api_tokens (
    token_id    SERIAL PRIMARY KEY,
    name        TEXT NOT NULL UNIQUE,             -- e.g. bild-arunima
    token_hash  TEXT NOT NULL UNIQUE,             -- sha256 of the token; the token itself is never stored
    producer    TEXT REFERENCES producers(name),  -- NULL = read-only token
    scopes      TEXT[] NOT NULL,                  -- read, write:facts, admin
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    revoked_at  TIMESTAMPTZ
);

CREATE TABLE books (
    book_id      BIGSERIAL PRIMARY KEY,
    isbn13       TEXT UNIQUE,
    asin         TEXT UNIQUE,
    title        TEXT,
    author       TEXT,
    publisher    TEXT,
    release_date DATE,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    CHECK (isbn13 IS NOT NULL OR asin IS NOT NULL)
);

-- What one producer saw of one book on one DATE (the DATE of the NOVI rows).
CREATE TABLE snapshots (
    snapshot_id      BIGSERIAL PRIMARY KEY,
    book_id          BIGINT NOT NULL REFERENCES books(book_id),
    producer         TEXT NOT NULL REFERENCES producers(name),
    snapshot_date    DATE NOT NULL,
    first_received_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_received_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (book_id, producer, snapshot_date)
);
CREATE INDEX ix_snapshots_date ON snapshots(snapshot_date);

-- One fact per row. Never updated in place (only book_id/snapshot_id move when two book rows are merged).
CREATE TABLE observations (
    observation_id  BIGSERIAL PRIMARY KEY,
    obs_key         TEXT NOT NULL UNIQUE,        -- same fact sent twice -> stored once
    logical_key     TEXT NOT NULL,               -- attribute + normalised value + reference level (per book)
    snapshot_id     BIGINT NOT NULL REFERENCES snapshots(snapshot_id),
    book_id         BIGINT NOT NULL REFERENCES books(book_id),
    producer        TEXT NOT NULL REFERENCES producers(name),
    source_type     TEXT NOT NULL,
    source_id       TEXT NOT NULL,
    source_url      TEXT,
    section         TEXT,
    collected_at    TIMESTAMPTZ NOT NULL,
    available_at    DATE,
    attribute       TEXT NOT NULL,
    value           JSONB NOT NULL,
    evidence_text   TEXT,
    reference_level TEXT,
    method          TEXT NOT NULL,
    method_version  TEXT NOT NULL,
    ambiguity       TEXT,
    review_status   TEXT NOT NULL DEFAULT 'candidate',
    schema_version  TEXT NOT NULL,
    extracted_at    TIMESTAMPTZ,
    received_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
    token_name      TEXT NOT NULL
);
CREATE INDEX ix_obs_book_attr ON observations(book_id, attribute);
CREATE INDEX ix_obs_attr ON observations(attribute);
CREATE INDEX ix_obs_snapshot ON observations(snapshot_id);
CREATE INDEX ix_obs_received ON observations(received_at);

-- Which sources a producer read completely for a snapshot ("none" vs "not read").
CREATE TABLE coverage (
    snapshot_id  BIGINT PRIMARY KEY REFERENCES snapshots(snapshot_id),
    sections     JSONB NOT NULL,                 -- {"Marketing": "complete", ...}
    items_total  INTEGER,
    items_read   INTEGER,
    gemini_mode  TEXT,
    versions     JSONB,
    updated_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    token_name   TEXT NOT NULL
);

CREATE TABLE audit_log (
    audit_id   BIGSERIAL PRIMARY KEY,
    at         TIMESTAMPTZ NOT NULL DEFAULT now(),
    token_name TEXT NOT NULL,
    endpoint   TEXT NOT NULL,
    accepted   INTEGER NOT NULL DEFAULT 0,
    duplicate  INTEGER NOT NULL DEFAULT 0,
    rejected   INTEGER NOT NULL DEFAULT 0,
    detail     JSONB
);

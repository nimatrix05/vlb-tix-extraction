# Shared fact store (Bild + Text) – phase 1

One PostgreSQL database behind a REST API. Both workflows send **facts** (observations) and **coverage** in the
`obs-contract-v2` format. Every fact is stored under a **snapshot** = one book (ISBN-13 and/or ASIN) seen by one
workflow on one DATE. Facts are append-only: a later capture adds a new snapshot, and a re-extraction adds new facts to
the snapshot of the day the source was seen. Features are added in a later phase and computed from these facts.

## Start (on the machine that hosts it, with Docker)

```bash
cd services/featurestore
cp .env.example .env          # then put a long random password into .env
docker compose up -d --build
curl http://localhost:8000/v1/health
```

- API docs (clickable): `http://<host>:8000/docs`
- The database has no open port; only the API container reaches it.
- Tables are created/upgraded automatically at start (`featurestore/migrations/*.sql`).

## Local test mode (your own PC, no Docker, no admin rights)

Use this to test what your workflow sends, through the real endpoints, before the shared server exists.
It runs a private PostgreSQL inside the Python package `pgserver`, only on `127.0.0.1`, so nobody else on the network can reach it.

```bat
:: once, in the project venv (repo folder)
pip install -r services\featurestore\requirements-local.txt

:: window A - start the store (keep it open; Ctrl+C stops API and database)
cd services\featurestore
python -m featurestore serve-local
```

- First start: creates the database in `%LOCALAPPDATA%\vlbtix-featurestore\local_pgdata`, creates the tables and prints two
  tokens **once**: `bild-local` (producer bild) and `text-local` (producer text). Copy the `bild-local` one.
- Later starts reuse the data and the tokens. `serve-local --reset` deletes the local data and starts empty (new tokens);
  then send everything again with `python -m pipeline push-observations --url http://127.0.0.1:8000 --resend-all`
  (the pipeline otherwise remembers what it already sent to that address).
- `--port 8001` if 8000 is taken; `--data-dir <folder>` for a different place.
- Token commands work on the local store with `--local`, also while it runs:
  `python -m featurestore list-tokens --local`, `create-token --local --name reader-local --scopes read`, `revoke-token --local --name ...`.

```bat
:: window B - send your Bild facts (repo folder, venv active)
set FEATURE_STORE_TOKEN=fs_...the bild-local token...
python -m pipeline push-observations --url http://127.0.0.1:8000 --dry-run --limit 20
python -m pipeline push-observations --url http://127.0.0.1:8000
```

- `--url` sends to this address for this run only; `config.yaml` is not changed. Plain `http` is accepted only for
  `127.0.0.1` / `localhost`.
- The pipeline keeps separate "already sent" records per store address, so a local test never marks facts as sent to
  the shared server.
- Then look at the results in the browser: `http://127.0.0.1:8000/docs` → **Authorize** → paste the token →
  try `GET /v1/books/{key}/evidence`, `/v1/snapshots`, `/v1/attributes`.
- `examples/` holds small hand-made requests (two books, Bild facts, deliberately bad rows, a Text fact, coverage) to
  try the endpoints by hand in `/docs`. `03_bad_rows.json` shows what a rejection looks like.

## Tokens (one per person/workflow; shown once)

```bash
docker compose exec api python -m featurestore create-token --name bild-arunima --producer bild --scopes read,write:facts
docker compose exec api python -m featurestore create-token --name text-<name> --producer text --scopes read,write:facts
docker compose exec api python -m featurestore create-token --name datateam --scopes read
docker compose exec api python -m featurestore list-tokens
docker compose exec api python -m featurestore revoke-token --name bild-arunima
```

Each client keeps its token in the environment variable `FEATURE_STORE_TOKEN`, never in a file or in Git.

## Endpoints (v1)

| Method | Path | Scope | What |
|---|---|---|---|
| GET | /v1/health | – | status, contract versions, applied migrations |
| PUT | /v1/books | write:facts | book metadata; links ISBN and ASIN (also later), merges two rows of one book |
| POST | /v1/observations:batch | write:facts | up to 1,000 facts; per row accepted / duplicate / rejected + reason |
| PUT | /v1/coverage | write:facts | per snapshot: which sections were read completely |
| GET | /v1/observations | read | filters asin, isbn13, attribute, producer, method, method_version, date_from/to, received_since; paged with `cursor` |
| GET | /v1/snapshots | read | snapshots with fact counts and coverage |
| GET | /v1/books/{isbn13 or asin}/evidence?date= | read | all facts visible by DATE + latest coverage per producer |
| GET | /v1/attributes | read | catalog: every fact type with counts, books, producers, methods, reference levels, top values, date range |

## Rules built in

- The same fact sent twice is stored once (`obs_key`), so a client can resend safely.
- A row with a problem is rejected alone, with a reason; the rest of the batch is stored.
- `producer` must match the token. v1 rows (no producer/method_version) are accepted with defaults.
- A fact counts for a DATE only if its snapshot date and `available_at` are on or before that DATE.
- ISBN–ASIN pairs that contradict stored ones are refused, never overwritten.

## Backup and restore

```bash
docker compose exec db pg_dump -U featurestore featurestore > backups/featurestore_$(date +%F).sql
cat backups/featurestore_2026-12-04.sql | docker compose exec -T db psql -U featurestore featurestore
```

## Network

The pilot runs inside the company network on plain HTTP. Tokens then cross the LAN unencrypted, so use it only there.
On the IT VM, put it behind HTTPS (a reverse proxy with the company certificate).

## Tests

```bash
pip install -r requirements.txt
FS_TEST_DATABASE_URL=postgresql://user@localhost:5432/fs_test pytest tests   # the test database is wiped
```

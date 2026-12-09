# Gemeinsamer Faktenspeicher (Bild + Text) – Phase 1

Eine PostgreSQL-Datenbank hinter einer REST-API. Code: `src/api_service/featurestore`; dieser Ordner
(`deploy/featurestore`) enthält, was zum Betrieb nötig ist: Docker-Dateien, Anforderungen, Beispiele. Beide Workflows
senden **Fakten** (Beobachtungen) und **Abdeckung** im Format `obs-contract-v2`. Jeder Fakt wird unter einer
**Momentaufnahme** (Snapshot) gespeichert = ein Buch (ISBN-13 und/oder ASIN), von einem Workflow an einem DATUM
gesehen. Fakten werden nur angehängt: Eine spätere Erfassung legt eine neue Momentaufnahme an, und eine erneute
Extraktion fügt der Momentaufnahme des Tages, an dem die Quelle gesehen wurde, neue Fakten hinzu. Merkmale kommen in
einer späteren Phase dazu und werden aus diesen Fakten berechnet.

## Starten (auf dem Rechner, der ihn betreibt, mit Docker)

```bash
cd deploy/featurestore
cp .env.example .env          # dann ein langes zufälliges Passwort in .env eintragen
docker compose up -d --build
curl http://localhost:8000/v1/health
```

- API-Doku (klickbar): `http://<host>:8000/docs`
- Die Datenbank hat keinen offenen Port; nur der API-Container erreicht sie.
- Tabellen werden beim Start automatisch angelegt/aktualisiert (`src/api_service/featurestore/migrations/*.sql`).
- Das Image wird aus dem Repository-Stamm gebaut, enthält aber nur `src/api_service/featurestore`
  (`Dockerfile.dockerignore`): keine Daten, Bilder oder Konfiguration.

## Lokaler Testmodus (eigener PC, ohne Docker, ohne Adminrechte)

Damit testen Sie über die echten Endpunkte, was Ihr Workflow sendet, bevor es den gemeinsamen Server gibt. Er
betreibt ein privates PostgreSQL im Python-Paket `pgserver`, nur auf `127.0.0.1`, sodass niemand sonst im Netzwerk
es erreicht.

```bat
:: einmalig, im Projekt-venv (Repository-Ordner)
pip install -r deploy\featurestore\requirements-local.txt

:: Fenster A - den Speicher starten (Repository-Ordner; offen lassen; Strg+C stoppt API und Datenbank)
python -m api_service featurestore serve-local
```

- Erster Start: legt die Datenbank in `%LOCALAPPDATA%\vlbtix-featurestore\local_pgdata` an, erstellt die Tabellen und
  zeigt **einmal** zwei Tokens: `bild-local` (Produzent bild) und `text-local` (Produzent text). Das `bild-local`-Token
  kopieren.
- Spätere Starts verwenden Daten und Tokens weiter. `serve-local --reset` löscht die lokalen Daten und startet leer
  (neue Tokens); danach alles erneut senden mit
  `python -m bild_service push-observations --url http://127.0.0.1:8000 --resend-all`
  (sonst merkt sich bild_service, was es an diese Adresse schon gesendet hat).
- `--port 8001`, wenn 8000 belegt ist; `--data-dir <Ordner>` für einen anderen Ort.
- Token-Befehle funktionieren mit `--local` auch für den lokalen Speicher, auch während er läuft:
  `python -m api_service featurestore list-tokens --local`,
  `create-token --local --name reader-local --scopes read`, `revoke-token --local --name ...`.
- Wurde der lokale Speicher nicht sauber beendet (PC ausgeschaltet, Fenster geschlossen), repariert sich PostgreSQL
  beim nächsten Start selbst; dauert das länger als 10 Sekunden, bricht der Start ab. Dann einmal von Hand mit
  längerer Wartezeit starten und sauber stoppen:
  `pg_ctl -D "%LOCALAPPDATA%\vlbtix-featurestore\local_pgdata" -w -t 180 start` und `... -w -t 180 stop`
  (`pg_ctl.exe` liegt unter `.venv\Lib\site-packages\pgserver\pginstall\bin\`).

```bat
:: Fenster B - Ihre Bild-Fakten senden (Repository-Ordner, venv aktiv)
set FEATURE_STORE_TOKEN=fs_...das bild-local-Token...
python -m bild_service push-observations --url http://127.0.0.1:8000 --dry-run --limit 20
python -m bild_service push-observations --url http://127.0.0.1:8000
```

- `--url` sendet nur für diesen Lauf an diese Adresse; `config.json` wird nicht geändert. Einfaches `http` wird nur
  für `127.0.0.1` / `localhost` akzeptiert.
- bild_service führt getrennte „schon gesendet"-Listen pro Speicheradresse, ein lokaler Test markiert Fakten also nie
  als an den gemeinsamen Server gesendet.
- Dann die Ergebnisse im Browser ansehen: `http://127.0.0.1:8000/docs` → **Authorize** → Token einfügen →
  `GET /v1/books/{key}/evidence`, `/v1/snapshots`, `/v1/attributes` ausprobieren.
- `deploy/featurestore/examples/` enthält kleine, von Hand erstellte Anfragen (zwei Bücher, Bild-Fakten, absichtlich
  fehlerhafte Zeilen, ein Text-Fakt, Abdeckung), um die Endpunkte in `/docs` von Hand auszuprobieren.
  `03_bad_rows.json` zeigt, wie eine Ablehnung aussieht.

## Tokens (eines pro Person/Workflow; wird einmal angezeigt)

```bash
docker compose exec api python -m api_service featurestore create-token --name bild-arunima --producer bild --scopes read,write:facts
docker compose exec api python -m api_service featurestore create-token --name text-<name> --producer text --scopes read,write:facts
docker compose exec api python -m api_service featurestore create-token --name datateam --scopes read
docker compose exec api python -m api_service featurestore list-tokens
docker compose exec api python -m api_service featurestore revoke-token --name bild-arunima
```

Jeder Client hält sein Token in der Umgebungsvariablen `FEATURE_STORE_TOKEN`, nie in einer Datei oder in Git.

## Endpunkte (v1)

| Methode | Pfad | Bereich | Was |
|---|---|---|---|
| GET | /v1/health | – | Status, Vertragsversionen, angewendete Migrationen |
| PUT | /v1/books | write:facts | Buch-Metadaten; verknüpft ISBN und ASIN (auch später), führt zwei Zeilen eines Buchs zusammen |
| POST | /v1/observations:batch | write:facts | bis zu 1.000 Fakten; pro Zeile angenommen / doppelt / abgelehnt + Grund |
| PUT | /v1/coverage | write:facts | pro Momentaufnahme: welche Abschnitte vollständig gelesen wurden |
| GET | /v1/observations | read | Filter asin, isbn13, attribute, producer, method, method_version, date_from/to, received_since; seitenweise mit `cursor` |
| GET | /v1/snapshots | read | Momentaufnahmen mit Faktenzahl und Abdeckung |
| GET | /v1/books/{isbn13 oder asin}/evidence?date= | read | alle bis zum DATUM sichtbaren Fakten + neueste Abdeckung pro Produzent |
| GET | /v1/attributes | read | Katalog: jede Faktenart mit Anzahl, Büchern, Produzenten, Methoden, Bezugsebenen, häufigsten Werten, Zeitraum |

## Eingebaute Regeln

- Derselbe Fakt zweimal gesendet wird einmal gespeichert (`obs_key`), ein Client kann also gefahrlos erneut senden.
- Eine Zeile mit einem Problem wird allein abgelehnt, mit Grund; der Rest des Batches wird gespeichert.
- `producer` muss zum Token passen. v1-Zeilen (ohne producer/method_version) werden mit Standardwerten angenommen.
- Ein Fakt zählt für ein DATUM nur, wenn das Datum seiner Momentaufnahme und `available_at` an oder vor diesem DATUM
  liegen.
- ISBN-ASIN-Paare, die gespeicherten widersprechen, werden abgelehnt, nie überschrieben.

## Sicherung und Wiederherstellung

```bash
docker compose exec db pg_dump -U featurestore featurestore > backups/featurestore_$(date +%F).sql
cat backups/featurestore_2026-12-04.sql | docker compose exec -T db psql -U featurestore featurestore
```

## Netzwerk

Der Pilot läuft im Firmennetz über einfaches HTTP. Tokens gehen dann unverschlüsselt durchs LAN, also nur dort
verwenden. Auf der IT-VM gehört HTTPS davor (ein Reverse Proxy mit dem Firmenzertifikat).

## Tests

```bash
pip install -r deploy/featurestore/requirements.txt          # Repository-Stamm
FS_TEST_DATABASE_URL=postgresql://user@localhost:5432/fs_test pytest tests/test_featurestore_api.py   # die Testdatenbank wird geleert
```

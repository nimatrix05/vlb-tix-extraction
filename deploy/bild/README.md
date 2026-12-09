# Bild-Workflow in Docker

Ein Image mit dem ganzen Bild-Workflow: `bild_service` (VLB-TIX-Besuch, Bilder, OCR + Wortregeln, Gemini, Befunde,
JSON-Export) und die Lauf-Endpunkte von `api_service` (`GET /v1/run-book …`). Python 3.12, Chromium (Playwright) und
RapidOCR sind enthalten; nichts Geheimes oder Lizenziertes.

| Im Image | Nicht im Image (bleibt auf dem Host) |
|---|---|
| Code, Wortliste (`config/`), Prompts, Merkmalsdefinitionen, JSON-Schema | `config.json`, Schlüssel und Tokens (`.env`), das VLB-TIX-Browserprofil, Datenbank, Bilder, Ausgaben, Logs |

Alles, was nicht im Image ist, liegt in **einem Ordner auf dem Host**, `BILD_HOME` (Standard `deploy/bild/bild-home`):
`config.json`, `data/` (Datenbank, Bilder), `outputs/`, `logs/`, `input/`, `auth/` (Browserprofil).

## Was Sie brauchen

- Docker Desktop (Windows/Mac) oder Docker Engine mit dem Compose-Plugin (Linux) und dieses Repository.
- Ein **eigenes** VLB-TIX-Konto. Nie das Browserprofil einer anderen Person kopieren: Es enthält deren Anmeldung.
- Die Freigaben, die der Workflow prüft, bevor er etwas tut:
  - VLB-TIX-Automatisierung: `vlbtix_permission_reference`.
  - Gemini, nur mit einem bezahlten Schlüssel, nie mit dem kostenlosen Kontingent: `gemini_permission_reference`.

## Einrichten (einmalig)

```bash
cd deploy/bild
cp .env.example .env          # Windows-CMD: copy .env.example .env  - dann RUN_API_TOKEN, VNC_PASSWORD, GEMINI_API_KEY eintragen
docker compose build          # beim ersten Mal 5-10 Minuten
docker compose run --rm cli status
```

Der erste Start legt `bild-home/config.json` aus `config.example.json` an. VLB-TIX und Gemini bleiben aus, bis Sie
diese Datei bearbeiten:

```json
"vlbtix_live_enabled": true,
"vlbtix_permission_reference": "<wer freigegeben hat, Datum, Ticket>",
"gemini_enabled": true,
"gemini_permission_reference": "<wer freigegeben hat, Datum, Ticket>",
"gemini_mode": "all_relevant"
```

Um mit vorhandenen Daten weiterzuarbeiten, vor dem ersten Lauf `data\pipeline.db` und `data\images\` aus der
PC-Installation nach `bild-home/data/` kopieren.

## Bei VLB-TIX anmelden (einmalig und erneut, wenn die Sitzung abgelaufen ist)

Der Container hat keinen Bildschirm, deshalb erscheint der Anmelde-Browser in Ihrem Webbrowser. Zuerst VLB-TIX in
`bild-home/config.json` einschalten (siehe oben): Auch die Anmeldung zählt als VLB-TIX-Zugriff.

```bash
docker compose run --rm --service-ports login
```

1. `http://127.0.0.1:6080/vnc.html` öffnen, auf **Connect** klicken und `VNC_PASSWORD` eingeben.
2. In diesem Browser **selbst** bei VLB-TIX anmelden, inklusive MFA. **„Angemeldet bleiben"** anhaken, wenn es
   angeboten wird: Ohne das ist die Anmeldung weg, sobald der Anmelde-Browser schließt.
3. Vor dem Verlassen prüfen: In diesem Browser `https://www.vlbtix.de/app/products` öffnen. Dort muss die
   Produktsuche erscheinen, kein Anmeldeformular.
4. Zurück ins Terminal und Enter drücken.

Die Sitzung wird in `bild-home/auth/` gespeichert. Diesen Ordner wie ein Passwort behandeln: nie committen, nie
weitergeben.

Ein Browserprofil von Windows lässt sich im Container nicht verwenden (es ist für diesen PC verschlüsselt), also hier
einmal anmelden, auch wenn Sie auf dem PC schon angemeldet sind. Wenn ein Lauf `needs_login` meldet, diesen Schritt
wiederholen.

## Lauf-Endpunkte (GET-Anfrage startet ein Buch, Antwort als JSON)

```bash
docker compose up -d api
curl http://127.0.0.1:8001/v1/health
curl -H "Authorization: Bearer <RUN_API_TOKEN>" "http://127.0.0.1:8001/v1/run-book?asin=3498007122&gemini=confirmed&wait=true" > run.json
```

- Dieselben Endpunkte wie auf dem PC (Haupt-README, Abschnitt 4.15). Swagger-Seite: `http://127.0.0.1:8001/docs`.
- Dateipfade in der Antwort sind Container-Pfade: `/app/outputs/...` ist `bild-home/outputs/...`.
- Logs: `docker compose logs -f api`. Stoppen: `docker compose stop api`.

## Befehle

Jeder `bild_service`-Befehl läuft im Dienst `cli`:

```bash
docker compose run --rm cli run-book --asin 3498007122 --no-push
docker compose run --rm cli export-katalog --all
docker compose run --rm cli export-transfer
docker compose run --rm cli send-db --isbn 9783498007126       # in die zentrale MariaDB, siehe unten
docker compose run --rm cli import-books input/books.xlsx        # die Datei gehört nach bild-home/input/
docker compose run --rm cli selftest --require-api       # Abnahmetest, siehe unten
docker compose run --rm cli --help
```

Im Dienst `cli` fragt Gemini vor dem Senden von Bildern nach, wie auf dem PC. Die API sendet nur mit
`gemini=confirmed` an Gemini.

Das Browserprofil darf immer nur von einem Prozess benutzt werden. Keinen `cli`-Lauf starten, der VLB-TIX besucht,
während die API ein Buch bearbeitet.

## Prüfen, ob alles funktioniert (Selbsttest)

```bash
docker compose up -d api
docker compose run --rm cli selftest --require-api
```

Der Selbsttest besucht keine Website, nutzt kein lizenziertes Bild und sendet nichts irgendwohin. Eine Zeile pro
Prüfung:

| Prüfung | Was ein OK beweist |
|---|---|
| Ordner, Datenbank | `bild-home` ist für den Container beschreibbar, `pipeline.db` ist in Ordnung |
| Versionen | die installierten Pakete sind genau die getesteten (`constraints.txt`) |
| Browser | Headless-Chromium startet und stellt eine Testseite dar (alle Netzwerkanfragen blockiert) |
| OCR, Wortliste | RapidOCR liest die Testseite und die Wortliste findet darauf alle 10 bekannten Befunde |
| API | Zustand; 401 ohne und mit falschem Token; 200 mit Ihrem Token; 422 für eine ungültige ASIN (es wird kein Lauf gestartet); 404 für einen unbekannten Lauf; der letzte Lauf wird nach einem Neustart weiter geliefert |
| DB-Dienst | nur wenn `BAI_KEY_BILD_EXTRAKTION` gesetzt ist: der DB-Dienst ist unter `BAI_URL` erreichbar und nimmt den Schlüssel an (eine Leseanfrage, nichts wird gesendet); sonst ÜBERSPRUNGEN |
| INFO-/WARNUNG-Zeilen | VLB-TIX und Gemini eingeschaltet, Gemini-Schlüssel gesetzt, VLB-TIX-Anmeldung behalten (dauerhafte Cookies), freier Speicherplatz |

Er endet mit `Ergebnis: … bestanden, 0 fehlgeschlagen …` (Exit-Code 0). Jede `FEHLER`-Zeile führt zu Exit-Code 1:
diese Zeile zuerst beheben. Eine `WARNUNG` zur VLB-TIX-Anmeldung heißt: vor dem ersten Buch neu anmelden. Den
Selbsttest nach jedem Update ausführen.

## Update

```bash
git pull
docker compose build
docker compose up -d api
docker compose run --rm cli selftest --require-api
```

`constraints.txt` legt jedes Python-Paket (mit Playwright auch den Chromium-Build) auf die Versionen des letzten
vollständigen Tests fest, sodass ein Neubau dieselben Versionen bekommt. Mit einem Neubau kommen nur
Debian-Sicherheitsupdates und Python-Patch-Releases hinzu; der Selbsttest prüft das Ergebnis.

## Betrieb auf einem Linux-Server

Getestet ist dieser Aufbau: **Eine Person (die Serververantwortliche) nutzt die API über einen SSH-Tunnel.** Beide
Ports bleiben auf `127.0.0.1` des Servers; im Netzwerk wird nichts geöffnet. Der Server startet mit einem leeren
`bild-home` und erfasst mit **der eigenen VLB-TIX-Anmeldung der serververantwortlichen Person**; es werden keine
Datenbank und keine Bilder von einem anderen PC kopiert.

**Der Server braucht**

- Docker Engine mit dem Compose-Plugin (`docker compose version`), Ihren Benutzer in der Gruppe `docker`, etwa 10 GB
  freien Speicherplatz (das Image hat etwa 3 GB, dazu die Daten).
- Ausgehendes HTTPS:
  - für den Bau: `registry-1.docker.io` (Basis-Image), `deb.debian.org` (Systempakete), `pypi.org` und
    `files.pythonhosted.org` (Python-Pakete), `cdn.playwright.dev` / `playwright.download.prss.microsoft.com`
    (Chromium)
  - für die Läufe: `www.vlbtix.de` und `api.vlb.de`; `generativelanguage.googleapis.com` nur, wenn Gemini genutzt wird
  - hinter einem Firmen-Proxy: den Proxy von Docker setzen (`"proxies"` in `~/.docker/config.json`); die CLI gibt ihn
    an den Bau und an die Container weiter.

**Einrichten (einmalig, auf dem Server)**

```bash
git clone https://github.com/nimatrix05/vlb-tix-extraction.git
cd vlb-tix-extraction/deploy/bild
cp .env.example .env && chmod 600 .env
mkdir -p bild-home && chmod 700 bild-home    # vor dem ersten Start selbst anlegen, damit er Ihnen gehört
id -u; id -g                                  # diese beiden Zahlen als BILD_UID und BILD_GID in .env eintragen
python3 -c "import secrets; print(secrets.token_urlsafe(32))"     # ein neues RUN_API_TOKEN für .env
nano .env                                     # RUN_API_TOKEN, VNC_PASSWORD, BILD_UID, BILD_GID (GEMINI_API_KEY nur mit Freigabe)
docker compose build
docker compose run --rm cli status            # legt bild-home/config.json an
nano bild-home/config.json                    # VLB-TIX an + Ihre Freigabereferenz (siehe „Einrichten" oben)
```

**Von Ihrem PC aus über SSH bei VLB-TIX anmelden**

```bash
ssh -L 6080:127.0.0.1:6080 -L 8001:127.0.0.1:8001 sie@ihr-server       # auf Ihrem PC; dieses Fenster offen lassen
cd vlb-tix-extraction/deploy/bild                                       # in dieser SSH-Sitzung, auf dem Server
docker compose run --rm --service-ports login
```

Dann **auf Ihrem PC** `http://127.0.0.1:6080/vnc.html` öffnen und „Bei VLB-TIX anmelden" oben folgen. Windows hat
`ssh` in CMD und PowerShell. Wenn 6080 oder 8001 auf Ihrem PC belegt sind, andere lokale Ports nehmen
(`-L 16080:127.0.0.1:6080`).

**Starten und abnehmen**

```bash
docker compose up -d api
docker compose run --rm cli selftest --require-api          # muss mit "0 fehlgeschlagen" enden
curl -H "Authorization: Bearer <RUN_API_TOKEN>" "http://127.0.0.1:8001/v1/run-book?asin=3498007122&wait=true" > run.json
```

Das `curl` funktioniert auf dem Server oder auf Ihrem PC durch den Tunnel. Das erste Buch sollte
`"status": "extracted"` liefern, mit Befunden unter `katalogprodukt.sources[].findings`.

**Am Laufen halten**

- Die API startet von selbst neu (`restart: unless-stopped`); mit `sudo systemctl enable docker` kommt sie auch nach
  einem Neustart des Servers wieder.
- Logs: `docker compose logs -f api` (rotiert, höchstens 3 × 10 MB pro Container).
- VLB-TIX beendet die Anmeldung nach einiger Zeit; ein Lauf meldet dann `needs_login`: Tunnel + Anmeldeschritt
  erneut.
- `bild-home` mit der normalen Sicherung des Servers sichern und privat halten: Es enthält lizenzierte VLB-TIX-Bilder
  und in `auth/` Ihre Anmeldung. Ohne Freigabe von IT/Recht nirgendwohin sonst kopieren.

## Sicherheit

- **Ports:** Beide Ports sind nur auf `127.0.0.1` veröffentlicht, niemand sonst im Netzwerk erreicht sie. Soll die
  API für andere da sein, gehört HTTPS davor (ein Reverse Proxy mit dem Firmenzertifikat), und das Token bleibt
  Pflicht. Bedenken Sie, dass sie mit Ihrer VLB-TIX-Anmeldung und Ihrem Gemini-Schlüssel läuft.
- **Geheimnisse:** `.env` enthält das Token und die Schlüssel (auch `BAI_KEY_BILD_EXTRAKTION`). Sie wird von git
  ignoriert; nie committen oder in einen Chat einfügen.
- **Daten:** `bild-home` enthält lizenzierte VLB-TIX-Bilder und deren Text. Privat halten und vor jeder Weitergabe
  `rights_note` prüfen (Bilder mit „basis: Testing …" brauchen die Bestätigung von IT/Recht).
- **Benutzer:** Der Container läuft als normaler Benutzer, nie als root.

## Zentrale Datenbank (DB-Dienst)

Der Container schreibt nie selbst in MariaDB, sondern schickt HTTP-Anfragen an den DB-Dienst (Haupt-README, Abschnitt
4.18). Einrichten in `.env`:

```bash
BAI_KEY_BILD_EXTRAKTION=<Schlüssel des Bild-Workflows aus secrets\client_keys.env des DB-Dienstes>
BAI_URL=http://host.docker.internal:8000          # Standard: der DB-Dienst läuft auf demselben Rechner
```

```bash
docker compose up -d api                                         # nach jeder Änderung an .env
docker compose run --rm cli selftest                             # Zeile "DB-Dienst ... erreichbar, Schlüssel angenommen"
docker compose run --rm cli send-db --isbn 9783498007126 --dry-run
docker compose run --rm cli send-db --isbn 9783498007126         # erste echte Lieferung: processing_summary prüfen
curl -H "Authorization: Bearer <RUN_API_TOKEN>" "http://127.0.0.1:8001/v1/run-book?asin=3498007122&wait=true&db=send" > run.json
curl -H "Authorization: Bearer <RUN_API_TOKEN>" "http://127.0.0.1:8001/v1/db-send?isbn=9783498007126" > db.json
```

- **Docker Desktop (Windows/Mac):** `host.docker.internal:8000` erreicht den Port 8000 des DB-Dienstes auf demselben
  Rechner, auch wenn er nur auf 127.0.0.1 veröffentlicht ist.
- **Linux-Server, DB-Dienst in eigenem Docker:** Sein Port ist nur auf 127.0.0.1 veröffentlicht; über
  `host.docker.internal` ist er dann nicht erreichbar. Den Container an das Docker-Netz des DB-Dienstes hängen
  (vorher mit dessen Betreiber absprechen): in `.env` `BAI_NETWORK=<Netz>` (`docker network ls`),
  `BAI_URL=http://<Containername des DB-Dienstes>:8000` (`docker ps`) und `BAI_ALLOW_HTTP=1`, dann jeden Befehl mit
  `-f docker-compose.yml -f docker-compose.dbservice.yml`, z. B.
  `docker compose -f docker-compose.yml -f docker-compose.dbservice.yml up -d api`.
- Nur Bilder mit `basis: approved` werden hochgeladen. Ältere Bilder mit einer anderen Grundlage erst nach der Freigabe
  mit `docker compose run --rm cli approve-images --reference "<wer, wann, Ticket>"` freigeben.
- Was gesendet wurde: `bild-home/outputs/db_service/<Lauf>/report.json` (mit `--save-json` auch jede Lieferung).

## Faktenspeicher

Der Faktenspeicher hat einen eigenen Container: `deploy/featurestore`. Um aus diesem Container zu senden:

- `"feature_store_url"` in `config.json` setzen
- `FEATURE_STORE_TOKEN` in `.env` setzen

Unter Docker Desktop ist der Host als `http://host.docker.internal:8000` erreichbar. Einfaches http zu etwas anderem
als localhost braucht zusätzlich `"feature_store_allow_http": true`, also nur im Firmennetz verwenden.

## Fehlerbehebung

| Meldung | Lösung |
|---|---|
| `config.json ist ein Ordner` | Docker hat einen Ordner angelegt, weil die Datei fehlte: `bild-home/config.json` löschen und neu starten |
| `/bild-home ist für Benutzer … nicht beschreibbar` (Linux) | `BILD_UID` und `BILD_GID` in `.env` auf die Ausgabe von `id -u` und `id -g` setzen |
| `zuerst die Umgebungsvariable RUN_API_TOKEN setzen` | `RUN_API_TOKEN` in `.env` eintragen (mindestens 16 Zeichen) |
| `needs_login` / `NEEDS_LOGIN` | Die VLB-TIX-Sitzung ist abgelaufen oder die Anmeldung wurde nicht behalten. Sauber neu beginnen: `docker compose run --rm cli vlbtix-logout`, dann den Anmeldeschritt erneut („Angemeldet bleiben" anhaken, vor Enter `/app/products` prüfen) |
| Port bereits belegt | `BILD_PORT` oder `VNC_WEB_PORT` in `.env` ändern |
| Selbsttest: `Paket(e) weichen von den getesteten Versionen ab` | Das Image wurde nicht aus `constraints.txt` gebaut: `docker compose build --no-cache` |
| Selbsttest: `API unter http://api:8001 nicht erreichbar` | Zuerst die API starten: `docker compose up -d api` |
| `DB-Dienst unter http://host.docker.internal:8000 nicht erreichbar` | Läuft der DB-Dienst (`scripts\restart_services.cmd`, `python scripts\smoke_check.py`)? Linux-Server: Abschnitt „Zentrale Datenbank" (Docker-Netz) |
| `der DB-Dienst lehnt den Schlüssel ab (HTTP 401)` | `BAI_KEY_BILD_EXTRAKTION` in `.env` prüfen (nur der Schlüssel, ohne Leerzeichen), dann `docker compose up -d api` |
| Selbsttest: `Token in .env weicht von dem der API ab?` | `.env` wurde nach dem Start der API geändert: `docker compose up -d api` (legt sie mit dem neuen Token neu an) |
| Bau stoppt bei `pip install` oder `playwright install` auf einem Server | Kein ausgehendes HTTPS zu den unter „Betrieb auf einem Linux-Server" genannten Hosts, oder ein Proxy wird gebraucht |
| „database is locked" oder langsam unter Windows | `BILD_HOME` ins WSL-Dateisystem legen (z. B. `\\wsl$\Ubuntu\home\<Sie>\bild-home`) statt in einen Windows-Ordner: SQLite mag keine Windows-Ordner, die in Docker eingebunden sind |

# CSV-driven Browser Automation Video Recorder

A small Python tool that records a video of automated browser actions for every
row of an input CSV file. It uses Playwright (sync API) with Chromium.

For each row the tool opens DuckDuckGo, moves a custom cursor smoothly to the
search box, types a query like a human, runs the search and clicks the first
result, while the whole session is recorded to a `.webm` file.

A sample recording is available in [`demo/`](demo/).

## Features

- Custom SVG cursor (white arrow, black outline, ~32x32 px), because Playwright's
  video does not capture the OS cursor
- Semi-transparent yellow highlight circle that follows the cursor
- Click ripple that expands and fades out
- Smooth cursor movement along a curved path with easing (no teleporting)
- Human-like typing, symbol by symbol, with random delays
- Callout helper `ShowCallout(text, bgColor, textColor, fade)` with fade-in / fade-out
- Handles the full page navigation after the search (the JS context is destroyed)

## Project structure

```text
video-recorder/
├── recorder/                        Browser recorder (Playwright)
│   ├── capture_video.py             reads the CSV, records one video per row, uploads and previews it
│   ├── qscript.py                   CaptureVideo_Magento(...), cursor effects, F5 zoom capture, sidecar
│   ├── video_client.py              UploadVideo / GetVideoURL / WaitForProcessedVideo
│   ├── capture_address_video.py     records the address entry with the QWFV extension (headed, Chrome profile)
│   ├── address_entry.py             the address scenario + suggestion-list detector
│   ├── checkout_flow.py             cart -> checkout address form (deterministic Playwright)
│   └── input.csv                    sample input
│
├── service/                         Web service, workers and tools (run inside Docker)
│   ├── web_service.py               Flask app: videos, zoom jobs, companies (PostgreSQL)
│   ├── video_service.wsgi           WSGI entry point for Apache + mod_wsgi
│   ├── zoom_worker.py               background worker that renders the zoom
│   ├── apply_zoom.py                zoom post-processing with ffmpeg (also a CLI)
│   ├── impressum.py                 Impressum parsing, token optimization, DeepSeek client
│   ├── enrich_companies.py          company enrichment script
│   ├── schema.sql                   companies table (idempotent)
│   └── companies.csv                sample companies
│
├── agent/                           AI browser agent (Browser-Use + DeepSeek)
│   ├── magento_cart_agent.py        launcher, CDP bridge, verify_magento_cart, loop, screenshot
│   └── urls.txt                     sample input
│
├── docker/
│   ├── apache/
│   │   └── video-service.conf       Apache VirtualHost + mod_wsgi daemon
│   ├── entrypoint.sh                starts Apache in the foreground
│   └── requirements.txt             dependencies of the image only
│
├── tests/                           pytest suite
│   ├── conftest.py
│   ├── test_zoom_logic.py
│   ├── test_qscript_zoom.py
│   ├── test_ffmpeg_integration.py
│   ├── test_impressum.py
│   ├── test_enrich.py
│   ├── test_magento_agent.py
│   ├── test_address_entry.py
│   ├── test_capture_address.py
│   └── test_docker_integration.py
│
├── demo/                            sample recordings and agent results
├── Dockerfile                       Apache + mod_wsgi + Flask + ffmpeg image
├── docker-compose.yml               services: web, worker, enrich (profile "tools"), db
├── requirements.txt                 host tools: recorder, agent, tests
├── requirements-dev.txt             requirements.txt + pytest
├── .env.example                     template for .env (DeepSeek key, optional settings)
├── .gitignore / .dockerignore
└── README.md
```

Created while running and ignored by Git: `video/` (recordings), `checkout_screenshots/` and `cart_results.json`
(agent output), `.env` (your secrets), `.venv/` and `.venv-agent/`.

Run every command of this README from the repository root. File names in the later sections refer to the
folders above (for example `python recorder/capture_video.py`, `python service/apply_zoom.py`,
`python agent/magento_cart_agent.py`).

## Requirements

- Python 3.9+
- Playwright for Python 1.49+ (installed from `requirements.txt`)
- Flask, requests and psycopg2 (installed from `requirements.txt`)
- Docker with Docker Compose for the web service, the database and the workers
- beautifulsoup4 and lxml (Impressum parsing); ffmpeg only inside the Docker image (or locally for `apply_zoom.py`)
- No other third-party libraries: the stdlib is used for everything else (`csv`, ...)

## Installation

macOS / Linux:

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
python -m playwright install chromium
```

Windows (PowerShell):

```powershell
py -m venv .venv
.venv\Scripts\Activate.ps1
pip install -r requirements.txt
python -m playwright install chromium
```

## Usage

```bash
python recorder/capture_video.py
```

Optional arguments:

```bash
python recorder/capture_video.py data.csv              # another CSV file
python recorder/capture_video.py --video-dir out       # another output folder
HEADLESS=1 python recorder/capture_video.py            # run without a browser window (macOS / Linux)
```

On Windows PowerShell use `$env:HEADLESS="1"; python recorder/capture_video.py`.

By default the browser window is shown: it is more reliable against bot detection. If no display is available, the script falls back to headless mode automatically.

For every row the script prints the path of the saved video:

```
[1] Acme GmbH ...
    saved: /path/to/project/video/Acme GmbH.webm
```

Videos are saved to `./video/<company_name>.webm` (the folder is created if missing).
Open them in a browser or VLC (QuickTime does not play `.webm`).

## Web service, database and Docker

The recorder can upload every recorded video to a web service and open the uploaded video
in a browser. The service runs in Docker: Apache + mod_wsgi serves the Flask application in
the `web` container, PostgreSQL runs in a separate `db` container.

```
recorder (host) --HTTP :8000--> web: Apache + mod_wsgi + Flask --psycopg2--> db: PostgreSQL 16
                                      |                                          |
                                volume "uploads"                           volume "db_data"
```

### Run

Docker with Docker Compose is required.

```bash
docker compose up --build
```

The `db` container starts first; `web` starts only after the database healthcheck passes
(`depends_on: condition: service_healthy`) and also retries the connection on its own.
When `docker compose ps` shows both services as healthy, open
[http://localhost:8000/videos](http://localhost:8000/videos): an empty list `[]` means the
service works and the database is connected.

Settings can be changed with a `.env` file next to `docker-compose.yml`
(copy `.env.example`, do not commit `.env`):

| Variable | Default | Meaning |
| --- | --- | --- |
| `DB_NAME` | `videos` | Database name |
| `DB_USER` | `video_user` | Database user |
| `DB_PASSWORD` | `video_pass` | Database password (change it outside of local development) |
| `WEB_PORT` | `8000` | Host port mapped to Apache's port 80 |

The database settings reach the application only as environment variables
(`DB_HOST`, `DB_PORT`, `DB_NAME`, `DB_USER`, `DB_PASSWORD`); nothing is hard-coded.
PostgreSQL applies `DB_USER` / `DB_PASSWORD` only when the `db_data` volume is created, so after
changing them run `docker compose down -v` once to recreate the data.

### Use it with the recorder

```bash
python recorder/capture_video.py --server http://127.0.0.1:8000
python recorder/capture_video.py --server http://127.0.0.1:8000 --view-seconds 20
python recorder/capture_video.py --server http://127.0.0.1:8000 --view-seconds 0
```

After each recorded video the recorder uploads it, prints the returned URL and opens it in
a visible Chromium window. `--view-seconds N` keeps the window open for N seconds
(default 10); `0` keeps it open until you press Enter. A failed upload or preview is logged
and the loop continues with the next row.

Without the recorder:

```bash
curl -F "file=@video/Acme GmbH.webm" -F "company_name=Acme GmbH" http://localhost:8000/upload
curl "http://localhost:8000/get_video_url?company_name=Acme%20GmbH"
```

### Data survives restarts

Videos live in the named volume `uploads` (`/app/uploads`), database files in `db_data`.

```bash
docker compose down      # removes the containers, keeps the volumes
docker compose up        # the data and videos are still there
docker compose down -v   # also deletes the volumes (all data is lost)
```

### Inspect

```bash
docker compose ps
docker compose logs -f web
docker compose exec web curl http://localhost/videos
docker compose exec db psql -U video_user -d videos -c "SELECT * FROM videos;"
```

### Endpoints

| Method | Path | Purpose |
| --- | --- | --- |
| `POST` | `/upload` | `UploadVideo`: multipart form with `file` and `company_name`, returns `{"company_name", "video_url"}` |
| `GET` | `/get_video_url?company_name=<name>` | `GetVideoURL`: returns `{"company_name", "video_url"}`, `404` for an unknown name |
| `GET` | `/media/<filename>` | Serves an uploaded video file (supports range requests, so seeking works) |
| `GET` | `/videos` | Lists all records |
| `GET` / `POST` | `/upload_companies` | HTML form / CSV import of companies (see below) |
| `GET` | `/companies`, `/companies/<company_name>` | Stored companies incl. extracted fields |

Uploading the same `company_name` again updates the existing record (upsert, no duplicates).
Errors are returned as JSON: `{"error": "..."}`; `503` means the database is unavailable.

### Database

PostgreSQL 16, table `videos` (created automatically on startup):

```sql
CREATE TABLE IF NOT EXISTS videos (
    id SERIAL PRIMARY KEY,
    company_name TEXT NOT NULL UNIQUE,
    file_path TEXT NOT NULL,
    video_url TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
```

Only the path and the URL are stored, never the video bytes; the files live in `uploads/`.

The zoom processing adds nullable columns to `videos` (added automatically with
`ALTER TABLE ... ADD COLUMN IF NOT EXISTS`, so an existing `db_data` volume is upgraded in place):
`zoom_file_path`, `process_status` (default `'none'`), `process_error`, `process_base_url`,
`processed_file_path`, `processed_video_url`, `processed_at`. The `companies` table is defined in
`schema.sql` (see "Company data import" below).

### Files

| File | Purpose |
| --- | --- |
| `Dockerfile` | Debian + Apache + `libapache2-mod-wsgi-py3`; the Python packages are installed into a virtualenv that mod_wsgi uses |
| `docker-compose.yml` | Services `web` and `db`, volumes `db_data` and `uploads`, healthchecks |
| `docker/apache/video-service.conf` | Apache VirtualHost with the mod_wsgi daemon process |
| `docker/entrypoint.sh` | Starts Apache in the foreground with the container's environment variables |
| `video_service.wsgi` | WSGI entry point: `from web_service import app as application` |
| `web_service.py` | Flask application (PostgreSQL via psycopg2) |

### Client functions

```python
from video_client import UploadVideo, GetVideoURL

url = UploadVideo("http://127.0.0.1:8000", "video/Acme GmbH.webm", "Acme GmbH")
url = GetVideoURL("http://127.0.0.1:8000", "Acme GmbH")
```

Both return the URL as a string and raise `VideoClientError` on failure
(`VideoNotFoundError` when the company is unknown). `requests` is imported lazily, so the
recorder runs without it when `--server` is not used.

### Design notes

- A new PostgreSQL connection is opened per request (`flask.g`), because psycopg2 connections
  are not thread-safe. The Apache daemon runs 2 processes with 8 threads each.
- The schema is created at startup under an advisory lock, so several Apache processes never
  create the table at the same time. If the database is not reachable yet, the service retries
  (30 attempts, 2 s apart) instead of crashing.
- `mod_wsgi` comes from the Debian package that matches the image's system Python; the
  application's own packages are installed into `/opt/venv` from `requirements.txt`.
- Video URLs are built from `request.host_url`, not from a hard-coded host.
- Uploaded files are served by Flask (`send_from_directory`). In production Apache could serve
  them directly with an `Alias /media/ /app/uploads/` directive placed before `WSGIScriptAlias`.
- File names are derived from the company name and sanitized; different company names that
  would map to the same file name get a short hash suffix so they never overwrite each other.
- Files are written to a temporary name and renamed, so a half-uploaded file is never served.

## Camtasia-style zoom effect

A zoom is a post effect: while recording, zoom events are written to a sidecar file; after
recording, ffmpeg renders a smooth zoom-in, hold and zoom-out around each point.

### Capture (qscript.py)

- **F5** toggles the zoom at the current mouse position: the first press marks the start of the
  zoom-in, the second press the start of the zoom-out (F5 does not reload the page).
- **`window.__zoomAt(x, y)`** triggers the same toggle from the scenario; the Python helper
  `ZoomAt(x, y)` calls it. Without coordinates the page's own pointer position is used.
- A short colored ring shows the toggle (green = zoom-in, orange = zoom-out).
- The default scenario zooms in while the query is typed and on the first result.
  `python recorder/capture_video.py --no-zoom` (or `ZOOM=0`) records without zoom events.
- When there is at least one event, `<name>.zoom.json` is written next to `<name>.webm`
  (never when there are no events; a stale sidecar of an earlier run is removed):

```json
{"viewport": {"width": 1280, "height": 720}, "fps": 25, "zoom_factor": 2.0, "ramp_sec": 0.5,
 "events": [{"t": 3.0, "x": 640, "y": 360, "type": "in"},
            {"t": 8.0, "x": 640, "y": 360, "type": "out"}]}
```

`t` is measured from the moment the recorded page is created (the video start). The event
time is taken from the page (`Date.now()`), so it stays exact even if the Python side handles it
a little later. The visible ring in the recorded frames showed an offset of at most about
0.1 s against these timestamps. `record_video_size` equals the viewport, so mouse pixels are video pixels.

### Post-processing (apply_zoom.py)

```bash
python service/apply_zoom.py --video video/ACME_GmbH.webm              # writes video/ACME_GmbH.zoomed.webm
python service/apply_zoom.py --video video/ACME_GmbH.webm --dry-run    # prints the ffmpeg command only
python service/apply_zoom.py --video video/ACME_GmbH.webm --ffmpeg /opt/ffmpeg/bin/ffmpeg
```

Options: `--sidecar`, `--output`, `--supersample N` (default 4). Rules:

- the crop is `iw/zoom x ih/zoom`, centered on the mouse point and clamped to the frame:
  `x = clamp(px - iw/(2*zoom), 0, iw - iw/zoom)` (same for y)
- ramps use smoothstep easing (ease-in and ease-out); the hold lasts until the next event
- every `in` is paired with the next `out`; several non-overlapping pairs are supported
  (a new zoom-in waits until the previous zoom-out has finished)
- an `in` without an `out` holds the zoom to the end of the video
- events without `type` (old sidecars) toggle in/out like F5; redundant events are ignored
- no sidecar or no events: the video is copied unchanged
- output: VP9 `.webm` with the input resolution
- zoompan crops with whole pixels, which makes the motion shake; the video is therefore scaled up
  (`--supersample`) before zoompan to get sub-pixel precision

### In the Docker stack

`ffmpeg` is installed in the image (the build fails if it lacks zoompan or libvpx-vp9). The
`worker` container (same image, shared `uploads` volume) renders the zoom in the background:

1. `POST /upload` accepts an optional `zoom_file` (the sidecar, which `UploadVideo` sends
   automatically). With zoom events the video gets `process_status = 'pending'`.
2. The worker takes pending videos (`FOR UPDATE SKIP LOCKED`), renders `<name>.zoomed.webm` and stores
   `processed_file_path`, `processed_video_url`, `processed_at` and the status `done`
   (or `failed` and `process_error`) in the `videos` table. Interrupted jobs are re-queued on start.
   If the video is re-uploaded while it is processed, the stale result is discarded.
3. The recorder waits for the result (`--process-timeout`, default 300 s) and previews the zoomed video.

| Method | Path | Purpose |
| --- | --- | --- |
| `POST` | `/jobs/<id>/process` | queue (or re-queue) the processing of a video; `202`, `409` while it is being processed |
| `GET` | `/jobs/<id>` | status, error and URLs of a job (`<id>` is the video id from `/upload` or `/videos`) |
| `GET` | `/get_processed_url?company_name=<name>` | `{"status", "processed_video_url", "error"}` |

Statuses: `none` (no zoom uploaded), `pending`, `processing`, `done`, `failed`.

## Company data import and Impressum extraction (DeepSeek)

### Import

Open [http://localhost:8000/upload_companies](http://localhost:8000/upload_companies) (a plain
HTML form) or use curl. The CSV is UTF-8, delimiter `;`, qualifier `"`:

```
URL;Company Name;Language;Country;Postcode;City;Street;HouseNo;Web
```

```bash
curl -F "file=@service/companies.csv" http://localhost:8000/upload_companies
# {"imported": 2, "updated": 0, "total_rows": 2}
curl http://localhost:8000/companies
curl "http://localhost:8000/companies?status=pending"        # or ?status=0 ... 5
curl "http://localhost:8000/companies/nutrimmun%20GmbH"
```

`Company Name` (unique key) and `Web` are required columns; `Web` may be given without a scheme.
Re-importing is idempotent: it updates only the CSV columns and never touches `status` or the
extracted fields. The `companies` table is created from `schema.sql` at startup.

### Enrichment

The script runs inside the Docker stack (the database port is not published to the host):

```bash
cp .env.example .env            # then put DEEPSEEK_API_KEY into .env (never commit it)
docker compose run --rm enrich --dry-run                    # no DeepSeek call, no DB write
docker compose run --rm enrich --company "nutrimmun GmbH"   # one company
docker compose run --rm enrich --limit 2                    # at most 2 rows
docker compose run --rm enrich                              # all rows that are not OK yet
```

Options: `--company`, `--limit N`, `--status S` (a number or `pending`), `--dry-run`, `--delay SECONDS`.
Rows with status OK are skipped unless `--company` or `--status 0` is given.
The key is read from `DEEPSEEK_API_KEY` (environment or `.env`); `DEEPSEEK_MODEL` defaults to
`deepseek-chat`. To spend as little as possible: use `--dry-run` first, work with `--company` / `--limit`,
and rely on the skipping of finished rows; every company costs at most one request (plus a retry only
when the answer is blank or not JSON).

| Status | Name | Meaning |
| --- | --- | --- |
| `NULL` | pending | imported, not processed yet |
| 0 | OK | fields detected and postcode, city, street and house number all filled |
| 1 | NO_IMPRESSUM_LINK_FOUND | no Impressum/Imprint link on the home page |
| 2 | PARSING_FAILED | no fields detected (empty JSON, blank or unparseable answer after the retries) |
| 3 | ADDRESS_INCOMPLETE | fields detected, but postcode/city/street/house number not all filled |
| 4 | ERROR | network error, HTTP 4xx/5xx, DeepSeek API error |
| 5 | NO_WEBSITE | the web column is empty |

The statuses are defined once, as the `CompanyStatus` IntEnum in `impressum.py`.

### Token optimization

The visible text (scripts, styles, nav, header, footer and forms removed) is sent unchanged when it
is at most `MAX_TEXT_CHARS` (default 8000, about 2000 tokens). A longer text is cut to the legal block:

1. **Boilerplate lines** (menus, cookie banners, "Datenschutz", "AGB", "(c) 2024", duplicate
   "Impressum" items) are dropped; a line with contact data is never dropped.
2. **Head anchor**: the first line that starts with a heading that opens the legal section
   (Impressum, Angaben gemäß § 5 TMG/DDG, Anbieter, Diensteanbieter, Imprint, ...) minus a 60-character margin.
3. **Tail anchor**: the legal data ends shortly after the last unmistakable signal (phone, VAT id,
   e-mail, HRB/HRA, Registergericht/Amtsgericht, "vertreten durch", Geschäftsführer, Verantwortlich), so the
   text is cut 400 characters after the last match. Long disclaimers ("Haftung für Inhalte",
   "Streitschlichtung", ...) repeat words like "verantwortlich"; signals after the first disclaimer
   heading are ignored as long as there is a signal before it.
4. **Verification**: the result must contain the head anchor and a signal, otherwise the whole
   text is used.
5. **Last resort**: if it is still too long, the first and the last `MAX_TEXT_CHARS/2` characters are kept.

Every company logs `before -> after chars (~tokens, saved %, strategy)`, and the run ends with a
total. Most Impressum pages are below the threshold and are sent unchanged; the cut is covered by tests
with bloated pages.

### DeepSeek call

`POST https://api.deepseek.com/chat/completions` with `response_format = json_object`, a system prompt
containing "JSON" and the exact schema, `max_tokens = 1024` and `temperature = 0`. A blank or non-JSON
answer is retried twice with a growing pause; HTTP errors are not retried. The key is only sent in the
`Authorization` header and is never logged or stored.

Not implemented: the optional Playwright fallback for pages whose Impressum link is created by JavaScript
(such a company gets status 1), and robots.txt handling (a pause of one second between requests is used).

## Tests

```bash
pip install -r requirements-dev.txt
pytest
```

The suite covers the zoom math (ramps, clamping, several and open-ended pairs, old sidecars, the copy
path), the capture helpers, the Impressum link search, the text optimization, the DeepSeek client
(JSON mode, retries, errors) and every status path of the enrichment, all without network access.
`test_ffmpeg_integration.py` renders real videos and is skipped when ffmpeg with zoompan is missing.
`test_docker_integration.py` checks the running stack (ffmpeg in the images, upload, zoom job):

```bash
docker compose up --build -d
RUN_DOCKER_TESTS=1 pytest tests/test_docker_integration.py
```

## AI browser agent: add a product to the cart and capture the checkout form

`magento_cart_agent.py` gets a text file with one URL per line (Magento shops, but also Cloudflare-protected
ones and other platforms) and, for every URL, lets an LLM agent ([Browser-Use](https://github.com/browser-use/browser-use) 1.0.6 + DeepSeek)
find its own way: classify the page, close the overlays, add a product, verify the cart and open the
checkout up to the delivery address form, which is then screenshotted. The code never branches on the
type of the URL; the agent looks at the page.

### Setup

Python 3.11+ and browser-use 1.0.6 are required. Use a separate virtual environment for the agent (the
other tools of this project also run on older Pythons):

```bash
python3.12 -m venv .venv-agent && source .venv-agent/bin/activate
pip install -r requirements.txt
python -m playwright install chromium        # or skip it and use --channel chrome / msedge
```

Put the key into `.env` (`cp .env.example .env`, then `DEEPSEEK_API_KEY=...`); the file is ignored by Git.

### Run

```bash
python agent/magento_cart_agent.py --urls agent/urls.txt --preflight-only   # Cloudflare + platform check, no LLM, no cost
python agent/magento_cart_agent.py --urls agent/urls.txt                    # the full agent run, every URL
python agent/magento_cart_agent.py --urls agent/urls.txt --stop-on-success --max-steps 30
python agent/magento_cart_agent.py --urls agent/urls.txt --channel chrome   # the installed Chrome instead of Playwright's Chromium
```

Main options (each also exists as `MAGENTO_*` environment variable, see `.env.example`):
`--urls`, `--llm auto|deepseek|openai|anthropic|google`, `--model`, `--api-key`, `--cdp-port`,
`--profile-dir`, `--channel chrome|msedge`, `--executable-path`, `--headless`, `--proxy scheme://[user:pass@]host[:port]`,
`--user-agent`, `--cookies file.json`, `--stealth-js file.js`, `--no-stealth`, `--max-steps`, `--timeout`,
`--stop-on-success`, `--screenshot-dir`, `--output`, `--env-file`, `--preflight-only`, `--skip-non-magento`, `--debug`.
Lines without a scheme are normalized (`samenfest.de` -> `https://samenfest.de`); blank lines and `#` comments are ignored.

### What it does

1. **Launcher**: one Playwright persistent context (the temporary profile is removed afterwards unless `--profile-dir`
   is given) with `--remote-debugging-port` and `--remote-allow-origins=*`, optional proxy, user agent, stealth script
   and cookies. The script polls `/json/version` until the browser answers.
2. **CDP bridge**: `Browser(cdp_url=..., keep_alive=True)` hands that port to Browser-Use, so the agent drives the very
   browser (and cookies/localStorage) that was launched; one browser serves all URLs, one agent per URL.
3. **Preflight (no LLM)**: the page is opened and checked. Cloudflare markers: title "Just a moment..." / "Attention
   Required", `#challenge-form` / `#challenge-running`, HTTP 403/429/503 with `server: cloudflare` / `cf-ray`,
   `cf-mitigated`, `__cf_bm` / `cf_clearance` cookies. A challenge or Cloudflare 403 is recorded as
   `blocked_cloudflare` (with the markers) and the agent is not started, so no steps are wasted; a harmless
   `__cf_bm` cookie only sets `cloudflare: true`. The platform (Magento, Shopify, WooCommerce, Shopware, JTL, ...) is
   detected from the HTML, JS globals and the meta generator. Unreachable sites are recorded as `unreachable`.
4. **Agent**: the prompt (`build_task`) makes it inspect the page, close overlays ("Alle akzeptieren" preferred), add a
   product, call `verify_magento_cart` and go to the checkout without filling the form.
5. **Custom tool `verify_magento_cart`**: Browser-Use 1.0 passes no page to custom tools, so the tool connects to the
   shared browser over CDP itself and reads `localStorage['mage-cache-storage']` from the open pages of the
   **current site only** (www./subdomains allowed). Older tabs of earlier URLs hold their own carts and are ignored.
   It returns `{"in_cart", "summary_count", "items_count", "subtotal", "items"}`; on a non-Magento shop it honestly
   reports `in_cart: false` with a "platform mismatch" note.
6. **Ground truth**: after every agent run the script reads the cart itself; the agent's own verdict is not trusted.
7. **Screenshot**: the script (not the agent) finds the checkout page of the site (`checkout|onepage|kasse|cassa`) and saves
   `checkout_screenshots/<NN>_<domain>.png`.

### Results

`cart_results.json` (written after every URL) has, per URL: `url`, `platform`, `cloudflare`, `cloudflare_markers`,
`status`, `agent_success`, `error`, `final_result`, `agent_report`, `cart`, `screenshot`, `duration_s`.

| status | meaning |
| --- | --- |
| `success` | the cart was verified by the script and the checkout screenshot was saved |
| `cart_verified_no_checkout` | the cart is verified, but no checkout page was found for the screenshot |
| `blocked_cloudflare` | a Cloudflare challenge / CAPTCHA / 403 was seen; the markers are in `error` |
| `non_magento` | another platform (see `platform`); a missing `mage-cache-storage` is a platform mismatch, not a failed add |
| `cart_not_verified` | the agent finished, but the cart is empty or unreadable |
| `unreachable` | the site did not load (DNS, timeout, ...) |
| `error` | the agent failed or timed out |

### Notes

- DeepSeek is used through the model string `deepseek:deepseek-flash` (override with `--model`), not through
  `ChatOpenAI(base_url=...)`, because DeepSeek's thinking mode rejects a forced `tool_choice` and Browser-Use's
  pydantic-ai provider handles that. Screenshots are not sent to DeepSeek (`use_vision=False`).
- `--preflight-only` and `--skip-non-magento` save tokens: they never start the agent. By default the agent also runs on
  non-Magento shops, as the task describes, and the script only records the platform.
- Cloudflare is detected, not bypassed. The script does not try to solve a CAPTCHA.
- The agent logic of this file was tested with real Chromium over CDP and mock shops, with a fake agent in place of
  Browser-Use/DeepSeek (see `tests/test_magento_agent.py`); the first real run may need small adjustments to the
  Browser-Use release (`pip install browser-use==1.0.6`, Python 3.11+).

## Recording the address entry with the QWFV extension

`recorder/capture_address_video.py` walks the `companies` table and, for every company without a video, records a short
screencast of the postal-address entry on that shop's checkout, with the QWFV address-autofill Chrome extension doing its
work and the mouse pointer and clicks highlighted.

### One-time setup

```bash
pip install -r requirements.txt                 # Playwright >= 1.59 (page.screencast)
python -m playwright install chromium           # the bundled Chromium (Chrome/Edge cannot side-load extensions)
python recorder/capture_address_video.py --install-only
```

`--install-only` downloads `qwfv-integration-chrome-extension-1.0.0.zip` and unpacks it into
`extensions/qwfv-integration-chrome-extension-1.0.0/` (the folder must contain `manifest.json`; unpack the zip by
hand into that folder if you prefer).

The tool runs on your machine, not in Docker: the extension needs a headed browser. It reaches PostgreSQL through the
port that `docker-compose.yml` publishes on localhost only. Put this into `.env` (the DeepSeek key is used only when a
missing address has to be read from the Impressum):

```
DB_HOST=127.0.0.1
DB_PORT=5433
DEEPSEEK_API_KEY=...
```

Start the stack (`docker compose up -d`; the web service receives the uploads), then run:

```bash
python recorder/capture_address_video.py --company "ACME GmbH"      # one company
python recorder/capture_address_video.py --limit 3                  # a batch
python recorder/capture_address_video.py --stop-on-first            # stop after the first recorded video
```

Options (each also as `QWFV_*` variable, see `.env.example`): `--company`, `--limit`, `--extension-dir`, `--profile-dir`,
`--server`, `--video-dir`, `--width/--height`, `--stop-on-first`, `--output`, `--env-file`, `--force` (also companies that
already have a video), `--no-impressum-fallback`, `--hold-seconds`, `--option-selector`.

### Chrome profile and the extension

Chromium loads an extension only from a persistent profile, so the whole session (cart, checkout, recording) runs in one
`launch_persistent_context(user_data_dir, headless=False, args=["--disable-extensions-except=...", "--load-extension=..."])`
of the Chromium bundled with Playwright. `user_data_dir` is the "Chrome profile": by default a temporary directory that is
removed afterwards (a clean state each run); pass `--profile-dir .chrome-profile` to keep it. After launching, the tool
looks for the extension's `chrome-extension://<id>` service worker, prints the id and stops with an error if there is none.

### What it does for every company

1. selects companies without a video (`videos` row missing or without `video_url`), in id order;
2. if `postcode`, `city`, `street` or `house_no` is empty, runs the Impressum extraction of Task 3 and fills only the empty
   columns (a non-empty column is never overwritten); if the address stays incomplete the row gets status 3
   (`ADDRESS_INCOMPLETE`) and is skipped;
3. opens the website, closes the overlays, puts a product into the cart and opens the checkout address form
   (`recorder/checkout_flow.py`, standard Magento 2 markup, Cloudflare is detected and reported);
4. starts `page.screencast` exactly when the form is visible (`show_actions(cursor="pointer")` draws the pointer and
   highlights the clicks);
5. country = Deutschland (confirmed), real click into the postcode field and the postcode; polls for the city autofill;
   if the city is empty it is typed letter by letter (500-700 ms after every letter, the suggestion list is checked each time)
   and selected with a mouse click; the street is typed and selected the same way; the house number is appended after the
   street separated by a blank (or typed into a separate house-number field);
6. stops the recording, uploads it (`POST /upload`, so the company now has a video) and updates the database.

The order is never submitted and no other field (email, name, phone) is touched. A recording is uploaded only when the
whole entry completed, so a failed attempt is retried by the next run.

The suggestion list is rendered by the extension, so its markup is a constant: `Selectors.options` in
`recorder/address_entry.py` (`[role="option"]`, `[role="listbox"] li`, ...), with a generic fallback that looks for a visible
element below the input whose text equals the target value. If the extension uses different markup, inspect it once in
DevTools and pass it with `--option-selector "div.my-list > div"` (or `QWFV_OPTION_SELECTOR`).

### Results

`address_results.json` (written after every company): `company_name`, `status`, `video_path`, `video_url`,
`address_source` (`db` or `impressum`), `address`, `country`, `city_autofilled`, `city_selected`, `street_suggested`,
`house_number`, `extension_id`, `error`, `steps`.

| status | meaning |
| --- | --- |
| `recorded` | the entry completed, the video is uploaded |
| `address_incomplete` | the address could not be completed (status 3 in the database) |
| `no_website` | the web column is empty (status 5) |
| `blocked_cloudflare` | the shop is protected by a Cloudflare challenge |
| `checkout_not_reached` | no product / cart / checkout form could be reached |
| `entry_failed` | the form was reached, but the scenario failed (the local video is kept, nothing is uploaded) |
| `upload_failed` | the video was recorded, but the upload failed |
| `error` | any other failure (for example a transient error while reading the Impressum) |

The cart and checkout part is the deterministic Playwright version of Task 4; the Browser-Use agent is not used here.

## Input format

`input.csv` is UTF-8, delimiter `;`, field qualifier `"`. The header is fixed:

```
URL;Company Name;Language;Country;Postcode;City;Street;HouseNo
"https://duckduckgo.com";"Acme GmbH";"de";"DE";"10115";"Berlin";"Invalidenstrasse";"12"
```

The search query is built from the city: `Magento developer in <city>`.

## API

```python
import qscript

qscript.PATH_TO_VIDEO_FOLDER = "./video"   # global, can be overridden

path = qscript.CaptureVideo_Magento(
    url, company_name, language, country, postcode, city, street, house_no
)
# -> absolute path to the .webm file, or None on failure
```

All parameters are strings. `language` and `country` set the browser locale,
`postcode`, `city`, `street`, `house_no` are shown in the first callout and
`city` is used in the search query.

## How it works

1. A Chromium context is created with `record_video_dir` and `record_video_size` (1280x720).
2. An init script (`context.add_init_script`) injects the cursor, the highlight, the ripple
   and the callout into every page. The cursor position is kept in `sessionStorage` and is
   re-synced from Python after each navigation.
3. Python moves the real mouse with `page.mouse.move` along a quadratic Bezier curve with
   ease-in-out timing; the injected cursor follows the `mousemove` events.
4. Clicks use real `mouse.down()` / `mouse.up()`, so default actions (focus, form submit,
   link navigation) work.
5. After the search the script polls for the first result, because results are rendered
   client-side and can take a long time. Errors caused by the destroyed JS context are ignored.
6. The context is closed to finalize the video, then the file is renamed to
   `<company_name>.webm`.

## Configuration

Constants at the top of `qscript.py`:

| Name | Meaning |
| --- | --- |
| `PATH_TO_VIDEO_FOLDER` | Output folder (default `./video`) |
| `VIEWPORT` | Viewport and video size (default 1280x720) |
| `HEADLESS` | Environment variable: `1` runs without a window (default: window is shown) |
| `RESULTS_TIMEOUT_S` | How long to wait for search results (default 60 s) |
| `SEL_SEARCH_BOX`, `SEL_SEARCH_BUTTON`, `SEL_FIRST_RESULT` | DuckDuckGo selectors |

## Troubleshooting

- **`command not found: python` or `pip` on macOS** - activate the virtual environment first
  (`source .venv/bin/activate`) or use `python3` / `pip3`.
- **`search results did not appear within 60 s`** - DuckDuckGo may show a bot check or the
  markup may have changed. A screenshot `debug_<company>.png` is saved to the video folder
  together with the page URL and title. Watch the browser window to see what happens, or try
  again later / from another network.
- **DuckDuckGo error page `418` / "blocked the request as automated traffic"** - the site
  detected automation. The script already runs headless mode as full Chromium
  (`channel="chromium"`, needs Playwright 1.49+). If it still happens, wait a few minutes,
  switch network, or set `BROWSER_CHANNEL=chrome` to use an installed Google Chrome.
- **Bot check (CAPTCHA) on the results page** - DuckDuckGo may show a challenge instead of results.
  In the default (window) mode the script waits up to 3 minutes while you solve it in the browser window,
  then continues. With `HEADLESS=1` it fails with a clear message.
- **Selectors stopped working** - update the `SEL_*` constants in `qscript.py`.
- **`UPLOAD FAILED: ... Connection refused`** - the web service is not running or the `--server`
  address is wrong. Start it with `docker compose up` and use the same host and port.
- **`port is already allocated` on `docker compose up`** - port 8000 is busy; set `WEB_PORT=8080` in `.env`.
- **`password authentication failed` in the `web` logs** - `DB_PASSWORD` was changed after the
  database volume had been created; run `docker compose down -v` to recreate it.
- **`PREVIEW FAILED`** - the preview needs a visible browser window (`headless=False`), so it
  cannot run on a machine without a display.

## Known limitations

- Fixed pauses (`time.sleep`) are used to make the video readable; they are not tuned for speed.
- The scenario is written for DuckDuckGo and depends on its current markup.
- There are no automatic retries when a row fails; the failed row is reported and skipped.
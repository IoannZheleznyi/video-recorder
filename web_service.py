"""web_service.py - Flask video web service backed by PostgreSQL.

In Docker the service runs under Apache + mod_wsgi (see Dockerfile and
video_service.wsgi). For local development it can also be started directly:

    DB_HOST=localhost DB_NAME=videos DB_USER=video_user DB_PASSWORD=... python web_service.py

Database settings come only from environment variables:
    DB_HOST, DB_NAME, DB_USER, DB_PASSWORD (required), DB_PORT (default 5432)
    DB_CONNECT_ATTEMPTS, DB_CONNECT_DELAY - how long to wait for the database
    at startup (defaults: 30 attempts, 2 seconds apart)

Endpoints:
    POST /upload                       multipart: file + company_name (upsert)
    GET  /get_video_url?company_name=  returns the video URL, 404 if unknown
    GET  /media/<filename>             serves an uploaded video
    GET  /videos                       lists all records

Videos are stored on disk in ./uploads next to this file; the database keeps
only the company name, the file path and the URL.
"""
import csv
import hashlib
import io
import json
import mimetypes
import os
import re
import time
import uuid
from urllib.parse import quote

import psycopg2
import psycopg2.extras
from flask import Flask, g, jsonify, render_template_string, request, send_from_directory

import apply_zoom
from impressum import status_name

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
UPLOAD_DIR = os.path.join(BASE_DIR, "uploads")
SCHEMA_FILE = os.path.join(BASE_DIR, "schema.sql")

ALLOWED_EXTENSIONS = {".webm", ".mp4", ".mov", ".mkv", ".m4v", ".ogv"}
DEFAULT_EXTENSION = ".webm"
MAX_UPLOAD_BYTES = 500 * 1024 * 1024
SCHEMA_LOCK_ID = 727274
MAX_ZOOM_FILE_BYTES = 1024 * 1024

SCHEMA = """
CREATE TABLE IF NOT EXISTS videos (
    id SERIAL PRIMARY KEY,
    company_name TEXT NOT NULL UNIQUE,
    file_path TEXT NOT NULL,
    video_url TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    zoom_file_path TEXT,
    process_status TEXT NOT NULL DEFAULT 'none',
    process_error TEXT,
    process_base_url TEXT,
    processed_file_path TEXT,
    processed_video_url TEXT,
    processed_at TIMESTAMPTZ
)
"""

MIGRATIONS = [
    "ALTER TABLE videos ADD COLUMN IF NOT EXISTS zoom_file_path TEXT",
    "ALTER TABLE videos ADD COLUMN IF NOT EXISTS process_status TEXT NOT NULL DEFAULT 'none'",
    "ALTER TABLE videos ADD COLUMN IF NOT EXISTS process_error TEXT",
    "ALTER TABLE videos ADD COLUMN IF NOT EXISTS process_base_url TEXT",
    "ALTER TABLE videos ADD COLUMN IF NOT EXISTS processed_file_path TEXT",
    "ALTER TABLE videos ADD COLUMN IF NOT EXISTS processed_video_url TEXT",
    "ALTER TABLE videos ADD COLUMN IF NOT EXISTS processed_at TIMESTAMPTZ",
]

UPSERT_SQL = """
INSERT INTO videos (company_name, file_path, video_url, zoom_file_path,
                    process_status, process_base_url)
VALUES (%s, %s, %s, %s, %s, %s)
ON CONFLICT (company_name) DO UPDATE SET
    file_path = EXCLUDED.file_path,
    video_url = EXCLUDED.video_url,
    zoom_file_path = EXCLUDED.zoom_file_path,
    process_status = EXCLUDED.process_status,
    process_base_url = EXCLUDED.process_base_url,
    process_error = NULL,
    processed_file_path = NULL,
    processed_video_url = NULL,
    processed_at = NULL,
    updated_at = NOW()
RETURNING id
"""

mimetypes.add_type("video/webm", ".webm")

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = MAX_UPLOAD_BYTES
app.json.ensure_ascii = False


def _env(name, default=None):
    value = os.environ.get(name, default)
    if value is None or value == "":
        raise RuntimeError("Environment variable %s is not set." % name)
    return value


def _connect():
    return psycopg2.connect(
        host=_env("DB_HOST"),
        port=int(_env("DB_PORT", "5432")),
        dbname=_env("DB_NAME"),
        user=_env("DB_USER"),
        password=_env("DB_PASSWORD"),
        connect_timeout=10,
    )


def connect_with_retry():
    """Connect to PostgreSQL, waiting until the database accepts connections."""
    attempts = int(os.environ.get("DB_CONNECT_ATTEMPTS", "30"))
    delay = float(os.environ.get("DB_CONNECT_DELAY", "2"))
    last_error = None
    for attempt in range(1, attempts + 1):
        try:
            return _connect()
        except psycopg2.OperationalError as exc:
            last_error = exc
            print("[web_service] database is not ready (attempt %d/%d): %s"
                  % (attempt, attempts, str(exc).strip()), flush=True)
            time.sleep(delay)
    raise last_error


def get_db():
    """One PostgreSQL connection per request (psycopg2 connections are not thread-safe)."""
    if "db" not in g:
        g.db = _connect()
    return g.db


def get_cursor():
    return get_db().cursor(cursor_factory=psycopg2.extras.RealDictCursor)


@app.teardown_appcontext
def close_db(exc):
    db = g.pop("db", None)
    if db is not None:
        db.close()


def init_storage():
    """Create uploads/ and the videos table if they are missing.

    An advisory lock keeps several Apache worker processes from creating the
    table at the same moment.
    """
    os.makedirs(UPLOAD_DIR, exist_ok=True)
    conn = connect_with_retry()
    try:
        with conn:
            with conn.cursor() as cur:
                cur.execute("SELECT pg_advisory_xact_lock(%s)", (SCHEMA_LOCK_ID,))
                cur.execute(SCHEMA)
                for statement in MIGRATIONS:
                    cur.execute(statement)
                with open(SCHEMA_FILE, encoding="utf-8") as handle:
                    cur.execute(handle.read())
    finally:
        conn.close()


def error_response(message, status):
    return jsonify({"error": message}), status


def remove_file(path):
    if path:
        try:
            os.remove(path)
        except OSError:
            pass


def isoformat(value):
    return value.isoformat() if value is not None else None


def make_video_url(filename):
    """Build the public URL from the current request, never from a fixed host."""
    return request.host_url + "media/" + quote(filename)


def build_filename(cur, company_name, extension):
    """File name derived from the company name, unique per company."""
    stem = re.sub(r"[^\w.-]+", "_", company_name, flags=re.UNICODE).strip("._")
    stem = stem[:100] or "video"
    if stem.endswith(".zoomed"):
        stem += "_"
    filename = stem + extension
    cur.execute(
        "SELECT company_name FROM videos WHERE file_path = %s",
        (os.path.join(UPLOAD_DIR, filename),),
    )
    owner = cur.fetchone()
    if owner is not None and owner["company_name"] != company_name:
        digest = hashlib.sha1(company_name.encode("utf-8")).hexdigest()[:8]
        filename = "%s_%s%s" % (stem, digest, extension)
    return filename


@app.errorhandler(404)
def not_found(exc):
    return error_response("Not found.", 404)


@app.errorhandler(413)
def too_large(exc):
    return error_response("Uploaded file is too large.", 413)


@app.errorhandler(psycopg2.OperationalError)
def database_unavailable(exc):
    return error_response("Database is not available.", 503)


@app.route("/upload", methods=["POST"])
def upload_video():
    upload = request.files.get("file")
    company_name = (request.form.get("company_name") or "").strip()

    if upload is None or not upload.filename:
        return error_response("Field 'file' with a video file is required.", 400)
    if not company_name:
        return error_response("Field 'company_name' is required.", 400)

    extension = os.path.splitext(upload.filename)[1].lower() or DEFAULT_EXTENSION
    if extension not in ALLOWED_EXTENSIONS:
        return error_response(
            "Unsupported file type '%s'. Allowed: %s."
            % (extension, ", ".join(sorted(ALLOWED_EXTENSIONS))),
            400,
        )

    zoom_bytes = None
    zoom_upload = request.files.get("zoom_file")
    if zoom_upload is not None and zoom_upload.filename:
        raw = zoom_upload.read(MAX_ZOOM_FILE_BYTES + 1)
        if len(raw) > MAX_ZOOM_FILE_BYTES:
            return error_response("Zoom file is too large.", 400)
        try:
            plan = apply_zoom.parse_sidecar(json.loads(raw.decode("utf-8")))
        except ValueError as exc:
            return error_response("Invalid zoom file: %s" % exc, 400)
        if plan.events:
            zoom_bytes = raw

    db = get_db()
    with get_cursor() as cur:
        filename = build_filename(cur, company_name, extension)
    db.commit()

    file_path = os.path.join(UPLOAD_DIR, filename)
    video_url = make_video_url(filename)

    os.makedirs(UPLOAD_DIR, exist_ok=True)
    temp_path = "%s.%s.part" % (file_path, uuid.uuid4().hex)
    try:
        upload.save(temp_path)
        os.replace(temp_path, file_path)
    except OSError as exc:
        if os.path.exists(temp_path):
            os.remove(temp_path)
        return error_response("Could not store the file: %s" % exc, 500)

    zoom_path = apply_zoom.sidecar_path_for(file_path)
    if zoom_bytes is not None:
        try:
            with open(zoom_path, "wb") as handle:
                handle.write(zoom_bytes)
        except OSError as exc:
            return error_response("Could not store the zoom file: %s" % exc, 500)
    else:
        remove_file(zoom_path)
        zoom_path = None
    status = "pending" if zoom_bytes is not None else "none"
    base_url = request.host_url if zoom_bytes is not None else None

    try:
        with get_cursor() as cur:
            cur.execute(
                "SELECT file_path, zoom_file_path, processed_file_path "
                "FROM videos WHERE company_name = %s", (company_name,)
            )
            previous = cur.fetchone()
            cur.execute(UPSERT_SQL, (company_name, file_path, video_url,
                                     zoom_path, status, base_url))
            video_id = cur.fetchone()["id"]
        db.commit()
    except psycopg2.OperationalError:
        raise
    except psycopg2.Error as exc:
        db.rollback()
        return error_response("Database error: %s" % exc, 500)

    if previous is not None:
        if previous["file_path"] != file_path:
            remove_file(previous["file_path"])
        if previous["zoom_file_path"] not in (None, zoom_path):
            remove_file(previous["zoom_file_path"])
        remove_file(previous["processed_file_path"])

    return jsonify({
        "id": video_id,
        "company_name": company_name,
        "video_url": video_url,
        "process_status": status,
    })


@app.route("/get_video_url", methods=["GET"])
def get_video_url():
    company_name = (request.args.get("company_name") or "").strip()
    if not company_name:
        return error_response("Query parameter 'company_name' is required.", 400)

    with get_cursor() as cur:
        cur.execute(
            "SELECT company_name, file_path FROM videos WHERE company_name = %s",
            (company_name,),
        )
        row = cur.fetchone()
    if row is None:
        return error_response("Company '%s' was not found." % company_name, 404)

    return jsonify({
        "company_name": row["company_name"],
        "video_url": make_video_url(os.path.basename(row["file_path"])),
    })


def job_payload(row):
    return {
        "id": row["id"],
        "company_name": row["company_name"],
        "status": row["process_status"],
        "error": row["process_error"],
        "video_url": make_video_url(os.path.basename(row["file_path"])),
        "processed_video_url": row["processed_video_url"],
        "processed_at": isoformat(row["processed_at"]),
    }


JOB_COLUMNS = (
    "id, company_name, file_path, process_status, process_error, "
    "processed_video_url, processed_at"
)


@app.route("/jobs/<int:video_id>/process", methods=["POST"])
def start_processing(video_id):
    """Queue (or re-queue) the zoom processing of a video; the worker picks it up."""
    with get_cursor() as cur:
        cur.execute(
            "UPDATE videos SET process_status = 'pending', process_error = NULL, "
            "process_base_url = %s WHERE id = %s AND process_status <> 'processing' "
            "RETURNING id",
            (request.host_url, video_id),
        )
        queued = cur.fetchone()
        exists = queued is not None
        if not exists:
            cur.execute("SELECT id FROM videos WHERE id = %s", (video_id,))
            exists = cur.fetchone() is not None
    get_db().commit()
    if not exists:
        return error_response("Video %d was not found." % video_id, 404)
    if queued is None:
        return error_response("Video %d is being processed right now." % video_id, 409)
    return jsonify({"id": video_id, "status": "pending"}), 202


@app.route("/jobs/<int:video_id>", methods=["GET"])
def get_job(video_id):
    with get_cursor() as cur:
        cur.execute("SELECT %s FROM videos WHERE id = %%s" % JOB_COLUMNS, (video_id,))
        row = cur.fetchone()
    if row is None:
        return error_response("Video %d was not found." % video_id, 404)
    return jsonify(job_payload(row))


@app.route("/get_processed_url", methods=["GET"])
def get_processed_url():
    company_name = (request.args.get("company_name") or "").strip()
    if not company_name:
        return error_response("Query parameter 'company_name' is required.", 400)
    with get_cursor() as cur:
        cur.execute("SELECT %s FROM videos WHERE company_name = %%s" % JOB_COLUMNS,
                    (company_name,))
        row = cur.fetchone()
    if row is None:
        return error_response("Company '%s' was not found." % company_name, 404)
    return jsonify({
        "company_name": row["company_name"],
        "status": row["process_status"],
        "error": row["process_error"],
        "processed_video_url": row["processed_video_url"],
    })


CSV_COLUMNS = {
    "Company Name": "company_name",
    "Language": "language",
    "Country": "country",
    "Postcode": "postcode",
    "City": "city",
    "Street": "street",
    "HouseNo": "house_no",
    "Web": "web",
}
CSV_REQUIRED_HEADERS = ("Company Name", "Web")

COMPANY_COLUMNS = (
    "id, company_name, language, country, postcode, city, street, house_no, web, status, "
    "impressum_url, legal_name, postal_address, handelsregister, vat_number, phone, email, "
    "responsible_person, raw_json, created_at, updated_at"
)

COMPANY_UPSERT_SQL = """
INSERT INTO companies (company_name, language, country, postcode, city, street, house_no, web)
VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
ON CONFLICT (company_name) DO UPDATE SET
    language = EXCLUDED.language,
    country = EXCLUDED.country,
    postcode = EXCLUDED.postcode,
    city = EXCLUDED.city,
    street = EXCLUDED.street,
    house_no = EXCLUDED.house_no,
    web = EXCLUDED.web,
    updated_at = NOW()
"""

UPLOAD_COMPANIES_PAGE = """<!doctype html>
<html lang="en">
<head><meta charset="utf-8"><title>Upload companies</title></head>
<body>
<h1>Upload companies (CSV)</h1>
<p>UTF-8, delimiter <code>;</code>, qualifier <code>"</code>. Columns:
<code>URL;Company Name;Language;Country;Postcode;City;Street;HouseNo;Web</code></p>
<form method="post" action="/upload_companies" enctype="multipart/form-data">
  <input type="file" name="file" accept=".csv,text/csv" required>
  <button type="submit">Upload</button>
</form>
<p><a href="/companies">Show the stored companies (JSON)</a></p>
</body>
</html>
"""


def company_json(row):
    item = dict(row)
    item["created_at"] = isoformat(item["created_at"])
    item["updated_at"] = isoformat(item["updated_at"])
    item["status_name"] = status_name(item["status"])
    return item


@app.route("/upload_companies", methods=["GET"])
def upload_companies_form():
    return render_template_string(UPLOAD_COMPANIES_PAGE)


@app.route("/upload_companies", methods=["POST"])
def upload_companies():
    """Import / update companies from a CSV; enrichment results are never touched."""
    upload = request.files.get("file")
    if upload is None or not upload.filename:
        return error_response("Field 'file' with a CSV file is required.", 400)
    try:
        text = upload.read().decode("utf-8-sig")
    except UnicodeDecodeError:
        return error_response("The CSV file must be UTF-8 encoded.", 400)

    reader = csv.DictReader(io.StringIO(text), delimiter=";", quotechar='"')
    headers = reader.fieldnames or []
    missing = [name for name in CSV_REQUIRED_HEADERS if name not in headers]
    if missing:
        return error_response("Missing CSV column(s): %s." % ", ".join(missing), 400)

    imported = updated = skipped = total = 0
    db = get_db()
    try:
        with get_cursor() as cur:
            for row in reader:
                total += 1
                values = {column: (row.get(header) or "").strip() or None
                          for header, column in CSV_COLUMNS.items()}
                if not values["company_name"]:
                    skipped += 1
                    continue
                cur.execute("SELECT 1 FROM companies WHERE company_name = %s",
                            (values["company_name"],))
                exists = cur.fetchone() is not None
                cur.execute(COMPANY_UPSERT_SQL, tuple(values[c] for c in CSV_COLUMNS.values()))
                if exists:
                    updated += 1
                else:
                    imported += 1
        db.commit()
    except psycopg2.OperationalError:
        raise
    except psycopg2.Error as exc:
        db.rollback()
        return error_response("Database error: %s" % exc, 500)

    result = {"imported": imported, "updated": updated, "total_rows": total}
    if skipped:
        result["skipped"] = skipped
    return jsonify(result)


@app.route("/companies", methods=["GET"])
def list_companies():
    sql = "SELECT %s FROM companies" % COMPANY_COLUMNS
    params = []
    status = (request.args.get("status") or "").strip().lower()
    if status in ("null", "pending"):
        sql += " WHERE status IS NULL"
    elif status:
        if not status.lstrip("-").isdigit():
            return error_response("Query parameter 'status' must be a number or 'pending'.", 400)
        sql += " WHERE status = %s"
        params.append(int(status))
    sql += " ORDER BY id"
    with get_cursor() as cur:
        cur.execute(sql, params)
        rows = cur.fetchall()
    return jsonify([company_json(row) for row in rows])


@app.route("/companies/<path:company_name>", methods=["GET"])
def get_company(company_name):
    with get_cursor() as cur:
        cur.execute("SELECT %s FROM companies WHERE company_name = %%s" % COMPANY_COLUMNS,
                    (company_name,))
        row = cur.fetchone()
    if row is None:
        return error_response("Company '%s' was not found." % company_name, 404)
    return jsonify(company_json(row))


@app.route("/media/<filename>", methods=["GET"])
def media(filename):
    return send_from_directory(UPLOAD_DIR, filename)


@app.route("/videos", methods=["GET"])
def list_videos():
    with get_cursor() as cur:
        cur.execute(
            "SELECT id, company_name, file_path, video_url, created_at, updated_at, "
            "process_status, processed_video_url, processed_at "
            "FROM videos ORDER BY id"
        )
        rows = cur.fetchall()
    result = []
    for row in rows:
        item = dict(row)
        item["created_at"] = item["created_at"].isoformat()
        item["updated_at"] = item["updated_at"].isoformat()
        item["processed_at"] = isoformat(item["processed_at"])
        result.append(item)
    return jsonify(result)


init_storage()


if __name__ == "__main__":
    host = os.environ.get("FLASK_HOST", "0.0.0.0")
    port = int(os.environ.get("FLASK_PORT", "8000"))
    app.run(host=host, port=port, threaded=True)
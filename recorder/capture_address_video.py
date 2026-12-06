#!/usr/bin/env python3
"""capture_address_video.py - records the postal-address entry on a Magento checkout with the
QWFV address-autofill extension.

For every company of the PostgreSQL table `companies` that has no video yet:

  1. makes sure postcode / city / street / house_no exist (missing ones come from the Impressum,
     Task 3; a non-empty column is never overwritten; no address -> status 3 and skip),
  2. opens the website, puts a product into the cart and reaches the checkout address form
     (deterministic Playwright version of Task 4),
  3. starts the screencast exactly when the form is visible (mouse pointer + click highlighting),
  4. runs the address scenario (address_entry.py): country, postcode, city autofill / letters,
     street letters, house number,
  5. stops the recording, uploads it (POST /upload) and updates the database.

The whole session runs inside ONE headed Playwright persistent context, because Chromium only
loads an extension from a persistent profile (launch_persistent_context + --load-extension).

Usage:
    python recorder/capture_address_video.py --install-only          # download + unpack the extension
    python recorder/capture_address_video.py --company "ACME GmbH"
    python recorder/capture_address_video.py --limit 3 --stop-on-first

Settings come from the command line, environment variables (QWFV_*, DB_*, DEEPSEEK_API_KEY) or a .env file.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sys
import tempfile
import time
import urllib.request
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional
from urllib.parse import urlparse

HERE = Path(__file__).resolve().parent
for _folder in (HERE, HERE.parent / "service", HERE.parent / "agent"):
    if _folder.is_dir() and str(_folder) not in sys.path:
        sys.path.insert(0, str(_folder))

EXTENSION_URL = "https://download.qaddress.com/test/qwfv-integration-chrome-extension-1.0.0.zip"
DEFAULT_EXTENSION_DIR = "extensions/qwfv-integration-chrome-extension-1.0.0"
ADDRESS_COLUMNS = ("postcode", "city", "street", "house_no")

STATUS_RECORDED = "recorded"
STATUS_ADDRESS_INCOMPLETE = "address_incomplete"
STATUS_BLOCKED = "blocked_cloudflare"
STATUS_NO_WEBSITE = "no_website"
STATUS_CHECKOUT_FAILED = "checkout_not_reached"
STATUS_ENTRY_FAILED = "entry_failed"
STATUS_UPLOAD_FAILED = "upload_failed"
STATUS_ERROR = "error"

# Task 3 status codes written to companies.status
DB_STATUS_OK = 0
DB_STATUS_ADDRESS_INCOMPLETE = 3
DB_STATUS_NO_WEBSITE = 5


@dataclass
class Options:
    company: Optional[str] = None
    limit: Optional[int] = None
    extension_dir: str = DEFAULT_EXTENSION_DIR
    profile_dir: Optional[str] = None
    server: str = "http://127.0.0.1:8000"
    video_dir: str = "address_videos"
    width: int = 1280
    height: int = 720
    stop_on_first: bool = False
    output: str = "address_results.json"
    force: bool = False
    install_extension: bool = False
    install_only: bool = False
    no_impressum_fallback: bool = False
    hold_seconds: float = 2.5
    option_selector: Optional[str] = None


# --------------------------------------------------------------------------- database layer


def build_selection_query(company: Optional[str], limit: Optional[int], force: bool):
    """Companies without a video: no videos row, or a row without a video_url."""
    conditions, params = [], []
    if not force:
        conditions.append("(v.company_name IS NULL OR v.video_url IS NULL OR v.video_url = '')")
    if company:
        conditions.append("c.company_name = %s")
        params.append(company)
    sql = "SELECT c.* FROM companies c LEFT JOIN videos v ON v.company_name = c.company_name"
    if conditions:
        sql += " WHERE " + " AND ".join(conditions)
    sql += " ORDER BY c.id"
    if limit:
        sql += " LIMIT %s"
        params.append(limit)
    return sql, params


def select_companies(connect: Callable, company=None, limit=None, force=False) -> list:
    import psycopg2.extras

    sql, params = build_selection_query(company, limit, force)
    conn = connect()
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(sql, params)
            return [dict(row) for row in cur.fetchall()]
    finally:
        conn.close()


def missing_address_fields(row: dict) -> list:
    return [column for column in ADDRESS_COLUMNS if not str(row.get(column) or "").strip()]


def merge_address(row: dict, parts: dict) -> dict:
    """Values for the empty address columns only; non-empty columns are never overwritten."""
    return {column: str(parts[column]).strip() for column in missing_address_fields(row)
            if str(parts.get(column) or "").strip()}


def fill_address_columns(connect: Callable, company_id: int, values: dict) -> None:
    """Write the given address columns; the CASE keeps every column that is already non-empty."""
    columns = [column for column in ADDRESS_COLUMNS if column in values]
    if not columns:
        return
    assignments = ", ".join(
        "%s = CASE WHEN %s IS NULL OR %s = '' THEN %%s ELSE %s END" % (c, c, c, c) for c in columns)
    sql = "UPDATE companies SET %s, updated_at = NOW() WHERE id = %%s" % assignments
    conn = connect()
    try:
        with conn:
            with conn.cursor() as cur:
                cur.execute(sql, [values[c] for c in columns] + [company_id])
    finally:
        conn.close()


def set_company_status(connect: Callable, company_id: int, status: Optional[int]) -> None:
    """Set the Task 3 status code (None only touches updated_at)."""
    conn = connect()
    try:
        with conn:
            with conn.cursor() as cur:
                if status is None:
                    cur.execute("UPDATE companies SET updated_at = NOW() WHERE id = %s", (company_id,))
                else:
                    cur.execute("UPDATE companies SET status = %s, updated_at = NOW() WHERE id = %s",
                                (int(status), company_id))
    finally:
        conn.close()


@dataclass
class AddressOutcome:
    source: str
    complete: bool
    row: dict
    error: Optional[str] = None
    transient: bool = False


def ensure_address(row: dict, connect: Callable, enrich_fn: Optional[Callable], save_fn: Optional[Callable],
                   log: Callable[[str], None] = lambda message: None) -> AddressOutcome:
    """Complete the four address columns, from the Impressum if needed (Task 3)."""
    import impressum
    from impressum import CompanyStatus

    missing = missing_address_fields(row)
    if not missing:
        return AddressOutcome("db", True, row)
    log("address columns missing: %s" % ", ".join(missing))
    if enrich_fn is None:
        return AddressOutcome("db", False, row, "address incomplete and the Impressum fallback is not available "
                                               "(set DEEPSEEK_API_KEY or remove --no-impressum-fallback)")

    outcome = enrich_fn(row)
    if outcome.status is not None and save_fn is not None:
        save_fn(connect, row["id"], outcome)
    data = outcome.fields.get("raw_json") or {}
    fill = merge_address(row, impressum.address_parts(data))
    if fill:
        fill_address_columns(connect, row["id"], fill)
    updated = dict(row)
    updated.update(fill)

    if not missing_address_fields(updated):
        set_company_status(connect, row["id"], DB_STATUS_OK)
        log("address completed from the Impressum: %s" % ", ".join(sorted(fill)))
        return AddressOutcome("impressum", True, updated)
    if outcome.status in (CompanyStatus.OK, CompanyStatus.ADDRESS_INCOMPLETE, CompanyStatus.PARSING_FAILED):
        set_company_status(connect, row["id"], DB_STATUS_ADDRESS_INCOMPLETE)
    transient = outcome.status == CompanyStatus.ERROR
    return AddressOutcome("impressum", False, updated,
                          "the address could not be completed (%s)" % (outcome.reason or "no data"), transient)


# --------------------------------------------------------------------------- extension and browser


def validate_extension_dir(path: str | os.PathLike) -> Path:
    folder = Path(path).expanduser().resolve()
    if not (folder / "manifest.json").is_file():
        raise FileNotFoundError(
            "%s does not contain manifest.json. Download and unpack the QWFV extension first "
            "(python recorder/capture_address_video.py --install-extension) or pass --extension-dir." % folder)
    return folder


def install_extension(target: str | os.PathLike, url: str = EXTENSION_URL,
                      opener: Callable = urllib.request.urlopen) -> Path:
    """Download the zip and unpack it so that <target>/manifest.json exists."""
    target = Path(target).expanduser()
    target.mkdir(parents=True, exist_ok=True)
    archive = target.parent / (target.name + ".zip")
    with opener(url) as response, open(archive, "wb") as handle:
        shutil.copyfileobj(response, handle)
    with tempfile.TemporaryDirectory() as scratch:
        with zipfile.ZipFile(archive) as bundle:
            bundle.extractall(scratch)
        manifests = sorted(Path(scratch).rglob("manifest.json"), key=lambda p: len(p.parts))
        if not manifests:
            raise RuntimeError("the downloaded archive contains no manifest.json")
        source = manifests[0].parent
        for item in source.iterdir():
            destination = target / item.name
            if destination.is_dir():
                shutil.rmtree(destination)
            elif destination.exists():
                destination.unlink()
            shutil.move(str(item), str(destination))
    archive.unlink(missing_ok=True)
    return validate_extension_dir(target)


def extension_id_from_url(url: str) -> Optional[str]:
    parsed = urlparse(url)
    return parsed.netloc if parsed.scheme == "chrome-extension" and parsed.netloc else None


def detect_extension_id(context, wait_ms: int = 10000) -> Optional[str]:
    """chrome-extension://<id> of the loaded extension (Manifest V3 service worker or V2 background page)."""
    workers = list(context.service_workers)
    if not workers:
        try:
            workers = [context.wait_for_event("serviceworker", timeout=wait_ms)]
        except Exception:
            workers = []
    for worker in workers:
        found = extension_id_from_url(worker.url)
        if found:
            return found
    for page in list(getattr(context, "background_pages", [])):
        found = extension_id_from_url(page.url)
        if found:
            return found
    return None


def launch_context(playwright, opts: Options, extension_dir: Path):
    """Headed persistent context of the bundled Chromium with the unpacked extension."""
    temp_profile = not opts.profile_dir
    profile_dir = opts.profile_dir or tempfile.mkdtemp(prefix="qwfv_profile_")
    context = playwright.chromium.launch_persistent_context(
        profile_dir,
        headless=False,
        args=["--disable-extensions-except=%s" % extension_dir, "--load-extension=%s" % extension_dir],
        viewport={"width": opts.width, "height": opts.height},
        locale="de-DE",
    )
    return context, profile_dir, temp_profile


# --------------------------------------------------------------------------- one company


def safe_name(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9.-]+", "_", text).strip("_") or "company"


def video_path_for(video_dir: str | os.PathLike, index: int, company_name: str) -> Path:
    return Path(video_dir) / ("%02d_%s.webm" % (index, safe_name(company_name)))


def new_record(row: dict) -> dict:
    return {"company_name": row["company_name"], "status": None, "video_path": None, "video_url": None,
            "address_source": None, "address": None, "country": None, "city_autofilled": None,
            "city_selected": None, "street_suggested": None, "house_number": None,
            "extension_id": None, "error": None, "steps": []}


@dataclass
class Run:
    opts: Options
    context: Any
    connect: Callable
    enrich_fn: Optional[Callable]
    save_fn: Optional[Callable]
    upload_fn: Callable
    checkout_fn: Callable
    entry_fn: Callable
    extension_id: Optional[str]
    selectors: Any = None
    log: Callable[[str], None] = print


def record_screencast(page, path: Path, opts: Options, entry_fn: Callable, address, log, selectors):
    """Start the screencast when the form is visible, run the scenario, stop. Returns the entry result."""
    path.parent.mkdir(parents=True, exist_ok=True)
    page.screencast.show_actions(cursor="pointer", duration=700)
    page.screencast.start(path=str(path), size={"width": opts.width, "height": opts.height})
    try:
        result = entry_fn(page, address, selectors, log)
        page.wait_for_timeout(int(opts.hold_seconds * 1000))
    finally:
        page.screencast.stop()
    return result


def process_company(index: int, row: dict, run: Run) -> dict:
    """Everything for one company; failures are recorded, never raised."""
    import impressum
    from address_entry import Address

    record = new_record(row)
    record["extension_id"] = run.extension_id
    log = lambda message: (record["steps"].append(message), run.log("    " + message))

    try:
        outcome = ensure_address(row, run.connect, run.enrich_fn, run.save_fn, log)
        record["address_source"] = outcome.source
        row = outcome.row
        record["address"] = {column: row.get(column) for column in ADDRESS_COLUMNS}
        if not outcome.complete:
            record.update(status=STATUS_ERROR if outcome.transient else STATUS_ADDRESS_INCOMPLETE,
                          error=outcome.error)
            return record

        try:
            url = impressum.normalize_url(row.get("web"))
        except ValueError as exc:
            record.update(status=STATUS_ERROR, error=str(exc))
            return record
        if url is None:
            set_company_status(run.connect, row["id"], DB_STATUS_NO_WEBSITE)
            record.update(status=STATUS_NO_WEBSITE, error="the web column is empty")
            return record

        run.context.clear_cookies()
        for old in list(run.context.pages)[1:]:
            try:
                old.close()
            except Exception:
                pass
        page = run.context.new_page()
        checkout = run.checkout_fn(page, url, log)
        if not checkout.ok:
            record.update(status=STATUS_BLOCKED if checkout.status == "blocked_cloudflare" else STATUS_CHECKOUT_FAILED,
                          error=checkout.error)
            return record

        video_path = video_path_for(run.opts.video_dir, index, row["company_name"])
        address = Address(postcode=str(row["postcode"]).strip(), city=str(row["city"]).strip(),
                          street=str(row["street"]).strip(), house_no=str(row["house_no"]).strip())
        entry = record_screencast(page, video_path, run.opts, run.entry_fn, address, log, run.selectors)
        record.update(video_path=str(video_path), country=entry.country_value, city_autofilled=entry.city_autofilled,
                      city_selected=entry.city_selected, street_suggested=entry.street_suggested,
                      house_number=entry.house_no_mode)
        if not entry.completed:
            record.update(status=STATUS_ENTRY_FAILED, error=entry.error or "the address entry did not complete")
            return record

        try:
            record["video_url"] = run.upload_fn(str(video_path), row["company_name"])
        except Exception as exc:
            record.update(status=STATUS_UPLOAD_FAILED, error="%s: %s" % (exc.__class__.__name__, exc))
            return record
        set_company_status(run.connect, row["id"], None)
        record["status"] = STATUS_RECORDED
    except Exception as exc:
        record.update(status=STATUS_ERROR, error="%s: %s" % (exc.__class__.__name__, str(exc).splitlines()[0][:200]))
    return record


def write_results(path: str | os.PathLike, records: list) -> None:
    Path(path).write_text(json.dumps(records, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def run_all(rows: list, run: Run) -> list:
    records: list = []
    for index, row in enumerate(rows, start=1):
        run.log("[%d/%d] %s" % (index, len(rows), row["company_name"]))
        record = process_company(index, row, run)
        records.append(record)
        write_results(run.opts.output, records)
        run.log("    -> %s%s" % (record["status"], " | %s" % record["video_url"] if record["video_url"] else
                                 (" | %s" % record["error"] if record["error"] else "")))
        if run.opts.stop_on_first and record["status"] == STATUS_RECORDED:
            run.log("--stop-on-first: stopping after the first recorded video")
            break
    return records


# --------------------------------------------------------------------------- CLI


def load_env_file(path: str = ".env") -> None:
    """Minimal .env reader; variables that are already set are kept."""
    if not os.path.isfile(path):
        return
    with open(path, encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                key, value = line.split("=", 1)
                os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


def _env(name: str, default: Any = None) -> Any:
    value = os.environ.get(name)
    return default if value in (None, "") else value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Record the address entry with the QWFV extension on the checkout of every company without a video.")
    parser.add_argument("--env-file", default=".env")
    parser.add_argument("--company", default=_env("QWFV_COMPANY"), help="process only this company")
    parser.add_argument("--limit", type=int, default=_env("QWFV_LIMIT"), help="process at most N companies")
    parser.add_argument("--extension-dir", default=_env("QWFV_EXTENSION_DIR", DEFAULT_EXTENSION_DIR),
                        help="unpacked extension folder (must contain manifest.json)")
    parser.add_argument("--profile-dir", default=_env("QWFV_PROFILE_DIR"),
                        help="Chrome profile (default: a temporary one that is removed afterwards)")
    parser.add_argument("--server", default=_env("QWFV_SERVER", "http://127.0.0.1:8000"),
                        help="web service base URL for POST /upload")
    parser.add_argument("--video-dir", default=_env("QWFV_VIDEO_DIR", "address_videos"))
    parser.add_argument("--width", type=int, default=int(_env("QWFV_WIDTH", 1280)))
    parser.add_argument("--height", type=int, default=int(_env("QWFV_HEIGHT", 720)))
    parser.add_argument("--stop-on-first", action="store_true", help="stop after the first recorded video")
    parser.add_argument("--output", default=_env("QWFV_OUTPUT", "address_results.json"))
    parser.add_argument("--force", action="store_true", help="also record companies that already have a video")
    parser.add_argument("--install-extension", action="store_true",
                        help="download and unpack the QWFV extension into --extension-dir, then continue")
    parser.add_argument("--install-only", action="store_true",
                        help="download and unpack the extension, then exit")
    parser.add_argument("--no-impressum-fallback", action="store_true",
                        help="do not use DeepSeek to complete a missing address")
    parser.add_argument("--hold-seconds", type=float, default=2.5, help="seconds to keep recording after the last step")
    parser.add_argument("--option-selector", default=_env("QWFV_OPTION_SELECTOR"),
                        help="CSS selector of the extension's suggestion options (comma separated, tried first)")
    return parser


def parse_options(argv: Optional[list] = None) -> Options:
    pre = argparse.ArgumentParser(add_help=False)
    pre.add_argument("--env-file", default=".env")
    pre_args, _ = pre.parse_known_args(argv)
    load_env_file(pre_args.env_file)
    values = vars(build_parser().parse_args(argv))
    values.pop("env_file", None)
    return Options(**values)


def main(argv: Optional[list] = None) -> int:
    opts = parse_options(argv)
    from playwright.sync_api import sync_playwright

    try:
        if (opts.install_extension or opts.install_only) and not (Path(opts.extension_dir) / "manifest.json").is_file():
            print("Downloading the extension to %s ..." % opts.extension_dir)
            install_extension(opts.extension_dir)
        extension_dir = validate_extension_dir(opts.extension_dir)
    except Exception as exc:
        print("ERROR: %s" % exc, file=sys.stderr)
        return 2
    if opts.install_only:
        print("The extension is ready: %s" % extension_dir)
        return 0

    from address_entry import Selectors, run_address_entry
    import checkout_flow
    import enrich_companies
    import impressum
    from video_client import UploadVideo
    from web_service import connect_with_retry

    selectors = Selectors()
    if opts.option_selector:
        custom = tuple(part.strip() for part in opts.option_selector.split(",") if part.strip())
        selectors = Selectors(options=custom + Selectors().options)

    rows = select_companies(connect_with_retry, opts.company, opts.limit, opts.force)
    if not rows:
        print("No companies without a video%s." % (" (company %r not found or already has one)" % opts.company
                                                   if opts.company else ""))
        return 0

    enrich_fn = None
    api_key = os.environ.get("DEEPSEEK_API_KEY", "").strip()
    if api_key and not opts.no_impressum_fallback:
        import requests
        session = requests.Session()
        fetch = lambda url: impressum.fetch_page(url, session)
        llm = lambda text: impressum.extract_with_deepseek(text, api_key, model=impressum.DEEPSEEK_MODEL, session=session)
        enrich_fn = lambda row: enrich_companies.enrich_one(row, fetch, llm, delay=1.0)

    playwright = sync_playwright().start()
    context = profile_dir = None
    temp_profile = False
    try:
        context, profile_dir, temp_profile = launch_context(playwright, opts, extension_dir)
        extension_id = detect_extension_id(context)
        if not extension_id:
            print("ERROR: the QWFV extension did not load (no chrome-extension:// service worker). Check that "
                  "--extension-dir contains manifest.json and that the browser is the bundled headed Chromium.",
                  file=sys.stderr)
            return 3
        print("Extension loaded: chrome-extension://%s" % extension_id)

        run = Run(opts=opts, context=context, connect=connect_with_retry, enrich_fn=enrich_fn,
                  save_fn=enrich_companies.save_outcome,
                  upload_fn=lambda path, name: UploadVideo(opts.server, path, name),
                  checkout_fn=checkout_flow.reach_checkout,
                  entry_fn=lambda page, address, sel, log: run_address_entry(page, address, sel, log),
                  extension_id=extension_id, selectors=selectors)
        records = run_all(rows, run)
        counts: dict = {}
        for record in records:
            counts[record["status"]] = counts.get(record["status"], 0) + 1
        print("Results: %s" % opts.output)
        print("Summary: %s" % ", ".join("%s=%d" % item for item in sorted(counts.items())))
        return 0
    finally:
        if context is not None:
            try:
                context.close()
            except Exception:
                pass
        if temp_profile and profile_dir:
            shutil.rmtree(profile_dir, ignore_errors=True)
        playwright.stop()


if __name__ == "__main__":
    sys.exit(main())
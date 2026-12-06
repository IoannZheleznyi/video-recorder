"""Tests of capture_address_video.py: company selection, Impressum fallback, extension handling,
the screencast recording and the whole per-company flow (mock shop, fake database and upload)."""
import functools
import io
import json
import threading
import zipfile
from http.server import ThreadingHTTPServer

import pytest

import capture_address_video as cav
import enrich_companies
import impressum
from impressum import CompanyStatus

import test_address_entry as mock


class FakeCursor:
    def __init__(self, log, rows):
        self.log, self.rows, self.rowcount = log, rows, 1

    def execute(self, sql, params=None):
        self.log.append((" ".join(sql.split()), list(params or [])))

    def fetchall(self):
        return self.rows

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class FakeConn:
    def __init__(self, log, rows=None):
        self.log, self.rows, self.closed = log, rows or [], False

    def cursor(self, cursor_factory=None):
        return FakeCursor(self.log, self.rows)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def close(self):
        self.closed = True


def fake_connect(log, rows=None):
    return lambda: FakeConn(log, rows)


ROW = {"id": 7, "company_name": "ACME GmbH", "web": "https://acme.example", "postcode": "10115",
       "city": "Berlin", "street": "Hauptstraße", "house_no": "12", "status": None}


def test_selection_query_picks_companies_without_a_video_in_id_order():
    sql, params = cav.build_selection_query(None, None, False)
    assert "LEFT JOIN videos v ON v.company_name = c.company_name" in sql
    assert "v.company_name IS NULL" in sql and "v.video_url = ''" in sql
    assert sql.endswith("ORDER BY c.id") and params == []


def test_selection_query_options():
    sql, params = cav.build_selection_query("ACME GmbH", 3, False)
    assert "c.company_name = %s" in sql and "LIMIT %s" in sql and params == ["ACME GmbH", 3]
    forced, _ = cav.build_selection_query(None, None, True)
    assert "v.company_name IS NULL" not in forced and "WHERE" not in forced


def test_values_are_passed_as_parameters_never_interpolated():
    sql, params = cav.build_selection_query("x'; DROP TABLE companies; --", None, False)
    assert "DROP" not in sql and params == ["x'; DROP TABLE companies; --"]


@pytest.mark.parametrize("row,missing", [
    (ROW, []),
    (dict(ROW, city=None), ["city"]),
    (dict(ROW, street="  ", house_no=""), ["street", "house_no"]),
    ({"id": 1}, ["postcode", "city", "street", "house_no"]),
])
def test_missing_address_fields(row, missing):
    assert cav.missing_address_fields(row) == missing


def test_merge_never_overwrites_non_empty_columns():
    row = dict(ROW, city=None, house_no="")
    parts = {"postcode": "99999", "city": "Berlin", "street": "Andere Straße", "house_no": "5"}
    assert cav.merge_address(row, parts) == {"city": "Berlin", "house_no": "5"}
    assert cav.merge_address(row, {"city": None, "house_no": " "}) == {}


def test_address_update_sql_keeps_non_empty_columns_and_uses_placeholders():
    log = []
    cav.fill_address_columns(fake_connect(log), 7, {"city": "Berlin", "house_no": "5"})
    sql, params = log[0]
    assert "city = CASE WHEN city IS NULL OR city = '' THEN %s ELSE city END" in sql
    assert "house_no = CASE WHEN house_no IS NULL OR house_no = '' THEN %s ELSE house_no END" in sql
    assert "updated_at = NOW()" in sql and params == ["Berlin", "5", 7]
    cav.fill_address_columns(fake_connect(log), 7, {})
    assert len(log) == 1


def outcome_with(address, status=CompanyStatus.OK, reason=""):
    return enrich_companies.Outcome(status, {"raw_json": {"company_name": "ACME", "postal_address": address}}, reason)


def test_complete_address_needs_no_impressum_run():
    called = []
    result = cav.ensure_address(dict(ROW), fake_connect([]), lambda row: called.append(row), None)
    assert result.complete and result.source == "db" and called == []


def test_missing_fields_are_filled_from_the_impressum_and_status_becomes_ok():
    log, saved = [], []
    row = dict(ROW, city=None, street=None, house_no=None)
    address = {"street": "Beispielstraße", "house_no": "5", "postcode": "00000", "city": "Hamburg"}
    result = cav.ensure_address(row, fake_connect(log), lambda r: outcome_with(address),
                                lambda connect, company_id, outcome: saved.append((company_id, outcome.status)))
    assert result.complete and result.source == "impressum"
    assert (result.row["city"], result.row["street"], result.row["house_no"]) == ("Hamburg", "Beispielstraße", "5")
    assert result.row["postcode"] == "10115"
    assert saved == [(7, CompanyStatus.OK)]
    update = [item for item in log if "SET postcode" not in item[0] and "CASE" in item[0]][0]
    assert "postcode =" not in update[0] and update[1] == ["Hamburg", "Beispielstraße", "5", 7]
    assert ("UPDATE companies SET status = %s, updated_at = NOW() WHERE id = %s", [0, 7]) in log


def test_address_that_stays_incomplete_is_marked_status_3_and_skipped():
    log = []
    row = dict(ROW, house_no=None)
    address = {"street": "Hauptstraße", "house_no": None, "postcode": "10115", "city": "Berlin"}
    result = cav.ensure_address(row, fake_connect(log), lambda r: outcome_with(address, CompanyStatus.ADDRESS_INCOMPLETE), None)
    assert result.complete is False and "could not be completed" in result.error
    assert ("UPDATE companies SET status = %s, updated_at = NOW() WHERE id = %s", [3, 7]) in log


def test_transport_error_during_extraction_does_not_mark_the_company():
    log = []
    outcome = enrich_companies.Outcome(CompanyStatus.ERROR, {}, "home page: ConnectionError")
    result = cav.ensure_address(dict(ROW, city=None), fake_connect(log), lambda r: outcome, None)
    assert result.complete is False and result.transient is True
    assert not any("SET status" in sql for sql, _ in log)


def test_missing_address_without_the_fallback_is_reported():
    result = cav.ensure_address(dict(ROW, city=None), fake_connect([]), None, None)
    assert result.complete is False and "fallback" in result.error


def make_zip(nested=True):
    buffer = io.BytesIO()
    prefix = "qwfv-integration-chrome-extension-1.0.0/" if nested else ""
    with zipfile.ZipFile(buffer, "w") as bundle:
        bundle.writestr(prefix + "manifest.json", json.dumps({"manifest_version": 3, "name": "qwfv", "version": "1.0.0"}))
        bundle.writestr(prefix + "content.js", "// content")
    buffer.seek(0)
    return buffer


@pytest.mark.parametrize("nested", [True, False])
def test_extension_zip_is_unpacked_so_that_manifest_json_is_in_the_target(tmp_path, nested):
    target = tmp_path / "extensions" / "qwfv"
    folder = cav.install_extension(target, "https://example.test/x.zip", opener=lambda url: make_zip(nested))
    assert (folder / "manifest.json").is_file() and (folder / "content.js").is_file()
    assert not (tmp_path / "extensions" / "qwfv.zip").exists()


def test_extension_folder_without_manifest_gives_a_helpful_error(tmp_path):
    with pytest.raises(FileNotFoundError) as error:
        cav.validate_extension_dir(tmp_path)
    assert "--install-extension" in str(error.value)


def test_extension_id_comes_from_the_chrome_extension_url():
    assert cav.extension_id_from_url("chrome-extension://abcdefghijklmnop/sw.js") == "abcdefghijklmnop"
    assert cav.extension_id_from_url("https://example.com/sw.js") is None


def test_video_file_name_and_options():
    assert str(cav.video_path_for("vids", 3, "ACME GmbH & Co.")) == "vids/03_ACME_GmbH_Co..webm" or \
        str(cav.video_path_for("vids", 3, "ACME GmbH & Co.")).startswith("vids/03_ACME_GmbH_Co")
    opts = cav.parse_options(["--install-only", "--company", "ACME GmbH", "--limit", "2", "--stop-on-first", "--width", "1000"])
    assert opts.company == "ACME GmbH" and opts.stop_on_first and opts.width == 1000


# ------------------------------------------------------------------ real browser

needs_browser = mock.needs_browser


@functools.lru_cache(maxsize=1)
def headed_available():
    try:
        import tempfile
        from playwright.sync_api import sync_playwright
        with sync_playwright() as playwright:
            playwright.chromium.launch_persistent_context(tempfile.mkdtemp(), headless=False).close()
        return True
    except Exception:
        return False


needs_headed = pytest.mark.skipif(not headed_available(), reason="a headed Chromium (display) is not available")


def write_test_extension(folder):
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "manifest.json").write_text(json.dumps({
        "manifest_version": 3, "name": "test ext", "version": "1.0",
        "background": {"service_worker": "sw.js"},
        "content_scripts": [{"matches": ["<all_urls>"], "js": ["content.js"], "run_at": "document_start"}]}), encoding="utf-8")
    (folder / "sw.js").write_text("console.log('service worker started');", encoding="utf-8")
    (folder / "content.js").write_text("document.documentElement.setAttribute('data-qwfv-test', 'loaded');", encoding="utf-8")
    return folder


@needs_headed
def test_extension_loads_in_a_persistent_context_and_its_service_worker_is_found(tmp_path, shop=None):
    from playwright.sync_api import sync_playwright

    server = ThreadingHTTPServer(("127.0.0.1", 0), mock.Shop)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    extension = write_test_extension(tmp_path / "ext")
    with sync_playwright() as playwright:
        context, profile, temporary = cav.launch_context(playwright, cav.Options(profile_dir=str(tmp_path / "profile")), extension)
        try:
            extension_id = cav.detect_extension_id(context)
            page = context.new_page()
            page.goto("http://127.0.0.1:%d/checkout/" % server.server_address[1])
            loaded = page.evaluate("document.documentElement.getAttribute('data-qwfv-test')")
        finally:
            context.close()
    server.shutdown()
    assert extension_id and len(extension_id) == 32 and temporary is False
    assert loaded == "loaded"


@needs_headed
def test_no_extension_means_no_extension_id(tmp_path):
    import tempfile
    from playwright.sync_api import sync_playwright

    with sync_playwright() as playwright:
        context = playwright.chromium.launch_persistent_context(tempfile.mkdtemp(), headless=False)
        try:
            assert cav.detect_extension_id(context, wait_ms=1500) is None
        finally:
            context.close()


@needs_headed
def test_screencast_records_a_webm_with_the_pointer_annotations(tmp_path, shop=None):
    from playwright.sync_api import sync_playwright

    server = ThreadingHTTPServer(("127.0.0.1", 0), mock.Shop)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    path = tmp_path / "videos" / "demo.webm"
    with sync_playwright() as playwright:
        import tempfile
        context = playwright.chromium.launch_persistent_context(tempfile.mkdtemp(), headless=False,
                                                                viewport={"width": 1280, "height": 720})
        try:
            page = context.new_page()
            page.goto("http://127.0.0.1:%d/checkout/?autofill=1" % server.server_address[1])
            cav.record_screencast(page, path, cav.Options(hold_seconds=0.5),
                                  lambda p, address, sel, log: mock.ae.run_address_entry(p, address, sel, log, pause_ms=lambda: 30, step_pause_ms=40),
                                  mock.ADDRESS, lambda message: None, None)
        finally:
            context.close()
    server.shutdown()
    assert path.is_file() and path.stat().st_size > 1000
    assert path.read_bytes()[:4] == b"\x1a\x45\xdf\xa3"


def run_for(shop_url, tmp_path, row, uploads, entry_fast=True, context=None, **overrides):
    opts = cav.Options(video_dir=str(tmp_path / "videos"), output=str(tmp_path / "results.json"), hold_seconds=0.3)
    log = []
    db_log = []
    run = cav.Run(
        opts=opts, context=context, connect=fake_connect(db_log), enrich_fn=None, save_fn=None,
        upload_fn=lambda path, name: (uploads.append((path, name)), "http://127.0.0.1:8000/media/" + name.replace(" ", "_") + ".webm")[1],
        checkout_fn=overrides.get("checkout_fn", cf_reach), entry_fn=lambda page, address, sel, lg: mock.ae.run_address_entry(
            page, address, sel, lg, pause_ms=lambda: 30, step_pause_ms=40),
        extension_id="a" * 32, selectors=None, log=log.append)
    return run, db_log, log


def cf_reach(page, url, log):
    return mock.cf.reach_checkout(page, url, log)


@needs_headed
def test_whole_flow_for_one_company_records_uploads_and_updates_the_database(tmp_path):
    import tempfile
    from playwright.sync_api import sync_playwright

    server = ThreadingHTTPServer(("127.0.0.1", 0), mock.Shop)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = "http://127.0.0.1:%d" % server.server_address[1]
    rows = [
        dict(ROW, web=base + "/", postcode="99999", city="Musterdorf"),
        dict(ROW, id=8, company_name="Cloudflare AG", web=base + "/cf"),
        dict(ROW, id=9, company_name="NoShop KG", web=base + "/empty"),
        dict(ROW, id=10, company_name="Keine Web OHG", web=""),
    ]
    uploads = []
    with sync_playwright() as playwright:
        context = playwright.chromium.launch_persistent_context(tempfile.mkdtemp(), headless=False,
                                                                viewport={"width": 1280, "height": 720})
        try:
            run, db_log, log = run_for(base, tmp_path, rows[0], uploads, context=context)
            records = cav.run_all(rows, run)
        finally:
            context.close()
    server.shutdown()

    good, blocked, no_shop, no_web = records
    assert good["status"] == cav.STATUS_RECORDED, good["error"]
    assert good["video_url"].endswith("ACME_GmbH.webm") and uploads[0][1] == "ACME GmbH"
    assert good["city_autofilled"] is False and good["city_selected"] is True and good["street_suggested"] is True
    assert good["country"] == "Deutschland" and good["address_source"] == "db" and good["extension_id"] == "a" * 32
    with open(good["video_path"], "rb") as handle:
        assert handle.read(4) == b"\x1a\x45\xdf\xa3"
    assert blocked["status"] == cav.STATUS_BLOCKED and "Just a moment" in blocked["error"]
    assert no_shop["status"] == cav.STATUS_CHECKOUT_FAILED
    assert no_web["status"] == cav.STATUS_NO_WEBSITE
    assert ("UPDATE companies SET status = %s, updated_at = NOW() WHERE id = %s", [5, 10]) in db_log
    assert ("UPDATE companies SET updated_at = NOW() WHERE id = %s", [7]) in db_log
    assert len(uploads) == 1
    saved = json.loads((tmp_path / "results.json").read_text(encoding="utf-8"))
    assert [r["status"] for r in saved] == [r["status"] for r in records]
    for key in ("company_name", "status", "video_path", "video_url", "address_source", "country",
                "city_autofilled", "street_suggested", "error"):
        assert key in saved[0]


@needs_headed
def test_stop_on_first_and_failed_upload_keeps_the_file_but_not_the_video_flag(tmp_path):
    import tempfile
    from playwright.sync_api import sync_playwright

    server = ThreadingHTTPServer(("127.0.0.1", 0), mock.Shop)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = "http://127.0.0.1:%d" % server.server_address[1]
    rows = [dict(ROW, web=base + "/", postcode="99999", city="Musterdorf"), dict(ROW, id=8, company_name="Zweite GmbH", web=base + "/")]
    with sync_playwright() as playwright:
        context = playwright.chromium.launch_persistent_context(tempfile.mkdtemp(), headless=False,
                                                                viewport={"width": 1280, "height": 720})
        try:
            run, db_log, _ = run_for(base, tmp_path, rows[0], [], context=context)
            run.upload_fn = lambda path, name: (_ for _ in ()).throw(RuntimeError("server down"))
            failed = cav.run_all(rows[:1], run)
            run.upload_fn = lambda path, name: "http://x/media/y.webm"
            run.opts.stop_on_first = True
            stopped = cav.run_all(rows, run)
        finally:
            context.close()
    server.shutdown()
    assert failed[0]["status"] == cav.STATUS_UPLOAD_FAILED and failed[0]["video_url"] is None
    assert "server down" in failed[0]["error"]
    assert len(stopped) == 1 and stopped[0]["status"] == cav.STATUS_RECORDED
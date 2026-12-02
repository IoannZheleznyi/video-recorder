"""Tests of magento_cart_agent.py: pure logic, plus real Chromium over CDP with local mock shops.

The Browser-Use agent itself (and DeepSeek) is replaced by a fake agent here, so no API key and
no network access are needed. The browser tests are skipped when Chromium cannot be launched.
"""
import asyncio
import functools
import json
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

import magento_cart_agent as mca
from magento_cart_agent import AgentOutcome, Hooks, Options, Preflight


def run(coro):
    return asyncio.run(coro)


def test_bare_domains_get_https():
    assert mca.normalize_url("raumluft-shop.de") == "https://raumluft-shop.de"
    assert mca.normalize_url("  www.shop.de/path ") == "https://www.shop.de/path"
    assert mca.normalize_url("http://shop.de") == "http://shop.de"
    assert mca.normalize_url("https://shop.de") == "https://shop.de"


def test_url_file_ignores_blank_lines_comments_and_duplicates(tmp_path):
    path = tmp_path / "urls.txt"
    path.write_text("# my shops\n\nsamenfest.de\n  https://www.semilac.de/  \n#skipped.de\nsamenfest.de\n",
                    encoding="utf-8")
    assert mca.read_urls(path) == ["https://samenfest.de", "https://www.semilac.de/"]


@pytest.mark.parametrize("page,current,expected", [
    ("https://www.shop.de/cart", "https://shop.de", True),
    ("https://shop.de/checkout", "https://www.shop.de/start", True),
    ("https://checkout.shop.de/", "https://shop.de", True),
    ("https://shop.de", "https://shop.de", True),
    ("https://other-shop.de/", "https://shop.de", False),
    ("https://notshop.de/", "https://shop.de", False),
    ("about:blank", "https://shop.de", False),
    ("https://shop.de", "", False),
])
def test_host_matching_allows_www_and_subdomains_only(page, current, expected):
    assert mca.host_matches(page, current) is expected


def test_proxy_parsing():
    assert mca.parse_proxy(None) is None
    assert mca.parse_proxy("http://proxy.example:3128") == {"server": "http://proxy.example:3128"}
    assert mca.parse_proxy("socks5://user:p%40ss@10.0.0.1:1080") == {
        "server": "socks5://10.0.0.1:1080", "username": "user", "password": "p@ss"}
    assert mca.parse_proxy("proxy.example:8080") == {"server": "http://proxy.example:8080"}


@pytest.mark.parametrize("raw,in_cart,summary,items", [
    ({"found": True, "cart": {"summary_count": 1, "items": [{"name": "Seeds"}], "subtotalAmount": 4.5}}, True, 1, 1),
    ({"found": True, "cart": {"summary_count": 0, "items": []}}, False, 0, 0),
    ({"found": True, "cart": {"summary_count": 0, "items": [{"name": "x"}]}}, True, 0, 1),
    ({"found": True, "cart": {"summary_count": "3"}}, True, 3, 0),
    ({"found": True, "cart": {"items_count": 2}}, True, 0, 2),
    ({"found": True, "cart": None}, False, 0, 0),
])
def test_cart_normalization(raw, in_cart, summary, items):
    state = mca.normalize_cart(raw, "https://shop.de/")
    assert state["found"] is True
    assert (state["in_cart"], state["summary_count"], state["items_count"]) == (in_cart, summary, items)


def test_missing_storage_is_a_platform_mismatch_note_not_a_failure_of_the_add():
    for raw in (None, {"found": False}, "garbage"):
        state = mca.normalize_cart(raw)
        assert state["found"] is False and state["in_cart"] is False
        assert "not Magento" in state["note"] or "probably not Magento" in state["note"]


@pytest.mark.parametrize("html,dom,platform", [
    ('<script type="text/x-magento-init">{}</script>', {}, "magento"),
    ("<div data-mage-init='{}'></div>", {}, "magento"),
    ("", {"magento": True}, "magento"),
    ('<link href="https://cdn.shopify.com/s/files/x.css">', {"shopify": True}, "shopify"),
    ("<p>Powered by Shopify</p>", {}, "shopify"),
    ('<link href="/wp-content/plugins/woocommerce/a.css"><body class="woocommerce">', {}, "woocommerce"),
    ('<script src="/bundles/storefront/js/a.js"></script>', {"shopware": True}, "shopware"),
    ('<meta name="generator" content="Shopware 6">', {"generator": "Shopware 6"}, "shopware"),
    ('<link href="/templates/NOVA/jtl-shop.css">', {}, "jtl"),
    ("<html><body>Hello</body></html>", {}, "unknown"),
])
def test_platform_detection(html, dom, platform):
    assert mca.detect_platform(html, dom)[0] == platform


def test_shopify_markers_do_not_make_a_shop_magento():
    html = "<html><link href='https://cdn.shopify.com/a.css'>/static/version12345/ ...</html>"
    assert mca.detect_platform(html, {"shopify": True})[0] == "shopify"


def test_cloudflare_challenge_page_is_blocked_with_its_markers():
    result = mca.detect_cloudflare(200, {"Server": "cloudflare", "CF-RAY": "1"}, title="Just a moment...",
                                   challenge_element=True, cookie_names=["__cf_bm"])
    assert result["blocked"] and result["protected"]
    text = " ".join(result["markers"])
    assert "Just a moment" in text and "#challenge-form" in text and "__cf_bm" in text


@pytest.mark.parametrize("kwargs", [
    {"status": 403, "headers": {"server": "cloudflare"}},
    {"status": 503, "headers": {"cf-ray": "abc"}},
    {"status": 200, "title": "Attention Required! | Cloudflare"},
    {"status": 200, "headers": {"cf-mitigated": "challenge"}},
    {"status": 200, "challenge_element": True},
])
def test_cloudflare_block_signals(kwargs):
    assert mca.detect_cloudflare(**kwargs)["blocked"] is True


def test_cloudflare_cookie_alone_is_protection_not_a_block():
    result = mca.detect_cloudflare(200, {"server": "cloudflare"}, title="Home", cookie_names=["__cf_bm"])
    assert result["protected"] is True and result["blocked"] is False


def test_plain_403_without_cloudflare_is_not_reported_as_cloudflare():
    result = mca.detect_cloudflare(403, {"server": "nginx"}, title="Forbidden")
    assert result == {"protected": False, "blocked": False, "markers": []}


def test_llm_auto_detects_deepseek_and_uses_the_model_string_not_a_base_url():
    environ = {"DEEPSEEK_API_KEY": "k"}
    assert mca.resolve_llm("auto", None, None, environ) == ("deepseek", "deepseek:deepseek-flash")
    assert mca.resolve_llm("deepseek", "deepseek-v4-pro", None, environ)[1] == "deepseek:deepseek-v4-pro"
    assert mca.resolve_llm("deepseek", "deepseek:custom", None, environ)[1] == "deepseek:custom"


def test_llm_api_key_option_sets_the_provider_variable():
    environ = {}
    assert mca.resolve_llm("auto", None, "cli-key", environ)[0] == "deepseek"
    assert environ["DEEPSEEK_API_KEY"] == "cli-key"


def test_llm_other_providers_and_missing_key():
    assert mca.resolve_llm("auto", None, None, {"OPENAI_API_KEY": "k"}) == ("openai", "openai:gpt-4o")
    assert mca.resolve_llm("google", None, None, {"GOOGLE_API_KEY": "k"})[1].startswith("google-gla:")
    with pytest.raises(ValueError):
        mca.resolve_llm("auto", None, None, {})
    with pytest.raises(ValueError):
        mca.resolve_llm("deepseek", None, None, {})


def test_task_prompt_contains_every_required_step_and_no_url_branching():
    task = mca.build_task("https://shop.de", 30)
    assert "https://shop.de" in task and "30 steps" in task
    for needle in ("Magento", "Shopify", "WooCommerce", "Shopware", "JTL", "Cloudflare", "Just a moment",
                   "__cf_bm", "HTTP 403", "blocked by Cloudflare", "Usercentrics", "CookieFirst", "eRecht24",
                   "Alle akzeptieren", "Alles akzeptieren", "Accept all", "Add to Cart", "verify_magento_cart",
                   "NOT as Python code", "in_cart: true", "Zur Kasse", "Do NOT fill", "REPORT:"):
        assert needle in task, needle
    assert "homepage, category grid, product page" in task


def test_agent_report_line_is_parsed():
    final = "Done.\nREPORT: platform=magento; cloudflare=no; page=product; cart=verified; checkout=reached; notes=ok"
    assert mca.parse_report(final) == {"platform": "magento", "cloudflare": "no", "page": "product",
                                       "cart": "verified", "checkout": "reached", "notes": "ok"}
    assert mca.parse_report(None) == {} and mca.parse_report("no report") == {}


def test_run_result_is_read_defensively():
    class Result:
        success = True
        error = None

        def final_result(self):
            return "all done"

        def errors(self):
            return [None, "boom"]

    outcome = mca.summarize_run(Result())
    assert (outcome.final_result, outcome.success) == ("all done", True)
    assert outcome.error == "boom"
    assert mca.summarize_run(object()) == AgentOutcome()


@pytest.mark.parametrize("kwargs,expected", [
    (dict(blocked=True, unreachable=False, platform="magento", cart={"in_cart": True}, screenshot="x", agent_error=None), mca.STATUS_BLOCKED),
    (dict(blocked=False, unreachable=True, platform="unknown", cart=None, screenshot=None, agent_error=None), mca.STATUS_UNREACHABLE),
    (dict(blocked=False, unreachable=False, platform="magento", cart={"in_cart": True}, screenshot="a.png", agent_error=None), mca.STATUS_SUCCESS),
    (dict(blocked=False, unreachable=False, platform="magento", cart={"in_cart": True}, screenshot=None, agent_error="x"), mca.STATUS_CART_NO_CHECKOUT),
    (dict(blocked=False, unreachable=False, platform="shopify", cart={"in_cart": False, "found": False}, screenshot=None, agent_error=None), mca.STATUS_NON_MAGENTO),
    (dict(blocked=False, unreachable=False, platform="unknown", cart={"in_cart": False}, screenshot=None, agent_error="timeout"), mca.STATUS_ERROR),
    (dict(blocked=False, unreachable=False, platform="magento", cart={"in_cart": False}, screenshot=None, agent_error=None), mca.STATUS_NOT_VERIFIED),
])
def test_status_decision(kwargs, expected):
    assert mca.decide_status(**kwargs) == expected


def test_screenshot_path_naming():
    assert str(mca.screenshot_path("shots", 3, "https://www.Raumluft-Shop.de/x")) == "shots/03_raumluft-shop.de.png"


def test_env_file_is_loaded_before_the_defaults_are_read(tmp_path):
    pytest.importorskip("dotenv")
    env = tmp_path / "my.env"
    env.write_text("MAGENTO_MAX_STEPS=7\nMAGENTO_STOP_ON_SUCCESS=1\n", encoding="utf-8")
    import os
    os.environ.pop("MAGENTO_MAX_STEPS", None)
    os.environ.pop("MAGENTO_STOP_ON_SUCCESS", None)
    opts = mca.parse_options(["--env-file", str(env), "--urls", "u.txt"])
    assert opts.max_steps == 7 and opts.stop_on_success is True and opts.urls == "u.txt"
    assert opts.stealth is True and opts.headless is False
    os.environ.pop("MAGENTO_MAX_STEPS", None)
    os.environ.pop("MAGENTO_STOP_ON_SUCCESS", None)


# ------------------------------------------------------------------ orchestration with fakes (no browser)

def fake_hooks(preflight, cart=None, agent=None, screenshot=None, recheck=None):
    calls = {"agent": 0}

    async def run_agent(url):
        calls["agent"] += 1
        return agent or AgentOutcome(final_result="REPORT: platform=magento; cart=verified", success=True)

    async def get_preflight(url):
        return preflight

    async def read_cart(url):
        return cart if cart is not None else mca.normalize_cart(None)

    async def get_recheck(url):
        return recheck or preflight

    async def take(path, url):
        return screenshot

    return Hooks(get_preflight, run_agent, read_cart, get_recheck, take), calls


def test_cloudflare_block_is_recorded_and_the_agent_is_not_started(tmp_path):
    blocked = Preflight(cloudflare=True, blocked=True, cloudflare_markers=["title: 'Just a moment...'"])
    hooks, calls = fake_hooks(blocked)
    record = run(mca.process_url(1, "https://cf-shop.de", Options(output=str(tmp_path / "r.json")), hooks))
    assert record["status"] == mca.STATUS_BLOCKED and record["cloudflare"] is True
    assert "Just a moment" in record["error"]
    assert calls["agent"] == 0


def test_unreachable_site_does_not_start_the_agent(tmp_path):
    hooks, calls = fake_hooks(Preflight(reachable=False, error="net::ERR_NAME_NOT_RESOLVED"))
    record = run(mca.process_url(1, "https://nope.invalid", Options(), hooks))
    assert record["status"] == mca.STATUS_UNREACHABLE and calls["agent"] == 0


def test_verified_cart_and_screenshot_give_success():
    cart = mca.normalize_cart({"found": True, "cart": {"summary_count": 1, "items": [{"name": "x"}]}})
    hooks, calls = fake_hooks(Preflight(platform="magento"), cart=cart, screenshot="checkout_screenshots/01_shop.de.png")
    record = run(mca.process_url(1, "https://shop.de", Options(), hooks))
    assert record["status"] == mca.STATUS_SUCCESS
    assert record["platform"] == "magento" and record["cart"]["in_cart"] is True
    assert record["screenshot"].endswith("01_shop.de.png") and record["agent_success"] is True
    assert record["agent_report"]["cart"] == "verified"
    assert calls["agent"] == 1


def test_agent_claiming_success_without_a_cart_is_not_success():
    hooks, _ = fake_hooks(Preflight(platform="magento"),
                          agent=AgentOutcome(final_result="REPORT: cart=verified", success=True))
    record = run(mca.process_url(1, "https://shop.de", Options(), hooks))
    assert record["agent_success"] is True
    assert record["status"] == mca.STATUS_NOT_VERIFIED and record["cart"]["in_cart"] is False


def test_shopify_is_recorded_as_a_platform_mismatch_not_a_cart_failure():
    hooks, _ = fake_hooks(Preflight(platform="shopify"))
    record = run(mca.process_url(1, "https://shopify-shop.de", Options(), hooks))
    assert record["status"] == mca.STATUS_NON_MAGENTO and record["platform"] == "shopify"
    assert "platform mismatch" in record["error"]


def test_skip_non_magento_option_saves_the_agent_run():
    hooks, calls = fake_hooks(Preflight(platform="woocommerce"))
    record = run(mca.process_url(1, "https://woo.de", Options(skip_non_magento=True), hooks))
    assert record["status"] == mca.STATUS_NON_MAGENTO and calls["agent"] == 0


def test_preflight_only_never_starts_the_agent():
    hooks, calls = fake_hooks(Preflight(platform="magento"))
    record = run(mca.process_url(1, "https://shop.de", Options(preflight_only=True), hooks))
    assert record["status"] == mca.STATUS_PREFLIGHT_ONLY and calls["agent"] == 0


def test_agent_exception_is_recorded_and_the_cart_is_still_checked():
    async def boom(url):
        raise RuntimeError("llm down")

    cart = mca.normalize_cart({"found": True, "cart": {"summary_count": 2}})
    hooks, _ = fake_hooks(Preflight(platform="magento"), cart=cart)
    hooks.run_agent = boom
    record = run(mca.process_url(1, "https://shop.de", Options(), hooks))
    assert "llm down" in record["error"]
    assert record["status"] == mca.STATUS_CART_NO_CHECKOUT


def test_all_urls_are_processed_by_default_and_results_are_written(tmp_path):
    hooks, calls = fake_hooks(Preflight(platform="magento"))
    out = tmp_path / "results.json"
    records = run(mca.run_all(["https://a.de", "https://b.de", "https://c.de"], Options(output=str(out)), hooks, log=lambda m: None))
    assert len(records) == 3 and calls["agent"] == 3
    saved = json.loads(out.read_text(encoding="utf-8"))
    assert [r["url"] for r in saved] == ["https://a.de", "https://b.de", "https://c.de"]
    for key in ("url", "platform", "cloudflare", "status", "agent_success", "error", "final_result", "cart", "screenshot"):
        assert key in saved[0]


def test_stop_on_success_stops_after_the_first_verified_cart(tmp_path):
    cart = mca.normalize_cart({"found": True, "cart": {"summary_count": 1}})
    hooks, calls = fake_hooks(Preflight(platform="magento"), cart=cart, screenshot="s.png")
    records = run(mca.run_all(["https://a.de", "https://b.de"],
                              Options(output=str(tmp_path / "r.json"), stop_on_success=True), hooks, log=lambda m: None))
    assert len(records) == 1 and calls["agent"] == 1


# ------------------------------------------------------------------ real Chromium over CDP with local mock shops

def _free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class Shop(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        path, _, query = self.path.partition("?")
        count = int(query.split("count=")[1]) if "count=" in query else 0
        status, headers, body = 200, {"Content-Type": "text/html; charset=utf-8"}, "<h1>Shop</h1>"
        if path == "/magento":
            items = ",".join('{"product_name":"Seeds %d","qty":1,"product_price_value":4.5}' % i for i in range(count))
            body = ('<html><head><title>Magento shop</title></head><body><script type="text/x-magento-init">{}</script>'
                    "<script>localStorage.setItem('mage-cache-storage', JSON.stringify({cart:{summary_count:%d,"
                    "items:[%s],subtotalAmount:%.1f}}));</script><h1>Magento</h1></body></html>" % (count, items, 4.5 * count))
        elif path == "/shopify":
            body = ('<html><head><title>Shopify shop</title><link href="https://cdn.shopify.com/s/a.css"></head>'
                    "<body><script>window.Shopify={shop:'x.myshopify.com'};</script></body></html>")
        elif path == "/cf":
            status = 403
            headers.update({"Server": "cloudflare", "CF-RAY": "abc123-FRA"})
            body = ('<html><head><title>Just a moment...</title></head><body><form id="challenge-form"></form>'
                    "<p>Checking if the site connection is secure</p></body></html>")
        elif path == "/checkout/onepage":
            body = ('<html><head><title>Checkout</title></head><body><h1>Shipping Address</h1>'
                    '<input name="email"><input name="street"><input name="zip"><input name="city"></body></html>')
        data = body.encode("utf-8")
        self.send_response(status)
        for key, value in headers.items():
            self.send_header(key, value)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


@pytest.fixture
def shop():
    server = ThreadingHTTPServer(("127.0.0.1", 0), Shop)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server.server_address[1]
    server.shutdown()


@functools.lru_cache(maxsize=1)
def browser_available():
    try:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as playwright:
            playwright.chromium.launch(headless=True).close()
        return True
    except Exception:
        return False


needs_browser = pytest.mark.skipif(not browser_available(), reason="Chromium cannot be launched here")


async def with_browser(body, tmp_path, **options):
    opts = Options(headless=True, cdp_port=_free_port(), output=str(tmp_path / "r.json"),
                   screenshot_dir=str(tmp_path / "shots"), **options)
    launched = await mca.launch_browser(opts)
    try:
        return await body(launched, opts)
    finally:
        await launched.context.close()
        if mca._PLAYWRIGHT is not None:
            await mca._PLAYWRIGHT.stop()
            mca._PLAYWRIGHT = None


@needs_browser
def test_launcher_exposes_cdp_and_a_second_client_can_connect(tmp_path):
    async def body(launched, opts):
        version = await mca.wait_for_cdp(opts.cdp_port)
        assert "Browser" in version and launched.cdp_url == "http://127.0.0.1:%d" % opts.cdp_port
        page = await launched.context.new_page()
        await page.goto("about:blank")
        async with mca.cdp_browser() as browser:
            assert sum(len(c.pages) for c in browser.contexts) >= 1
        assert (await launched.context.new_page()) is not None
        return launched.profile_dir, launched.temp_profile

    profile, temporary = run(with_browser(body, tmp_path))
    assert temporary is True and profile


@needs_browser
def test_tool_reads_the_cart_of_the_current_site_only(shop, tmp_path):
    async def body(launched, opts):
        site_a, site_b = "http://127.0.0.1:%d" % shop, "http://localhost:%d" % shop
        page_a, page_b = await launched.context.new_page(), await launched.context.new_page()
        await page_a.goto(site_a + "/magento?count=2")
        await page_b.goto(site_b + "/magento?count=0")

        mca.CURRENT_URL = site_a + "/"
        state_a = json.loads(await mca.verify_magento_cart())
        mca.CURRENT_URL = site_b + "/"
        state_b = json.loads(await mca.verify_magento_cart())
        return state_a, state_b

    state_a, state_b = run(with_browser(body, tmp_path))
    assert state_a["in_cart"] is True and state_a["summary_count"] == 2 and state_a["items_count"] == 2
    assert state_a["subtotal"] == 9.0
    assert state_b["found"] is True and state_b["in_cart"] is False


@needs_browser
def test_tool_on_a_shop_without_mage_cache_storage_reports_not_found(shop, tmp_path):
    async def body(launched, opts):
        page = await launched.context.new_page()
        await page.goto("http://127.0.0.1:%d/shopify" % shop)
        mca.CURRENT_URL = "http://127.0.0.1:%d/" % shop
        return json.loads(await mca.verify_magento_cart())

    state = run(with_browser(body, tmp_path))
    assert state["found"] is False and state["in_cart"] is False and "Magento" in state["note"]


@needs_browser
def test_preflight_recognizes_platforms_cloudflare_and_unreachable_sites(shop, tmp_path):
    async def body(launched, opts):
        base = "http://127.0.0.1:%d" % shop
        results = {}
        for name, path in (("magento", "/magento?count=0"), ("shopify", "/shopify"), ("cf", "/cf")):
            results[name] = await mca.preflight(launched.context, base + path)
        results["down"] = await mca.preflight(launched.context, "http://127.0.0.1:%d/" % _free_port(), 5000)
        return results

    results = run(with_browser(body, tmp_path))
    assert results["magento"].platform == "magento" and not results["magento"].blocked
    assert results["shopify"].platform == "shopify" and not results["shopify"].blocked
    assert results["cf"].blocked and results["cf"].cloudflare
    assert any("Just a moment" in m for m in results["cf"].cloudflare_markers)
    assert any("403" in m for m in results["cf"].cloudflare_markers)
    assert results["down"].reachable is False and results["down"].error


@needs_browser
def test_checkout_screenshot_is_a_png_of_the_current_sites_checkout_page(shop, tmp_path):
    async def body(launched, opts):
        site_a, site_b = "http://127.0.0.1:%d" % shop, "http://localhost:%d" % shop
        page = await launched.context.new_page()
        await page.goto(site_a + "/checkout/onepage")
        shot = await mca.take_checkout_screenshot(mca.screenshot_path(opts.screenshot_dir, 1, site_a), site_a)
        other = await mca.take_checkout_screenshot(mca.screenshot_path(opts.screenshot_dir, 2, site_b), site_b)
        return shot, other

    shot, other = run(with_browser(body, tmp_path))
    assert shot.endswith("01_127.0.0.1.png")
    with open(shot, "rb") as handle:
        assert handle.read(8) == b"\x89PNG\r\n\x1a\n"
    assert other is None


@needs_browser
def test_full_loop_with_a_fake_agent_and_real_ground_truth(shop, tmp_path):
    async def body(launched, opts):
        base = "http://127.0.0.1:%d" % shop
        agent_calls = []

        async def fake_agent(url):
            agent_calls.append(url)
            if "/magento" in url:
                page = await launched.context.new_page()
                await page.goto(base + "/magento?count=1")
                await page.goto(base + "/checkout/onepage")
            return AgentOutcome(final_result="REPORT: platform=magento; cart=verified; checkout=reached", success=True)

        hooks = mca.default_hooks(launched, opts, fake_agent)
        urls = [base + "/cf", base + "/shopify", base + "/magento?count=0"]
        records = await mca.run_all(urls, opts, hooks, log=lambda m: None)
        return records, agent_calls

    records, agent_calls = run(with_browser(body, tmp_path))
    by_path = {r["url"].split("/", 3)[3]: r for r in records}
    assert by_path["cf"]["status"] == mca.STATUS_BLOCKED and by_path["cf"]["cloudflare"] is True
    assert by_path["shopify"]["status"] == mca.STATUS_NON_MAGENTO and by_path["shopify"]["platform"] == "shopify"
    magento = by_path["magento?count=0"]
    assert magento["status"] == mca.STATUS_SUCCESS and magento["platform"] == "magento"
    assert magento["cart"]["in_cart"] is True and magento["cart"]["summary_count"] == 1
    assert magento["screenshot"].endswith("03_127.0.0.1.png")
    assert len(agent_calls) == 2
    saved = json.loads((tmp_path / "r.json").read_text(encoding="utf-8"))
    assert len(saved) == 3
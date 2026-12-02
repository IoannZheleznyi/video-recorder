#!/usr/bin/env python3
"""magento_cart_agent.py - an AI agent that adds a product to the cart of any shop and
captures the checkout (delivery address) form.

For every URL of a text file the script

  1. keeps ONE Chromium that it launched itself (Playwright persistent context, optional
     proxy / stealth / cookies) and exposes it over the Chrome DevTools Protocol (CDP),
  2. connects Browser-Use to that very browser (Browser(cdp_url=...)),
  3. checks the page for Cloudflare protection and for the shop platform (no LLM needed):
     a Cloudflare challenge is recorded as "blocked" and the agent is not started,
  4. lets the agent work out by itself what kind of page it is on and navigate to the
     cart and the checkout - nothing in this code branches on the type of the URL,
  5. gives the agent the custom tool verify_magento_cart (reads Magento's
     localStorage["mage-cache-storage"] over CDP),
  6. re-reads the cart itself afterwards (ground truth; the agent's verdict is not trusted),
  7. takes the screenshot of the checkout form itself and writes a results JSON.

Usage:
    python agent/magento_cart_agent.py --urls urls.txt
    python agent/magento_cart_agent.py --urls urls.txt --channel chrome --max-steps 30
    python agent/magento_cart_agent.py --urls urls.txt --preflight-only     # no LLM, no cost

Settings can also come from environment variables / a .env file (MAGENTO_URLS, MAGENTO_LLM,
MAGENTO_MODEL, MAGENTO_CDP_PORT, MAGENTO_PROFILE_DIR, MAGENTO_CHANNEL, MAGENTO_EXECUTABLE_PATH,
MAGENTO_HEADLESS, MAGENTO_PROXY, MAGENTO_USER_AGENT, MAGENTO_COOKIES, MAGENTO_STEALTH_JS,
MAGENTO_MAX_STEPS, MAGENTO_TIMEOUT, MAGENTO_STOP_ON_SUCCESS, MAGENTO_SCREENSHOT_DIR,
MAGENTO_OUTPUT) and DEEPSEEK_API_KEY (never hard-coded, never committed).
Requires Python 3.11+ and browser-use==1.0.6 (see requirements.txt).
"""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import inspect
import json
import os
import re
import shutil
import sys
import tempfile
import time
import traceback
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable, Optional
from urllib.parse import unquote, urlparse

CART_STORAGE_KEY = "mage-cache-storage"
DEFAULT_URLS = str(Path(__file__).with_name("urls.txt"))
DEFAULT_CDP_PORT = 9222
DEFAULT_VIEWPORT = {"width": 1440, "height": 900}
CHECKOUT_RE = re.compile(r"checkout|onepage|kasse|cassa", re.IGNORECASE)

STATUS_SUCCESS = "success"
STATUS_CART_NO_CHECKOUT = "cart_verified_no_checkout"
STATUS_BLOCKED = "blocked_cloudflare"
STATUS_NON_MAGENTO = "non_magento"
STATUS_NOT_VERIFIED = "cart_not_verified"
STATUS_UNREACHABLE = "unreachable"
STATUS_ERROR = "error"
STATUS_PREFLIGHT_ONLY = "preflight_only"

DEFAULT_STEALTH_JS = """
Object.defineProperty(navigator, 'webdriver', {get: () => undefined});
Object.defineProperty(navigator, 'languages', {get: () => ['de-DE', 'de', 'en-US', 'en']});
Object.defineProperty(navigator, 'plugins', {get: () => [1, 2, 3, 4, 5]});
window.chrome = window.chrome || {runtime: {}};
const originalQuery = window.navigator.permissions && window.navigator.permissions.query;
if (originalQuery) {
  window.navigator.permissions.query = (parameters) => (
    parameters.name === 'notifications'
      ? Promise.resolve({state: Notification.permission})
      : originalQuery(parameters));
}
"""

CART_JS = """
(() => {
  const raw = localStorage.getItem('mage-cache-storage');
  if (raw == null) return { found: false };
  const data = JSON.parse(raw);
  const cart = (data && data.cart) ? data.cart : null;
  if (!cart) return { found: true, cart: null };
  const items = Array.isArray(cart.items) ? cart.items.slice(0, 10).map((i) => ({
    name: i.product_name || i.name || null,
    qty: i.qty != null ? i.qty : null,
    price: i.product_price_value != null ? i.product_price_value : null,
  })) : [];
  return { found: true, cart: {
    summary_count: cart.summary_count,
    items_count: Array.isArray(cart.items) ? cart.items.length : (cart.items_count || 0),
    items: items,
    subtotalAmount: cart.subtotalAmount != null ? cart.subtotalAmount : null,
    subtotal: typeof cart.subtotal === 'string' ? cart.subtotal.replace(/<[^>]*>/g, '').trim() : null,
  } };
})()
"""

PROBE_JS = """
() => {
  const q = (s) => !!document.querySelector(s);
  let keys = [];
  try { keys = Object.keys(localStorage); } catch (e) {}
  const generator = document.querySelector('meta[name="generator"]');
  return {
    title: document.title || '',
    text: ((document.body && document.body.innerText) || '').slice(0, 800),
    generator: generator ? (generator.content || '') : '',
    challenge: q('#challenge-form, #challenge-running, #cf-challenge-running, .cf-browser-verification'),
    shopify: !!window.Shopify,
    shopware: !!window.shopware,
    woocommerce: !!(window.wc_add_to_cart_params || window.woocommerce_params ||
                    (document.body && document.body.classList.contains('woocommerce'))),
    magento: q('[data-mage-init], script[type="text/x-magento-init"]') || !!window.checkoutConfig ||
             keys.includes('mage-cache-storage'),
    ls_keys: keys.slice(0, 40),
  };
}
"""

# --------------------------------------------------------------------------- small pure helpers


def normalize_url(url: str) -> str:
    """Bare domains get https:// (page.goto('shop.de') would fail)."""
    url = url.strip()
    return url if "://" in url else "https://" + url


def read_urls(path: str | os.PathLike) -> list[str]:
    """One URL per line; blank lines and lines starting with # are ignored."""
    urls: list[str] = []
    for line in Path(path).read_text(encoding="utf-8-sig").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        url = normalize_url(line)
        if url not in urls:
            urls.append(url)
    return urls


def hostname(url: str) -> str:
    host = (urlparse(url).hostname or "").lower()
    return host[4:] if host.startswith("www.") else host


def host_matches(page_url: str, current_url: str) -> bool:
    """True when the page belongs to the current site (www. and subdomains are allowed)."""
    page_host, current_host = hostname(page_url), hostname(current_url)
    if not page_host or not current_host:
        return False
    return (page_host == current_host or page_host.endswith("." + current_host)
            or current_host.endswith("." + page_host))


def parse_proxy(proxy: Optional[str]) -> Optional[dict]:
    """scheme://[user:pass@]host[:port] -> Playwright proxy settings."""
    if not proxy:
        return None
    parsed = urlparse(proxy if "://" in proxy else "http://" + proxy)
    if not parsed.hostname:
        raise ValueError("invalid proxy address: %r" % proxy)
    server = "%s://%s" % (parsed.scheme, parsed.hostname)
    if parsed.port:
        server += ":%d" % parsed.port
    settings = {"server": server}
    if parsed.username:
        settings["username"] = unquote(parsed.username)
        settings["password"] = unquote(parsed.password or "")
    return settings


def _to_int(value: Any) -> int:
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return 0


def normalize_cart(raw: Any, source_url: str = "") -> dict:
    """Small JSON the model can act on, built from the localStorage read.

    in_cart is true when summary_count > 0 or the cart has items.
    """
    if not isinstance(raw, dict) or not raw.get("found"):
        return {
            "found": False, "in_cart": False, "summary_count": 0, "items_count": 0,
            "note": ("'mage-cache-storage' was not found on the pages of this site: the shop is "
                     "probably not Magento (platform mismatch, not a failed add-to-cart), or no "
                     "page of the site is open."),
        }
    cart = raw.get("cart") or {}
    items = cart.get("items") if isinstance(cart.get("items"), list) else []
    summary_count = _to_int(cart.get("summary_count"))
    items_count = len(items) or _to_int(cart.get("items_count"))
    return {
        "found": True,
        "in_cart": summary_count > 0 or items_count > 0,
        "summary_count": summary_count,
        "items_count": items_count,
        "subtotal": cart.get("subtotalAmount") if cart.get("subtotalAmount") is not None else cart.get("subtotal"),
        "items": items[:5],
        "source_url": source_url,
    }


# --------------------------------------------------------------------------- platform / Cloudflare detection

CHALLENGE_TITLE_RE = re.compile(
    r"just a moment|attention required|checking your browser|verifying you are human|"
    r"one more step|ddos protection by cloudflare|security check", re.IGNORECASE)
CHALLENGE_TEXT_RE = re.compile(
    r"verify you are human|checking if the site connection is secure|cloudflare ray id|"
    r"enable javascript and cookies to continue", re.IGNORECASE)
CLOUDFLARE_COOKIES = ("__cf_bm", "cf_clearance", "__cflb", "cf_chl_")

PLATFORM_MARKERS = [
    ("magento", ["x-magento-init", "data-mage-init", "mage-cache-storage", "magento_ui",
                 "mage/cookies", "/static/version", "requirejs-config"]),
    ("shopify", ["cdn.shopify.com", "window.shopify", "shopify.theme", "shopify-features",
                 "myshopify.com", "powered by shopify"]),
    ("woocommerce", ["/wp-content/plugins/woocommerce", "wc-ajax", "wc_add_to_cart_params",
                     "woocommerce_params", 'class="woocommerce']),
    ("shopware", ["/bundles/storefront/", "shopware", "sw-cms-"]),
    ("jtl", ["jtl-shop", "jtlshop", "jtl_token", "jtl-"]),
    ("prestashop", ["prestashop"]),
    ("oxid", ["oxid-esales", "oxid"]),
    ("gambio", ["gambio"]),
    ("plentymarkets", ["plentymarkets", "plentyshop"]),
    ("opencart", ["catalog/view/theme"]),
    ("bigcommerce", ["bigcommerce.com"]),
    ("wix", ["wixstatic.com"]),
    ("squarespace", ["squarespace"]),
    ("wordpress", ["/wp-content/", "/wp-json/"]),
]
STRONG_MAGENTO = ("x-magento-init", "data-mage-init", "mage-cache-storage")


def detect_platform(html: str, dom: Optional[dict] = None) -> tuple[str, list[str]]:
    """(platform, markers). 'unknown' when nothing is recognized."""
    dom = dom or {}
    text = (html or "").lower()
    found: dict[str, list[str]] = {}
    for platform, markers in PLATFORM_MARKERS:
        hits = [m for m in markers if m in text]
        if hits:
            found[platform] = hits

    dom_hits = {"shopify": "window.Shopify", "shopware": "window.shopware",
                "woocommerce": "woocommerce globals", "magento": "magento DOM / localStorage"}
    for platform, marker in dom_hits.items():
        if dom.get(platform):
            found.setdefault(platform, []).append(marker)
    generator = (dom.get("generator") or "").lower()
    for platform in ("shopware", "woocommerce", "prestashop", "wordpress", "shopify", "magento"):
        if platform in generator:
            found.setdefault(platform, []).append("meta generator")

    magento = found.get("magento", [])
    html_hits = [m for m in magento if not m.startswith("magento DOM")]
    others = [p for p in ("shopify", "woocommerce", "shopware", "jtl", "prestashop", "oxid", "gambio",
                          "plentymarkets", "opencart", "bigcommerce", "wix", "squarespace") if p in found]
    if any(m in STRONG_MAGENTO for m in html_hits) or len(html_hits) >= 2:
        return "magento", magento
    if magento and not others:
        return "magento", magento
    if others:
        return others[0], found[others[0]]
    if "wordpress" in found and "woocommerce" in text:
        return "woocommerce", found["wordpress"]
    return "unknown", []


def detect_cloudflare(status: Optional[int] = None, headers: Optional[dict] = None, title: str = "",
                      text: str = "", challenge_element: bool = False,
                      cookie_names: Optional[list] = None) -> dict:
    """Cloudflare evidence: {'protected': bool, 'blocked': bool, 'markers': [...]}.

    blocked = the visitor gets a challenge / CAPTCHA interstitial or a Cloudflare 403/429/503;
    protected = any Cloudflare marker, incl. the harmless __cf_bm cookie of a normal page.
    """
    headers = {str(k).lower(): str(v) for k, v in (headers or {}).items()}
    markers: list[str] = []
    blocked = False
    cloudflare_header = "cloudflare" in headers.get("server", "").lower() or "cf-ray" in headers
    if cloudflare_header:
        markers.append("header: server=cloudflare / cf-ray")
    if headers.get("cf-mitigated"):
        markers.append("header: cf-mitigated=%s" % headers["cf-mitigated"])
        blocked = True
    if CHALLENGE_TITLE_RE.search(title or ""):
        markers.append("title: %r" % title.strip()[:60])
        blocked = True
    if challenge_element:
        markers.append("element: #challenge-form / #challenge-running")
        blocked = True
    if CHALLENGE_TEXT_RE.search(text or "") and (blocked or status in (403, 429, 503)):
        markers.append("page text: Cloudflare verification")
        blocked = True
    if status in (403, 429, 503) and cloudflare_header:
        markers.append("HTTP %d from Cloudflare" % status)
        blocked = True
    for name in cookie_names or []:
        if name.startswith(CLOUDFLARE_COOKIES):
            markers.append("cookie: %s" % name)
    return {"protected": bool(markers), "blocked": blocked, "markers": markers}


# --------------------------------------------------------------------------- CDP bridge and the custom tool

_PLAYWRIGHT: Any = None
_OWNS_PLAYWRIGHT = False
CDP_URL = ""
CURRENT_URL = ""


async def get_playwright():
    """The one Playwright driver of this process (also used by the tool and the screenshot)."""
    global _PLAYWRIGHT, _OWNS_PLAYWRIGHT
    if _PLAYWRIGHT is None:
        from playwright.async_api import async_playwright
        _PLAYWRIGHT = await async_playwright().start()
        _OWNS_PLAYWRIGHT = True
    return _PLAYWRIGHT


@contextlib.asynccontextmanager
async def cdp_browser(cdp_url: Optional[str] = None):
    """Connect to the shared browser over CDP. close() only disconnects, it never kills it."""
    playwright = await get_playwright()
    browser = await playwright.chromium.connect_over_cdp(cdp_url or CDP_URL)
    try:
        yield browser
    finally:
        with contextlib.suppress(Exception):
            await browser.close()


async def read_cart_state(current_url: Optional[str] = None) -> dict:
    """Read mage-cache-storage from the open pages of the CURRENT site only.

    Old tabs of earlier URLs still hold their own cart; reading them would leak
    a previous shop's cart into this result.
    """
    target = current_url if current_url is not None else CURRENT_URL
    best: Optional[dict] = None
    async with cdp_browser() as browser:
        for context in browser.contexts:
            for page in context.pages:
                if target and not host_matches(page.url, target):
                    continue
                try:
                    raw = await page.evaluate(CART_JS)
                except Exception:
                    continue
                state = normalize_cart(raw, page.url)
                if state["in_cart"]:
                    return state
                if state["found"] and best is None:
                    best = state
    return best or normalize_cart(None)


TOOL_DESCRIPTION = (
    "Verify the Magento shopping cart. Reads the 'mage-cache-storage' key from the localStorage of "
    "the current shop's open pages and reports whether an item is in the cart. Call it as a tool "
    "(function call), not as Python code, after clicking 'Add to Cart' to confirm that the item "
    "really landed in the cart. Returns JSON with 'in_cart', 'summary_count', 'items_count', "
    "'subtotal' and 'items'. On a shop that is not Magento it legitimately returns in_cart=false."
)


async def verify_magento_cart() -> str:
    """Custom tool: has no page handle, so it connects to the shared browser over CDP itself."""
    return json.dumps(await read_cart_state(), ensure_ascii=False)


def make_tools():
    """Browser-Use 1.x: custom tools are registered with Tools() and the action decorator."""
    from browser_use import Tools

    tools = Tools()
    tools.action(TOOL_DESCRIPTION)(verify_magento_cart)
    return tools


# --------------------------------------------------------------------------- launcher


@dataclass
class Options:
    urls: str = DEFAULT_URLS
    llm: str = "auto"
    model: Optional[str] = None
    api_key: Optional[str] = None
    cdp_port: int = DEFAULT_CDP_PORT
    profile_dir: Optional[str] = None
    channel: Optional[str] = None
    executable_path: Optional[str] = None
    headless: bool = False
    proxy: Optional[str] = None
    user_agent: Optional[str] = None
    cookies: Optional[str] = None
    stealth_js: Optional[str] = None
    stealth: bool = True
    max_steps: int = 40
    timeout: float = 600.0
    stop_on_success: bool = False
    screenshot_dir: str = "checkout_screenshots"
    output: str = "cart_results.json"
    preflight_only: bool = False
    skip_non_magento: bool = False
    debug: bool = False


@dataclass
class LaunchedBrowser:
    playwright: Any
    context: Any
    cdp_url: str
    profile_dir: str
    temp_profile: bool


def poll_cdp_sync(port: int, timeout: float = 30.0) -> dict:
    deadline = time.monotonic() + timeout
    last_error: Optional[Exception] = None
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen("http://127.0.0.1:%d/json/version" % port, timeout=2) as response:
                return json.loads(response.read().decode("utf-8"))
        except Exception as exc:
            last_error = exc
            time.sleep(0.3)
    raise RuntimeError("the browser did not answer on the CDP port %d: %s" % (port, last_error))


async def wait_for_cdp(port: int, timeout: float = 30.0) -> dict:
    return await asyncio.to_thread(poll_cdp_sync, port, timeout)


def build_launch_args(port: int, stealth: bool) -> list[str]:
    args = ["--remote-debugging-port=%d" % port, "--remote-allow-origins=*"]
    if stealth:
        args.append("--disable-blink-features=AutomationControlled")
    return args


async def launch_browser(opts: Options) -> LaunchedBrowser:
    """Own Chromium with a persistent context (cookies and localStorage are shared with
    Browser-Use's tabs), exposed on --remote-debugging-port."""
    global CDP_URL
    playwright = await get_playwright()
    temp_profile = not opts.profile_dir
    profile_dir = opts.profile_dir or tempfile.mkdtemp(prefix="magento_agent_profile_")

    kwargs: dict[str, Any] = {
        "headless": opts.headless,
        "args": build_launch_args(opts.cdp_port, opts.stealth),
        "viewport": dict(DEFAULT_VIEWPORT),
        "locale": "de-DE",
    }
    if opts.channel:
        kwargs["channel"] = opts.channel
    if opts.executable_path:
        kwargs["executable_path"] = opts.executable_path
    if opts.user_agent:
        kwargs["user_agent"] = opts.user_agent
    proxy = parse_proxy(opts.proxy)
    if proxy:
        kwargs["proxy"] = proxy

    context = await playwright.chromium.launch_persistent_context(profile_dir, **kwargs)
    try:
        if opts.stealth or opts.stealth_js:
            script = Path(opts.stealth_js).read_text(encoding="utf-8") if opts.stealth_js else DEFAULT_STEALTH_JS
            await context.add_init_script(script)
        if opts.cookies:
            cookies = json.loads(Path(opts.cookies).read_text(encoding="utf-8"))
            await context.add_cookies(cookies)
        await wait_for_cdp(opts.cdp_port)
    except Exception:
        with contextlib.suppress(Exception):
            await context.close()
        if temp_profile:
            shutil.rmtree(profile_dir, ignore_errors=True)
        raise
    CDP_URL = "http://127.0.0.1:%d" % opts.cdp_port
    return LaunchedBrowser(playwright, context, CDP_URL, profile_dir, temp_profile)


# --------------------------------------------------------------------------- preflight (Cloudflare + platform)


@dataclass
class Preflight:
    reachable: bool = True
    error: Optional[str] = None
    status_code: Optional[int] = None
    title: str = ""
    platform: str = "unknown"
    platform_markers: list = field(default_factory=list)
    cloudflare: bool = False
    blocked: bool = False
    cloudflare_markers: list = field(default_factory=list)


async def inspect_page(page, response=None, cookie_names: Optional[list] = None) -> Preflight:
    """Cloudflare and platform evidence of an open page (no LLM)."""
    result = Preflight()
    headers: dict = {}
    if response is not None:
        result.status_code = response.status
        with contextlib.suppress(Exception):
            headers = await response.all_headers()
    dom: dict = {}
    with contextlib.suppress(Exception):
        dom = await page.evaluate(PROBE_JS)
    html = ""
    with contextlib.suppress(Exception):
        html = (await page.content())[:600_000]
    if cookie_names is None:
        cookie_names = []
        with contextlib.suppress(Exception):
            cookie_names = [c["name"] for c in await page.context.cookies(page.url)]
    result.title = dom.get("title", "")
    cloudflare = detect_cloudflare(result.status_code, headers, dom.get("title", ""), dom.get("text", ""),
                                   bool(dom.get("challenge")), cookie_names)
    result.cloudflare = cloudflare["protected"]
    result.blocked = cloudflare["blocked"]
    result.cloudflare_markers = cloudflare["markers"]
    result.platform, result.platform_markers = detect_platform(html, dom)
    return result


async def preflight(context, url: str, timeout_ms: int = 45_000) -> Preflight:
    """Open the URL in the shared browser and look for Cloudflare and the shop platform."""
    page = await context.new_page()
    try:
        response = await page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
    except Exception as exc:
        with contextlib.suppress(Exception):
            await page.close()
        return Preflight(reachable=False, error="%s: %s" % (exc.__class__.__name__, str(exc).splitlines()[0][:200]))
    with contextlib.suppress(Exception):
        await page.wait_for_load_state("load", timeout=10_000)
    result = await inspect_page(page, response)
    if result.blocked:
        with contextlib.suppress(Exception):
            await page.close()
    return result


async def recheck_site(current_url: str) -> Preflight:
    """After the agent: look at the open pages of the site again (challenge on the way? platform?)."""
    best = Preflight()
    async with cdp_browser() as browser:
        for context in browser.contexts:
            for page in context.pages:
                if not host_matches(page.url, current_url):
                    continue
                found = await inspect_page(page)
                if found.blocked:
                    return found
                if found.platform != "unknown" or best.platform == "unknown":
                    best = found
    return best


# --------------------------------------------------------------------------- screenshot


def screenshot_path(directory: str | os.PathLike, index: int, url: str) -> Path:
    domain = re.sub(r"[^A-Za-z0-9.-]+", "_", hostname(url)) or "site"
    return Path(directory) / ("%02d_%s.png" % (index, domain))


async def take_checkout_screenshot(path: Path, current_url: str) -> Optional[str]:
    """Screenshot of the page that looks like a checkout (checkout/onepage/kasse/cassa) of the current site."""
    async with cdp_browser() as browser:
        pages = [page for context in browser.contexts for page in context.pages
                 if CHECKOUT_RE.search(page.url) and host_matches(page.url, current_url)]
        if not pages:
            return None
        page = pages[-1]
        path.parent.mkdir(parents=True, exist_ok=True)
        with contextlib.suppress(Exception):
            await page.bring_to_front()
        await page.screenshot(path=str(path))
        return str(path)


# --------------------------------------------------------------------------- LLM, prompt, agent

LLM_ENV_KEYS = {
    "deepseek": "DEEPSEEK_API_KEY",
    "openai": "OPENAI_API_KEY",
    "anthropic": "ANTHROPIC_API_KEY",
    "google": "GOOGLE_API_KEY",
}
LLM_DEFAULT_MODELS = {
    "deepseek": "deepseek-flash",
    "openai": "gpt-4o",
    "anthropic": "claude-sonnet-4-5",
    "google": "gemini-2.5-flash",
}
LLM_PREFIXES = {"deepseek": "deepseek", "openai": "openai", "anthropic": "anthropic", "google": "google-gla"}


def resolve_llm(llm: str, model: Optional[str], api_key: Optional[str],
                environ: Optional[dict] = None) -> tuple[str, str]:
    """(provider, model string such as 'deepseek:deepseek-flash').

    The deepseek:<model> string routes through pydantic-ai's DeepSeek provider, which knows that
    DeepSeek's thinking mode rejects a forced tool_choice; ChatOpenAI(base_url=...) would not.
    """
    environ = os.environ if environ is None else environ
    provider = llm
    if provider == "auto":
        if api_key or environ.get("DEEPSEEK_API_KEY"):
            provider = "deepseek"
        else:
            provider = next((p for p, key in LLM_ENV_KEYS.items() if environ.get(key)), "")
        if not provider:
            raise ValueError("no LLM API key found: set DEEPSEEK_API_KEY (environment variable or .env file)")
    if provider not in LLM_ENV_KEYS:
        raise ValueError("unknown --llm value %r" % llm)
    if api_key:
        environ[LLM_ENV_KEYS[provider]] = api_key
    if not environ.get(LLM_ENV_KEYS[provider]):
        raise ValueError("%s is not set" % LLM_ENV_KEYS[provider])
    name = model or LLM_DEFAULT_MODELS[provider]
    return provider, name if ":" in name else "%s:%s" % (LLM_PREFIXES[provider], name)


def build_task(url: str, max_steps: int = 40) -> str:
    """The agent's only instruction. It contains no branching on the type of the URL."""
    return f"""You are shopping on an online shop you have never seen before. Start at: {url}
You have at most {max_steps} steps, so be efficient. Work through these steps in order.

1. DETECT & INSPECT. First find out which shop platform this is (Magento, Shopify, WooCommerce,
   Shopware, JTL, ...) and whether Cloudflare protects the site ("Just a moment...", "Attention
   Required", a CAPTCHA interstitial, an __cf_bm cookie, HTTP 403). Then work out what kind of page
   you landed on (homepage, category grid, product page, search / CMS / cart / error page). Look at
   the page, do not assume. If Cloudflare blocks you, report "blocked by Cloudflare" and finish;
   do not retry endlessly and do not try to solve a CAPTCHA.
2. OVERLAYS. Dismiss every cookie banner, consent manager (Usercentrics, CookieFirst, eRecht24),
   newsletter popup, age or region gate and chat widget. Prefer "Accept all" / "Alle akzeptieren" /
   "Alles akzeptieren"; any other way to dismiss is fine. Overlays swallow clicks, so dismiss them
   before anything else and check again after every navigation. A hard CAPTCHA or a login wall is a
   blocker: report it and finish.
3. ADD TO CART. On a product page click "Add to Cart" ("In den Warenkorb"). From a listing or the
   homepage open a product first. Select the required options (size, colour, ...) before you add.
4. VERIFY. Call the tool verify_magento_cart as a tool / function call, NOT as Python code. Finish
   this step only when it returns in_cart: true. If the shop is not Magento, verify_magento_cart
   legitimately returns in_cart: false (there is no mage-cache-storage): then report the platform and
   finish instead of pretending that there is a Magento cart.
5. CHECKOUT. Open the cart and click "Proceed to Checkout" / "Zur Kasse" / "Checkout" / "Kasse" until the
   delivery / shipping address form is on screen (email, name, street, ZIP, city, country, phone).
   Do NOT fill the form in. Scroll the form into view, leave the browser on that page and finish.

Finish with one final line in exactly this format:
REPORT: platform=<platform or unknown>; cloudflare=<yes|no>; page=<page type you landed on>; cart=<verified|not_verified|not_applicable>; checkout=<reached|not_reached>; notes=<short remark>
"""


@dataclass
class AgentOutcome:
    final_result: Optional[str] = None
    success: Optional[bool] = None
    error: Optional[str] = None
    status: Optional[str] = None


def _value(obj: Any, name: str) -> Any:
    value = getattr(obj, name, None)
    if callable(value):
        with contextlib.suppress(Exception):
            return value()
        return None
    return value


def summarize_run(result: Any) -> AgentOutcome:
    """Read the Browser-Use run result defensively (attributes differ a little between releases)."""
    final = _value(result, "final_result")
    success = _value(result, "success")
    if success is None:
        success = _value(result, "is_successful")
    error = _value(result, "error")
    if not error:
        errors = _value(result, "errors")
        if isinstance(errors, (list, tuple)):
            error = next((str(e) for e in reversed(errors) if e), None)
    status = _value(result, "status")
    return AgentOutcome(
        final_result=str(final) if final is not None else None,
        success=bool(success) if success is not None else None,
        error=str(error) if error else None,
        status=str(status) if status is not None else None,
    )


REPORT_RE = re.compile(r"REPORT:\s*(.+)", re.IGNORECASE)


def parse_report(final_result: Optional[str]) -> dict:
    """The agent's own summary line (informational only; the script verifies everything itself)."""
    match = REPORT_RE.search(final_result or "")
    if not match:
        return {}
    report = {}
    for part in match.group(1).split(";"):
        if "=" in part:
            key, value = part.split("=", 1)
            report[key.strip().lower()] = value.strip()
    return report


async def run_browser_use_agent(task: str, model: str, browser: Any, tools: Any, opts: Options) -> AgentOutcome:
    """One Browser-Use agent per URL; the browser is shared (keep_alive=True)."""
    from browser_use import Agent

    kwargs: dict[str, Any] = {"task": task, "llm": model, "browser": browser, "tools": tools}
    if model.startswith("deepseek:"):
        kwargs["use_vision"] = False
    try:
        agent = Agent(**kwargs)
    except TypeError:
        kwargs.pop("use_vision", None)
        agent = Agent(**kwargs)

    run_kwargs: dict[str, Any] = {"max_steps": opts.max_steps}
    wants_timeout = "timeout" in inspect.signature(agent.run).parameters
    if wants_timeout:
        run_kwargs["timeout"] = opts.timeout
    try:
        if wants_timeout:
            result = await agent.run(**run_kwargs)
        else:
            result = await asyncio.wait_for(agent.run(**run_kwargs), timeout=opts.timeout)
    except asyncio.TimeoutError:
        return AgentOutcome(error="agent timeout after %d s" % opts.timeout, success=False)
    return summarize_run(result)


# --------------------------------------------------------------------------- orchestration


def decide_status(*, blocked: bool, unreachable: bool, platform: str, cart: Optional[dict],
                  screenshot: Optional[str], agent_error: Optional[str]) -> str:
    """Final status of one URL from the evidence collected by the script itself."""
    if blocked:
        return STATUS_BLOCKED
    if unreachable:
        return STATUS_UNREACHABLE
    if cart and cart.get("in_cart"):
        return STATUS_SUCCESS if screenshot else STATUS_CART_NO_CHECKOUT
    if platform not in ("magento", "unknown"):
        return STATUS_NON_MAGENTO
    if agent_error:
        return STATUS_ERROR
    return STATUS_NOT_VERIFIED


@dataclass
class Hooks:
    """The side-effecting steps; replaced by fakes in the tests."""
    preflight: Callable[[str], Awaitable[Preflight]]
    run_agent: Optional[Callable[[str], Awaitable[AgentOutcome]]]
    read_cart: Callable[[str], Awaitable[dict]]
    recheck: Callable[[str], Awaitable[Preflight]]
    screenshot: Callable[[Path, str], Awaitable[Optional[str]]]


def default_hooks(launched: LaunchedBrowser, opts: Options, agent_runner) -> Hooks:
    return Hooks(
        preflight=lambda url: preflight(launched.context, url),
        run_agent=agent_runner,
        read_cart=read_cart_state,
        recheck=recheck_site,
        screenshot=take_checkout_screenshot,
    )


async def process_url(index: int, url: str, opts: Options, hooks: Hooks) -> dict:
    """Everything for one URL. The agent classifies the page; this code never looks at the URL type."""
    global CURRENT_URL
    CURRENT_URL = url
    started = time.monotonic()
    record: dict[str, Any] = {
        "url": url, "platform": "unknown", "cloudflare": False, "cloudflare_markers": [],
        "status": None, "agent_success": None, "error": None, "final_result": None,
        "agent_report": {}, "cart": None, "screenshot": None, "duration_s": None,
    }

    first = await hooks.preflight(url)
    record.update(platform=first.platform, cloudflare=first.cloudflare,
                  cloudflare_markers=list(first.cloudflare_markers))
    if not first.reachable:
        record.update(status=STATUS_UNREACHABLE, error=first.error)
    elif first.blocked:
        record.update(status=STATUS_BLOCKED,
                      error="blocked by Cloudflare (%s)" % "; ".join(first.cloudflare_markers))
    elif opts.preflight_only:
        record["status"] = STATUS_PREFLIGHT_ONLY
    elif opts.skip_non_magento and first.platform not in ("magento", "unknown"):
        record.update(status=STATUS_NON_MAGENTO,
                      error="not Magento (%s): the Magento cart check does not apply" % first.platform)
    else:
        outcome = AgentOutcome()
        if hooks.run_agent is not None:
            try:
                outcome = await hooks.run_agent(url)
            except Exception as exc:
                outcome = AgentOutcome(error="%s: %s" % (exc.__class__.__name__, exc), success=False)
                if opts.debug:
                    traceback.print_exc()
        record.update(agent_success=outcome.success, final_result=outcome.final_result,
                      error=outcome.error, agent_report=parse_report(outcome.final_result))

        try:
            cart = await hooks.read_cart(url)
        except Exception as exc:
            cart = None
            record["error"] = record["error"] or "cart check failed: %s" % exc
        record["cart"] = cart

        after = first
        with contextlib.suppress(Exception):
            after = await hooks.recheck(url)
        platform = "magento" if cart and cart.get("found") else (
            after.platform if after.platform != "unknown" else first.platform)
        record["platform"] = platform
        if after.cloudflare or after.blocked:
            record["cloudflare"] = True
            record["cloudflare_markers"] = sorted(set(record["cloudflare_markers"]) | set(after.cloudflare_markers))

        shot = None
        if (cart and cart.get("in_cart")) or platform not in ("magento", "unknown"):
            with contextlib.suppress(Exception):
                shot = await hooks.screenshot(screenshot_path(opts.screenshot_dir, index, url), url)
        record["screenshot"] = shot

        record["status"] = decide_status(
            blocked=bool(after.blocked), unreachable=False, platform=platform, cart=cart,
            screenshot=shot, agent_error=record["error"])
        if record["status"] == STATUS_BLOCKED:
            record["error"] = "blocked by Cloudflare (%s)" % "; ".join(after.cloudflare_markers)
        elif record["status"] == STATUS_NON_MAGENTO and not record["error"]:
            record["error"] = "platform mismatch: %s is not Magento, there is no mage-cache-storage" % platform

    record["duration_s"] = round(time.monotonic() - started, 1)
    return record


def write_results(path: str | os.PathLike, records: list[dict]) -> None:
    Path(path).write_text(json.dumps(records, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


async def run_all(urls: list[str], opts: Options, hooks: Hooks, log: Callable[[str], None] = print) -> list[dict]:
    records: list[dict] = []
    for index, url in enumerate(urls, start=1):
        log("[%d/%d] %s" % (index, len(urls), url))
        record = await process_url(index, url, opts, hooks)
        records.append(record)
        write_results(opts.output, records)
        log("    -> %s | platform=%s cloudflare=%s%s" % (
            record["status"], record["platform"], record["cloudflare"],
            " | screenshot=%s" % record["screenshot"] if record["screenshot"] else ""))
        if opts.stop_on_success and record["status"] in (STATUS_SUCCESS, STATUS_CART_NO_CHECKOUT):
            log("--stop-on-success: stopping after the first verified cart")
            break
    return records


# --------------------------------------------------------------------------- CLI


def _env(name: str, default: Any = None) -> Any:
    value = os.environ.get(name)
    return default if value in (None, "") else value


def _env_bool(name: str, default: bool = False) -> bool:
    value = os.environ.get(name)
    return default if value in (None, "") else value.strip().lower() in ("1", "true", "yes", "on")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="AI agent: add a product to the cart of any shop and capture the checkout form.")
    parser.add_argument("--env-file", default=".env", help="file with environment variables (default: .env)")
    parser.add_argument("--urls", default=_env("MAGENTO_URLS", DEFAULT_URLS), help="text file, one URL per line")
    parser.add_argument("--llm", default=_env("MAGENTO_LLM", "auto"),
                        choices=["auto", "deepseek", "openai", "anthropic", "google"])
    parser.add_argument("--model", default=_env("MAGENTO_MODEL"), help="model name, e.g. deepseek-flash")
    parser.add_argument("--api-key", default=None, help="API key (prefer DEEPSEEK_API_KEY / .env)")
    parser.add_argument("--cdp-port", type=int, default=int(_env("MAGENTO_CDP_PORT", DEFAULT_CDP_PORT)))
    parser.add_argument("--profile-dir", default=_env("MAGENTO_PROFILE_DIR"),
                        help="persistent browser profile (default: a temporary one that is removed)")
    parser.add_argument("--channel", default=_env("MAGENTO_CHANNEL"), choices=["chrome", "msedge"],
                        help="drive the installed Chrome/Edge instead of the Playwright Chromium")
    parser.add_argument("--executable-path", default=_env("MAGENTO_EXECUTABLE_PATH"))
    parser.add_argument("--headless", action="store_true", default=_env_bool("MAGENTO_HEADLESS"))
    parser.add_argument("--proxy", default=_env("MAGENTO_PROXY"), help="scheme://[user:pass@]host[:port]")
    parser.add_argument("--user-agent", default=_env("MAGENTO_USER_AGENT"))
    parser.add_argument("--cookies", default=_env("MAGENTO_COOKIES"), help="JSON file with cookies")
    parser.add_argument("--stealth-js", default=_env("MAGENTO_STEALTH_JS"), help="custom stealth init script")
    parser.add_argument("--no-stealth", action="store_true", help="do not inject the stealth script")
    parser.add_argument("--max-steps", type=int, default=int(_env("MAGENTO_MAX_STEPS", 40)))
    parser.add_argument("--timeout", type=float, default=float(_env("MAGENTO_TIMEOUT", 600)),
                        help="seconds per URL")
    parser.add_argument("--stop-on-success", action="store_true", default=_env_bool("MAGENTO_STOP_ON_SUCCESS"))
    parser.add_argument("--screenshot-dir", default=_env("MAGENTO_SCREENSHOT_DIR", "checkout_screenshots"))
    parser.add_argument("--output", default=_env("MAGENTO_OUTPUT", "cart_results.json"))
    parser.add_argument("--preflight-only", action="store_true",
                        help="only detect Cloudflare and the platform (no LLM, no cost)")
    parser.add_argument("--skip-non-magento", action="store_true",
                        help="do not start the agent on shops that are clearly not Magento")
    parser.add_argument("--debug", action="store_true")
    return parser


def parse_options(argv: Optional[list[str]] = None) -> Options:
    """.env is loaded BEFORE the real parser reads the environment-variable defaults."""
    pre = argparse.ArgumentParser(add_help=False)
    pre.add_argument("--env-file", default=".env")
    pre_args, _ = pre.parse_known_args(argv)
    try:
        from dotenv import load_dotenv
        load_dotenv(pre_args.env_file)
    except ImportError:
        pass
    args = build_parser().parse_args(argv)
    values = vars(args)
    values.pop("env_file", None)
    no_stealth = values.pop("no_stealth", False)
    return Options(stealth=not no_stealth, **values)


async def amain(opts: Options) -> int:
    urls = read_urls(opts.urls)
    if not urls:
        print("No URLs found in %s." % opts.urls, file=sys.stderr)
        return 2

    model = None
    if not opts.preflight_only:
        try:
            provider, model = resolve_llm(opts.llm, opts.model, opts.api_key)
        except ValueError as exc:
            print("ERROR: %s (use --preflight-only to run without an LLM)" % exc, file=sys.stderr)
            return 2
        print("LLM: %s" % model)
    os.environ.setdefault("ANONYMIZED_TELEMETRY", "false")

    launched: Optional[LaunchedBrowser] = None
    bu_browser = None
    try:
        launched = await launch_browser(opts)
        print("Chromium is running, CDP: %s" % launched.cdp_url)

        runner = None
        if not opts.preflight_only:
            try:
                from browser_use import Browser
            except ImportError:
                print("ERROR: browser-use is not installed. Use Python 3.11+ and run: "
                      "pip install browser-use==1.0.6", file=sys.stderr)
                return 2
            bu_browser = Browser(cdp_url=launched.cdp_url, keep_alive=True)
            tools = make_tools()

            async def runner(url: str) -> AgentOutcome:
                return await run_browser_use_agent(build_task(url, opts.max_steps), model, bu_browser, tools, opts)

        records = await run_all(urls, opts, default_hooks(launched, opts, runner))
        print("Results: %s" % opts.output)
        counts: dict[str, int] = {}
        for record in records:
            counts[record["status"]] = counts.get(record["status"], 0) + 1
        print("Summary: %s" % ", ".join("%s=%d" % item for item in sorted(counts.items())))
        return 0
    finally:
        if bu_browser is not None:
            with contextlib.suppress(Exception):
                await bu_browser.stop()
        if launched is not None:
            with contextlib.suppress(Exception):
                await launched.context.close()
            if launched.temp_profile:
                shutil.rmtree(launched.profile_dir, ignore_errors=True)
        global _PLAYWRIGHT
        if _PLAYWRIGHT is not None and _OWNS_PLAYWRIGHT:
            with contextlib.suppress(Exception):
                await _PLAYWRIGHT.stop()
            _PLAYWRIGHT = None


def main(argv: Optional[list[str]] = None) -> int:
    if sys.version_info < (3, 11):
        print("Python 3.11+ is required (this is %s)." % sys.version.split()[0], file=sys.stderr)
        return 2
    opts = parse_options(argv)
    try:
        return asyncio.run(amain(opts))
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
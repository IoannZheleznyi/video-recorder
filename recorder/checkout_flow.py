"""checkout_flow.py - deterministic Playwright version of the Task 4 behaviour.

Opens a shop, closes the overlays, puts a product into the cart and gets the checkout
delivery-address form on screen (without filling anything). It works on a Playwright
(sync API) page of the persistent context, so the QWFV extension stays active.

The selectors know standard Magento 2 markup; every list is a constant that can be extended.
A shop that does not behave like that ends with ok=False and a readable error instead of an exception.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Callable, Optional
from urllib.parse import urljoin, urlparse

from magento_cart_agent import CART_JS, detect_cloudflare, host_matches, normalize_cart

ACCEPT_SELECTORS = (
    'button[data-testid="uc-accept-all-button"]', "#onetrust-accept-btn-handler",
    "#CybotCookiebotDialogBodyLevelButtonLevelOptinAllowAll", "[data-cookiefirst-action='accept']",
    "a._brlbs-btn-accept-all", "button.cmplz-accept", "#cookie-accept", "button#accept-all",
    ".cc-allow", ".cc-accept-all",
)
ACCEPT_TEXT_RE = re.compile(
    r"^(alle(s)? akzeptieren|alle(s)? zulassen|alle cookies akzeptieren|accept all( cookies)?|allow all|"
    r"akzeptieren|zustimmen|einverstanden|verstanden|alles klar|ok|okay)$", re.IGNORECASE)
CLOSE_SELECTORS = ("button.mfp-close", ".modal-popup._show .action-close", "button[aria-label*='close' i]",
                   "button[aria-label*='schlie' i]", ".popup-close")

ADD_TO_CART_SELECTORS = ("button#product-addtocart-button", "button.action.tocart", "button.tocart",
                         "form#product_addtocart_form button[type='submit']",
                         "button:has-text('In den Warenkorb')", "button:has-text('Add to Cart')")
PRODUCT_LINK_SELECTORS = ("a.product-item-link", ".product-item-info a.product-item-photo",
                          "ol.products a[href]", ".products-grid a.product-item-photo")
CATEGORY_LINK_SELECTORS = ("nav a.level-top", ".navigation a.level-top", "ul.nav a[href$='.html']",
                           "#store\\.menu a[href]")
PROCEED_SELECTORS = ("button[data-role='proceed-to-checkout']", "button.action.primary.checkout",
                     "a:has-text('Zur Kasse')", "button:has-text('Zur Kasse')",
                     "button:has-text('Proceed to Checkout')", "a:has-text('Proceed to Checkout')")
ADDRESS_FORM_SELECTORS = ("input[name='postcode']", "input[name*='postcode' i]",
                          "input[autocomplete='postal-code']")
CART_PATHS = ("/checkout/cart/", "/checkout/cart")
CHECKOUT_PATH = "/checkout/"
MAX_HOPS = 4


@dataclass
class CheckoutResult:
    ok: bool = False
    status: str = "checkout_not_reached"
    error: Optional[str] = None
    cart: Optional[dict] = None
    steps: list = field(default_factory=list)
    cloudflare_markers: list = field(default_factory=list)


def _visible(page, selector: str):
    locator = page.locator(selector)
    try:
        count = min(locator.count(), 6)
    except Exception:
        return None
    for index in range(count):
        item = locator.nth(index)
        try:
            if item.is_visible():
                return item
        except Exception:
            continue
    return None


def _first(page, selectors):
    for selector in selectors:
        found = _visible(page, selector)
        if found is not None:
            return found
    return None


def dismiss_overlays(page, rounds: int = 3) -> int:
    """Click the consent / newsletter overlays away (Alle akzeptieren preferred). Returns the click count."""
    clicked = 0
    for _ in range(rounds):
        target = _first(page, ACCEPT_SELECTORS)
        if target is None:
            try:
                button = page.get_by_role("button", name=ACCEPT_TEXT_RE)
                if button.count() and button.first.is_visible():
                    target = button.first
            except Exception:
                target = None
        if target is None:
            target = _first(page, CLOSE_SELECTORS)
        if target is None:
            break
        try:
            target.click(timeout=3000)
            clicked += 1
            page.wait_for_timeout(600)
        except Exception:
            try:
                target.evaluate("el => el.click()")
                clicked += 1
                page.wait_for_timeout(600)
            except Exception:
                break
    return clicked


def read_cart(page) -> dict:
    """Magento's client-side cart (localStorage['mage-cache-storage']) of the current page."""
    try:
        return normalize_cart(page.evaluate(CART_JS), page.url)
    except Exception:
        return normalize_cart(None)


def choose_required_options(page) -> int:
    """Pick the first value of every required product option (configurable selects, swatches, radios)."""
    chosen = 0
    selects = page.locator("select.super-attribute-select, select.product-custom-option")
    for index in range(min(selects.count(), 6)):
        select = selects.nth(index)
        try:
            if select.is_visible() and not select.input_value():
                select.select_option(index=1)
                chosen += 1
        except Exception:
            continue
    groups = page.locator(".swatch-attribute")
    for index in range(min(groups.count(), 6)):
        group = groups.nth(index)
        try:
            if group.locator(".swatch-option.selected").count():
                continue
            option = group.locator(".swatch-option:not(.disabled)").first
            if option.is_visible():
                option.click()
                chosen += 1
        except Exception:
            continue
    radios = page.locator("input.product-custom-option[type='radio']")
    try:
        if radios.count() and not page.locator("input.product-custom-option[type='radio']:checked").count():
            radios.first.check()
            chosen += 1
    except Exception:
        pass
    return chosen


def wait_for_cart(page, timeout_ms: int = 15000) -> dict:
    waited = 0
    cart = read_cart(page)
    while not cart["in_cart"] and waited < timeout_ms:
        page.wait_for_timeout(500)
        waited += 500
        cart = read_cart(page)
    return cart


def _same_site_link(page, selectors):
    for selector in selectors:
        locator = page.locator(selector)
        try:
            count = min(locator.count(), 12)
        except Exception:
            continue
        for index in range(count):
            item = locator.nth(index)
            try:
                href = item.get_attribute("href") or ""
                if item.is_visible() and href and not href.startswith(("#", "javascript:", "mailto:")) \
                        and host_matches(urljoin(page.url, href), page.url):
                    return item
            except Exception:
                continue
    return None


def _goto(page, url: str):
    response = page.goto(url, wait_until="domcontentloaded", timeout=45000)
    try:
        page.wait_for_load_state("load", timeout=10000)
    except Exception:
        pass
    return response


def reach_checkout(page, url: str, log: Callable[[str], None] = lambda message: None,
                   max_hops: int = MAX_HOPS) -> CheckoutResult:
    """Cart and checkout of an unknown Magento shop, up to the visible address form."""
    result = CheckoutResult()

    def step(message: str):
        result.steps.append(message)
        log(message)

    try:
        response = _goto(page, url)
        headers = response.all_headers() if response is not None else {}
        title = page.title()
        cloudflare = detect_cloudflare(response.status if response else None, headers, title,
                                       page.inner_text("body")[:800] if response else "")
        if cloudflare["blocked"]:
            result.status = "blocked_cloudflare"
            result.cloudflare_markers = cloudflare["markers"]
            result.error = "blocked by Cloudflare (%s)" % "; ".join(cloudflare["markers"])
            return result
        step("opened %s" % page.url)

        added = False
        for hop in range(max_hops):
            overlays = dismiss_overlays(page)
            if overlays:
                step("closed %d overlay(s)" % overlays)
            button = _first(page, ADD_TO_CART_SELECTORS)
            if button is not None:
                choose_required_options(page)
                button.scroll_into_view_if_needed()
                button.click()
                step("clicked Add to Cart on %s" % page.url)
                result.cart = wait_for_cart(page)
                added = bool(result.cart["in_cart"])
                break
            link = _same_site_link(page, PRODUCT_LINK_SELECTORS) or _same_site_link(page, CATEGORY_LINK_SELECTORS)
            if link is None:
                result.error = "no product, category or Add-to-Cart button was found on %s" % page.url
                return result
            link.click()
            try:
                page.wait_for_load_state("domcontentloaded", timeout=20000)
            except Exception:
                pass
            step("opened %s" % page.url)
        if not added:
            result.error = "the product could not be put into the cart (mage-cache-storage stays empty)"
            return result
        step("cart verified: summary_count=%s" % result.cart["summary_count"])

        origin = "%s://%s" % (urlparse(page.url).scheme, urlparse(page.url).netloc)
        _goto(page, urljoin(origin, CART_PATHS[0]))
        dismiss_overlays(page)
        proceed = _first(page, PROCEED_SELECTORS)
        if proceed is not None:
            proceed.scroll_into_view_if_needed()
            proceed.click()
            step("clicked Zur Kasse / Proceed to Checkout")
        else:
            _goto(page, urljoin(origin, CHECKOUT_PATH))
            step("opened the checkout directly")
        try:
            page.wait_for_load_state("domcontentloaded", timeout=20000)
        except Exception:
            pass
        dismiss_overlays(page)

        form = None
        for _ in range(40):
            form = _first(page, ADDRESS_FORM_SELECTORS)
            if form is not None:
                break
            page.wait_for_timeout(500)
        if form is None:
            result.error = "the checkout address form did not appear on %s" % page.url
            return result
        form.scroll_into_view_if_needed()
        page.wait_for_timeout(500)
        result.ok, result.status = True, "checkout_ready"
        step("address form is visible on %s" % page.url)
    except Exception as exc:
        result.error = "%s: %s" % (exc.__class__.__name__, str(exc).splitlines()[0][:200])
    return result
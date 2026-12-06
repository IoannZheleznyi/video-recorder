"""Tests of the address-entry scenario and the checkout flow against a mock shop in real Chromium.

The QWFV extension itself is simulated by the mock page's JavaScript (postcode autofill and
suggestion lists), so the scenario logic is tested without the real extension and without network.
"""
import functools
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

import address_entry as ae
import checkout_flow as cf

ADDRESS = ae.Address(postcode="10115", city="Berlin", street="Hauptstraße", house_no="12")


def test_text_normalization_is_case_and_space_insensitive():
    assert ae.normalize_text("  Hauptstraße ") == ae.normalize_text("HAUPTSTRASSE")
    assert ae.normalize_text("Bad\u00a0 Homburg") == "bad homburg"
    assert ae.normalize_text(None) == ""


@pytest.mark.parametrize("texts,target,expected", [
    (["Berlin"], "berlin", 0),
    (["Berlin-Mitte", "Berlin"], "Berlin", 1),
    (["Hauptplatz", "  Hauptstraße  "], "hauptstrasse", 1),
    (["Berlin, 10115"], "Berlin", 0),
    (["Berlin (Mitte)"], "Berlin", 0),
    (["Berliner Allee"], "Berlin", None),
    (["Dorf A", "Dorf B"], "Musterdorf", None),
    ([], "Berlin", None),
    (["Berlin"], "", None),
])
def test_option_matching(texts, target, expected):
    assert ae.match_option(texts, target) == expected


def test_letter_pause_is_between_500_and_700_ms():
    assert ae.LETTER_PAUSE_MS == (500, 700)
    assert ae.letter_pause_ms(lambda low, high: low) == 500
    assert ae.letter_pause_ms(lambda low, high: high) == 700
    assert all(500 <= ae.letter_pause_ms() <= 700 for _ in range(200))


def test_selectors_are_configurable_constants():
    custom = ae.Selectors(options=("div.qwfv-list > div",) + ae.Selectors().options)
    assert custom.options[0] == "div.qwfv-list > div" and '[role="option"]' in custom.options
    assert any("street[0]" in s for s in ae.Selectors().street)


class Shop(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        path, _, query = self.path.partition("?")
        flags = set(query.split("&"))
        status, headers, body = 200, {"Content-Type": "text/html; charset=utf-8"}, ""
        if path == "/":
            body = PAGE_HOME
        elif path == "/empty":
            body = "<html><body><h1>Nothing to buy</h1><a href='/about'>About</a></body></html>"
        elif path == "/p.html":
            body = PAGE_PRODUCT
        elif path == "/checkout/cart/":
            body = PAGE_CART
        elif path == "/checkout/":
            body = checkout_page(flags)
        elif path == "/cf":
            status = 403
            headers.update({"Server": "cloudflare", "CF-RAY": "x"})
            body = "<html><head><title>Just a moment...</title></head><body>Checking if the site connection is secure</body></html>"
        data = body.encode("utf-8")
        self.send_response(status)
        for key, value in headers.items():
            self.send_header(key, value)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


PAGE_HOME = """<html><head><title>Shop</title></head><body>
<div id="cookie" style="position:fixed;inset:0;background:rgba(0,0,0,.6);z-index:99"><button id="ok">Alle akzeptieren</button></div>
<script>document.getElementById('ok').onclick = () => document.getElementById('cookie').remove();</script>
<ol class="products"><li class="product-item"><a class="product-item-link" href="/p.html">Saatgut Mix</a></li></ol></body></html>"""

PAGE_PRODUCT = """<html><head><title>Saatgut Mix</title></head><body><h1>Saatgut Mix</h1>
<select class="super-attribute-select"><option value="">Bitte wählen</option><option value="1">500 g</option></select>
<button id="product-addtocart-button" type="button">In den Warenkorb</button>
<script>document.getElementById('product-addtocart-button').onclick = () => {
  if (!document.querySelector('select').value) { document.body.insertAdjacentHTML('beforeend', '<p class="mage-error">Option fehlt</p>'); return; }
  localStorage.setItem('mage-cache-storage', JSON.stringify({cart: {summary_count: 1, items: [{product_name: 'Saatgut Mix', qty: 1}], subtotalAmount: 9.9}}));
  document.body.insertAdjacentHTML('beforeend', '<div class="message-success">Added</div>');
};</script></body></html>"""

PAGE_CART = """<html><body><h1>Warenkorb</h1><button data-role="proceed-to-checkout" type="button"
onclick="location.href='/checkout/'">Zur Kasse gehen</button></body></html>"""


def checkout_page(flags):
    house = '<input name="house_number" placeholder="Hausnummer">' if "house=1" in flags else ""
    plain = "plain=1" in flags
    autofill = "autofill=1" in flags
    return """<html><head><title>Checkout</title><style>
.sug{position:absolute;background:#fff;border:1px solid #888;margin:0;padding:0;list-style:none;min-width:240px}
.sug li, .sug div{padding:4px 8px;cursor:pointer}</style></head><body><h1>Lieferadresse</h1>
<form id="co-shipping-form" onsubmit="return false" style="position:relative">
<input name="email" placeholder="E-Mail"><br>
<select name="country_id"><option value="">Bitte wählen</option><option value="FR">%s</option><option value="DE">Deutschland</option></select><br>
<input name="postcode" placeholder="PLZ"><br><input name="city" placeholder="Ort"><br>
<input name="street[0]" placeholder="Straße"><br>%s</form>
<script>
const PLAIN = %s, AUTOFILL = %s;
const CITIES = {'10115': ['Berlin'], '99999': ['Dorf A', 'Dorf B', 'Musterdorf']};
const STREETS = ['Hauptstraße', 'Hauptplatz', 'Bahnhofstraße'];
const f = document.getElementById('co-shipping-form');
const q = (n) => f.querySelector('[name="' + n + '"]');
let list = null;
document.addEventListener('keydown', (e) => { if (e.key === 'Escape') hide(); });
function hide() { if (list) { list.remove(); list = null; } }
function show(input, items) {
  hide();
  if (!items.length) return;
  list = document.createElement(PLAIN ? 'div' : 'ul');
  list.className = 'sug';
  if (!PLAIN) list.setAttribute('role', 'listbox');
  const r = input.getBoundingClientRect();
  list.style.left = (r.left + window.scrollX) + 'px'; list.style.top = (r.bottom + window.scrollY) + 'px';
  for (const text of items) {
    const item = document.createElement(PLAIN ? 'div' : 'li');
    if (!PLAIN) item.setAttribute('role', 'option');
    item.textContent = text;
    item.onclick = () => { input.value = text; hide(); };
    list.appendChild(item);
  }
  document.body.appendChild(list);
}
q('postcode').addEventListener('input', () => {
  const cities = CITIES[q('postcode').value] || [];
  if (AUTOFILL && cities.length === 1) setTimeout(() => { q('city').value = cities[0]; }, 350);
});
q('city').addEventListener('input', () => setTimeout(() => {
  const typed = q('city').value.toLowerCase(), cities = CITIES[q('postcode').value] || [];
  show(q('city'), typed ? cities.filter((c) => c.toLowerCase().startsWith(typed)) : []);
}, 150));
q('street[0]').addEventListener('input', () => setTimeout(() => {
  const typed = q('street[0]').value.toLowerCase();
  show(q('street[0]'), typed.length >= 2 ? STREETS.filter((s) => s.toLowerCase().startsWith(typed)) : []);
}, 150));
</script></body></html>""" % ("Frankreich" if "nogermany=1" not in flags else "Frankreich", house, "true" if plain else "false",
                              "true" if autofill else "false")


@pytest.fixture
def shop():
    server = ThreadingHTTPServer(("127.0.0.1", 0), Shop)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield "http://127.0.0.1:%d" % server.server_address[1]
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


def with_page(body, viewport=(1280, 720)):
    from playwright.sync_api import sync_playwright
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        context = browser.new_context(viewport={"width": viewport[0], "height": viewport[1]})
        try:
            return body(context.new_page(), context)
        finally:
            browser.close()


FAST = dict(pause_ms=lambda: 30, step_pause_ms=40)


@needs_browser
def test_city_is_autofilled_then_street_is_picked_and_the_house_number_appended(shop):
    def body(page, context):
        page.goto(shop + "/checkout/?autofill=1")
        return ae.run_address_entry(page, ADDRESS, **FAST), page.input_value("[name='street[0]']"), page.input_value("[name=city]")

    result, street, city = with_page(body)
    assert result.error is None and result.completed
    assert result.country_set and result.country_value == "Deutschland"
    assert result.city_autofilled is True and result.city_selected is False and city == "Berlin"
    assert result.street_suggested is True and street == "Hauptstraße 12"
    assert result.house_no_mode == "appended after the street"


@needs_browser
def test_city_is_typed_letter_by_letter_and_picked_by_mouse_when_not_autofilled(shop):
    pauses = []

    def pause():
        pauses.append(1)
        return 30

    def body(page, context):
        page.goto(shop + "/checkout/")
        return ae.run_address_entry(page, ae.Address("99999", "Musterdorf", "Hauptstraße", "5"),
                                    pause_ms=pause, step_pause_ms=40), page.input_value("[name=city]")

    result, city = with_page(body)
    assert result.city_autofilled is False and result.city_selected is True and city == "Musterdorf"
    assert len(pauses) >= 2


@needs_browser
def test_a_pause_follows_every_typed_letter_and_the_list_is_checked_each_time(shop):
    waited = []

    def body(page, context):
        page.goto(shop + "/checkout/")
        original = page.wait_for_timeout
        page.wait_for_timeout = lambda ms: (waited.append(ms), original(1))[1]
        field = page.locator("[name=city]")
        page.fill("[name=postcode]", "99999")
        return ae.type_and_pick(page, field, "Dorf B", ae.Selectors().options, pause_ms=lambda: 555)

    picked, letters = with_page(body)
    assert picked is True and letters <= 6
    assert waited.count(555) == letters


@needs_browser
def test_separate_house_number_field_is_filled_instead_of_appending(shop):
    def body(page, context):
        page.goto(shop + "/checkout/?autofill=1&house=1")
        return (ae.run_address_entry(page, ADDRESS, **FAST), page.input_value("[name='street[0]']"),
                page.input_value("[name=house_number]"))

    result, street, house = with_page(body)
    assert result.house_no_mode == "separate field" and street == "Hauptstraße" and house == "12"


@needs_browser
def test_generic_fallback_finds_suggestions_without_any_known_selector(shop):
    def body(page, context):
        page.goto(shop + "/checkout/?autofill=1&plain=1")
        return ae.run_address_entry(page, ADDRESS, **FAST), page.input_value("[name='street[0]']")

    result, street = with_page(body)
    assert result.street_suggested is True and street == "Hauptstraße 12"


@needs_browser
def test_street_without_suggestion_is_reported_but_the_scenario_continues(shop):
    def body(page, context):
        page.goto(shop + "/checkout/?autofill=1")
        return ae.run_address_entry(page, ae.Address("10115", "Berlin", "Unbekannte Gasse", "3"), **FAST)

    result = with_page(body)
    assert result.street_suggested is False and result.house_no_added and result.completed


@needs_browser
def test_missing_country_option_is_an_error_and_nothing_else_is_filled(shop):
    def body(page, context):
        page.goto(shop + "/checkout/")
        page.evaluate("document.querySelector('option[value=DE]').remove()")
        return ae.run_address_entry(page, ADDRESS, **FAST), page.input_value("[name=postcode]")

    result, postcode = with_page(body)
    assert result.error and not result.completed and postcode == ""


@needs_browser
def test_unrelated_fields_stay_empty(shop):
    def body(page, context):
        page.goto(shop + "/checkout/?autofill=1")
        ae.run_address_entry(page, ADDRESS, **FAST)
        return page.input_value("[name=email]")

    assert with_page(body) == ""


@needs_browser
def test_checkout_flow_closes_the_overlay_picks_options_and_reaches_the_form(shop):
    steps = []

    def body(page, context):
        result = cf.reach_checkout(page, shop + "/", steps.append)
        return result, page.url

    result, url = with_page(body)
    assert result.ok and result.status == "checkout_ready", result.error
    assert result.cart["in_cart"] is True and result.cart["summary_count"] == 1
    assert url.endswith("/checkout/")
    joined = " | ".join(steps)
    assert "closed" in joined and "Add to Cart" in joined and "address form is visible" in joined


@needs_browser
def test_checkout_flow_reports_cloudflare_and_unusable_shops(shop):
    def body(page, context):
        return cf.reach_checkout(page, shop + "/cf"), cf.reach_checkout(page, shop + "/empty")

    blocked, empty = with_page(body)
    assert blocked.ok is False and blocked.status == "blocked_cloudflare" and "Just a moment" in blocked.error
    assert empty.ok is False and "no product" in empty.error
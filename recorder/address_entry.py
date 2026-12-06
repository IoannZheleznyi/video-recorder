"""address_entry.py - the address-entry scenario of the checkout recording.

Everything here works on a Playwright (sync API) page that already shows the delivery
address form of a Magento checkout in which the QWFV extension is active:

    1. country = Deutschland (confirmed before anything else)
    2. real click into the postcode field, type the postcode
    3. check whether the extension autofilled the city (polls a short while)
    4. only if not autofilled: type the city letter by letter, 500-700 ms after every
       letter look for the target city in the suggestion list, select it with a mouse click
    5. type the street letter by letter the same way and select it with a mouse click
    6. append " " + house number after the street (or fill a separate house-number field)

The order is never submitted and no unrelated field is touched. The suggestion list is
rendered by the extension, so its DOM is not known in advance: the option selectors are a
configurable constant (Selectors.options), with a generic "visible element below the input
whose text equals the target" search as the fallback.
"""
from __future__ import annotations

import random
import re
from dataclasses import dataclass, field
from typing import Callable, Optional, Sequence

LETTER_PAUSE_MS = (500, 700)
AUTOFILL_TICK_MS = 250
AUTOFILL_TICKS = 12
STEP_PAUSE_MS = 700
GERMANY_LABELS = ("Deutschland", "Germany")


@dataclass
class Selectors:
    """CSS selectors of the form fields and of the suggestion options (all configurable)."""
    country: tuple = ('select[name="country_id"]', 'select[name*="country" i]', "#country_id",
                      'select[autocomplete="country"]', 'input[name*="country" i]')
    postcode: tuple = ('input[name="postcode"]', 'input[name*="postcode" i]',
                       'input[autocomplete="postal-code"]', 'input[id*="postcode" i]', 'input[name*="zip" i]')
    city: tuple = ('input[name="city"]', 'input[name*="city" i]', 'input[autocomplete="address-level2"]',
                   'input[id*="city" i]')
    street: tuple = ('input[name="street[0]"]', 'input[name*="street" i]',
                     'input[autocomplete="address-line1"]', 'input[autocomplete="street-address"]')
    house_no: tuple = ('input[name*="house" i]', 'input[name*="hausnummer" i]', 'input[id*="house" i]',
                       'input[placeholder*="Hausnummer" i]')
    options: tuple = ('[role="option"]', '[role="listbox"] li', "ul.ui-autocomplete li",
                      ".autocomplete-suggestions > *", ".pac-item", ".tt-suggestion", ".qwfv-suggestion",
                      '[class*="suggest" i] li', '[class*="autocomplete" i] li')


@dataclass
class Address:
    postcode: str
    city: str
    street: str
    house_no: str


@dataclass
class EntryResult:
    country_set: bool = False
    country_value: str = ""
    postcode_entered: bool = False
    city_autofilled: Optional[bool] = None
    city_value: str = ""
    city_selected: bool = False
    street_suggested: bool = False
    street_value: str = ""
    house_no_added: bool = False
    house_no_mode: str = ""
    steps: list = field(default_factory=list)
    error: Optional[str] = None

    @property
    def completed(self) -> bool:
        return self.error is None and self.country_set and self.postcode_entered and self.house_no_added


class AddressEntryError(RuntimeError):
    """A required form field was not found or did not accept the value."""


def normalize_text(text: Optional[str]) -> str:
    """Comparison key: trimmed, whitespace collapsed, case-insensitive (casefold: 'Straße' == 'STRASSE')."""
    return re.sub(r"\s+", " ", (text or "")).strip().casefold()


def match_option(texts: Sequence[str], target: str) -> Optional[int]:
    """Index of the option for the target value, or None.

    An option whose text equals the target (case-insensitive, trimmed) wins; otherwise the first
    option that starts with the target followed by a separator ("Berlin, 10115", "Berlin (Mitte)").
    """
    wanted = normalize_text(target)
    if not wanted:
        return None
    keys = [normalize_text(text) for text in texts]
    for index, key in enumerate(keys):
        if key == wanted:
            return index
    for index, key in enumerate(keys):
        if key.startswith(wanted) and len(key) > len(wanted) and not key[len(wanted)].isalnum():
            return index
    return None


def letter_pause_ms(rng: Callable[[float, float], float] = random.uniform) -> int:
    """The 500-700 ms pause after every typed letter."""
    return int(rng(*LETTER_PAUSE_MS))


OPTIONS_JS = """
(elements) => elements.map((e) => ({
  text: (e.innerText || e.textContent || '').trim(),
  visible: !!(e.offsetWidth || e.offsetHeight || e.getClientRects().length),
}))
"""

GENERIC_OPTION_JS = """
(input, target) => {
  const norm = (s) => (s || '').toLowerCase().replace(/ß/g, 'ss').replace(/\\s+/g, ' ').trim();
  const wanted = norm(target);
  const box = input.getBoundingClientRect();
  const nodes = document.querySelectorAll('li, div, span, a, p, td, button, [role="option"]');
  for (const node of nodes) {
    if (node === input || node.contains(input) || node.children.length > 1) continue;
    const rect = node.getBoundingClientRect();
    if (!(rect.width && rect.height)) continue;
    if (rect.top < box.top - 4 || rect.top > box.bottom + 600) continue;
    if (rect.right < box.left - 200 || rect.left > box.right + 200) continue;
    const text = norm(node.innerText || node.textContent);
    const ok = text === wanted ||
      (text.startsWith(wanted) && text.length > wanted.length && !/[a-z0-9]/.test(text[wanted.length]));
    if (!ok) continue;
    const mark = 'm' + Math.random().toString(36).slice(2, 10);
    node.setAttribute('data-qwfv-pick', mark);
    return '[data-qwfv-pick="' + mark + '"]';
  }
  return null;
}
"""


def first_visible(page, selectors: Sequence[str]):
    """The first visible element that matches any of the selectors, or None."""
    for selector in selectors:
        locator = page.locator(selector)
        try:
            count = min(locator.count(), 8)
        except Exception:
            continue
        for index in range(count):
            candidate = locator.nth(index)
            try:
                if candidate.is_visible():
                    return candidate
            except Exception:
                continue
    return None


def require_field(page, selectors: Sequence[str], name: str):
    found = first_visible(page, selectors)
    if found is None:
        raise AddressEntryError("the %s field was not found on the form" % name)
    return found


def find_option(page, field_locator, target: str, option_selectors: Sequence[str]):
    """Locator of the visible suggestion for the target, or None."""
    for selector in option_selectors:
        locator = page.locator(selector)
        try:
            items = locator.evaluate_all(OPTIONS_JS)
        except Exception:
            continue
        shown = [(index, item["text"]) for index, item in enumerate(items) if item["visible"] and item["text"]]
        match = match_option([text for _, text in shown], target)
        if match is not None:
            return locator.nth(shown[match][0])
    try:
        marked = field_locator.evaluate(GENERIC_OPTION_JS, target)
    except Exception:
        marked = None
    return page.locator(marked) if marked else None


def read_value(field_locator) -> str:
    try:
        return (field_locator.input_value() or "").strip()
    except Exception:
        return ""


def wait_for_autofill(page, field_locator, ticks: int = AUTOFILL_TICKS, tick_ms: int = AUTOFILL_TICK_MS) -> str:
    """Poll the field for a short while; the extension fills dependent fields asynchronously."""
    for _ in range(ticks):
        value = read_value(field_locator)
        if value:
            return value
        page.wait_for_timeout(tick_ms)
    return read_value(field_locator)


def type_and_pick(page, field_locator, text: str, option_selectors: Sequence[str],
                  pause_ms: Callable[[], int] = letter_pause_ms):
    """Type letter by letter; after every letter wait 500-700 ms and look for the suggestion.

    The suggestion is selected with a real mouse click as soon as it shows up.
    Returns (picked, letters_typed).
    """
    field_locator.click()
    if read_value(field_locator):
        field_locator.fill("")
    for count, letter in enumerate(text, start=1):
        field_locator.press_sequentially(letter)
        page.wait_for_timeout(pause_ms())
        option = find_option(page, field_locator, text, option_selectors)
        if option is not None:
            option.click()
            page.wait_for_timeout(400)
            return True, count
    return False, len(text)


def set_country(page, selectors: Selectors, labels: Sequence[str] = GERMANY_LABELS) -> tuple:
    """Select Deutschland and confirm the value. Returns (ok, shown value)."""
    country = require_field(page, selectors.country, "country")
    tag = country.evaluate("el => el.tagName.toLowerCase()")
    if tag == "select":
        country.hover()
        chosen = False
        for label in labels:
            try:
                country.select_option(label=label)
                chosen = True
                break
            except Exception:
                continue
        if not chosen:
            country.select_option(value="DE")
        shown = country.evaluate("el => (el.options[el.selectedIndex] || {}).text || el.value")
        value = country.input_value()
        ok = value.upper() == "DE" or normalize_text(shown) in {normalize_text(label) for label in labels}
        return ok, (shown or value).strip()
    picked, _ = type_and_pick(page, country, labels[0], selectors.options)
    shown = read_value(country)
    ok = normalize_text(shown) in {normalize_text(label) for label in labels}
    return ok or picked, shown


def run_address_entry(page, address: Address, selectors: Optional[Selectors] = None,
                      log: Callable[[str], None] = lambda message: None,
                      pause_ms: Callable[[], int] = letter_pause_ms,
                      step_pause_ms: int = STEP_PAUSE_MS) -> EntryResult:
    """The core scenario; never raises for a missing suggestion, only for a missing required field."""
    selectors = selectors or Selectors()
    result = EntryResult()

    def step(message: str):
        result.steps.append(message)
        log(message)

    try:
        ok, shown = set_country(page, selectors)
        result.country_set, result.country_value = ok, shown
        step("country: %s (%s)" % (shown, "confirmed" if ok else "NOT confirmed"))
        if not ok:
            raise AddressEntryError("the country could not be set to Deutschland (shows %r)" % shown)
        page.wait_for_timeout(step_pause_ms)

        postcode = require_field(page, selectors.postcode, "postcode")
        postcode.click()
        if read_value(postcode):
            postcode.fill("")
        postcode.press_sequentially(address.postcode, delay=110)
        result.postcode_entered = True
        step("postcode typed: %s" % address.postcode)

        city = require_field(page, selectors.city, "city")
        filled = wait_for_autofill(page, city)
        result.city_autofilled = bool(filled)
        if filled:
            result.city_value = filled
            step("city autofilled by the extension: %s" % filled)
        else:
            step("city not autofilled, typing it letter by letter")
            picked, letters = type_and_pick(page, city, address.city, selectors.options, pause_ms)
            result.city_selected = picked
            result.city_value = read_value(city)
            step("city %s after %d letter(s): %s" % ("selected" if picked else "NOT suggested", letters, result.city_value))
        page.wait_for_timeout(step_pause_ms)

        street = require_field(page, selectors.street, "street")
        picked, letters = type_and_pick(page, street, address.street, selectors.options, pause_ms)
        result.street_suggested = picked
        step("street %s after %d letter(s)" % ("selected from the suggestions" if picked else "NOT suggested", letters))
        page.wait_for_timeout(step_pause_ms // 2)

        separate = first_visible(page, selectors.house_no)
        if separate is not None:
            try:
                street.press("Escape")
            except Exception:
                pass
            try:
                separate.click(timeout=5000)
            except Exception:
                separate.click(force=True)
            separate.press_sequentially(address.house_no, delay=110)
            result.house_no_mode = "separate field"
            result.house_no_added = True
        else:
            current = read_value(street)
            if normalize_text(current).endswith(normalize_text(address.house_no)) and current != address.street:
                result.house_no_mode = "already in the street value"
            else:
                street.press("End")
                street.press_sequentially(" " + address.house_no, delay=110)
                result.house_no_mode = "appended after the street"
            result.house_no_added = True
        result.street_value = read_value(street)
        step("house number %s: %s" % (result.house_no_mode, address.house_no))
        page.wait_for_timeout(step_pause_ms)
    except AddressEntryError as exc:
        result.error = str(exc)
        step("ERROR: %s" % exc)
    except Exception as exc:
        result.error = "%s: %s" % (exc.__class__.__name__, str(exc).splitlines()[0][:200])
        step("ERROR: %s" % result.error)
    return result
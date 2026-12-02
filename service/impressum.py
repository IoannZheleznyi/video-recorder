"""impressum.py - Impressum / Imprint extraction helpers and the DeepSeek client.

Pipeline used by enrich_companies.py (every step is a plain function, so it can
be unit-tested without network access):

    normalize_url -> find_impressum_link -> extract_visible_text
        -> optimize_text (token budget) -> extract_with_deepseek -> decide_status

Token optimization (optimize_text)
----------------------------------
An Impressum page is mostly noise; the legally relevant block is small and
contiguous. If the visible text is under MAX_TEXT_CHARS it is sent unchanged.
Otherwise:

 1. strip_boilerplate: drop menu / cookie / copyright lines (never a line that
    contains contact data).
 2. Head anchor: the first line that starts with a heading that opens the legal
    section ("Impressum", "Angaben gemäß § 5 TMG", "Anbieter", ...). Everything
    before it (minus a small margin) is cut.
 3. Tail anchors: unmistakable patterns of legally required data (phone, VAT id,
    e-mail, Handelsregister, "vertreten durch" ...). The legal block ends shortly
    after the LAST such match, so the text is cut TAIL_MARGIN characters later.
    Long disclaimers ("Haftung für Inhalte", "Streitschlichtung", ...) often
    repeat words like "verantwortlich" and would push the cut point far to the
    end, so signals after the first disclaimer heading are ignored as long as
    there is at least one signal before it.
 4. Verification: the result must still contain the head anchor (if there was
    one) and at least one strong signal; otherwise the whole text is used.
 5. Last resort: if the text is still too long, keep the first and the last
    MAX_TEXT_CHARS/2 characters (legal data is rarely in the very middle).
"""
import json
import os
import re
import time
from dataclasses import dataclass, field
from enum import IntEnum
from typing import Callable, Dict, Optional, Tuple
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup


class CompanyStatus(IntEnum):
    """Values of companies.status (NULL = pending, not processed yet)."""
    OK = 0
    NO_IMPRESSUM_LINK_FOUND = 1
    PARSING_FAILED = 2
    ADDRESS_INCOMPLETE = 3
    ERROR = 4
    NO_WEBSITE = 5


def status_name(status):
    if status is None:
        return "PENDING"
    try:
        return CompanyStatus(status).name
    except ValueError:
        return str(status)


MAX_TEXT_CHARS = int(os.environ.get("MAX_TEXT_CHARS", "8000"))
TAIL_MARGIN = 400
HEAD_MARGIN = 60
MIN_TEXT_CHARS = 40

USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)
FETCH_TIMEOUT = (10, 25)

DEEPSEEK_BASE_URL = os.environ.get("DEEPSEEK_BASE_URL", "https://api.deepseek.com")
DEEPSEEK_MODEL = os.environ.get("DEEPSEEK_MODEL", "deepseek-chat")
DEEPSEEK_MAX_TOKENS = 1024
DEEPSEEK_RETRIES = 2
DEEPSEEK_TIMEOUT = 60

SYSTEM_PROMPT = """\
You extract legally required company information ("Impressum" / "Imprint") from
German-language website text.
Return ONLY a valid JSON object (no markdown fences, no commentary) that parses
with json.loads. The JSON must have exactly these keys:
{
  "company_name": "<string or null>",
  "postal_address": {
    "street": "<string or null>",
    "house_no": "<string or null>",
    "postcode": "<string or null>",
    "city": "<string or null>",
    "country": "<string or null>"
  },
  "handelsregister": "<string or null>",
  "vat_number": "<string or null>",
  "phone": "<string or null>",
  "email": "<string or null>",
  "responsible_person": "<string or null>"
}
Rules:
- Extract ONLY information actually present in the text; use null when absent.
- Do not invent or guess values.
- phone: keep the international format when possible (e.g. +49 ...).
- vat_number: German VAT ids look like DE followed by 9 digits.
- email: lowercase.
- responsible_person: the named person or role legally responsible for the
  content (e.g. Geschaeftsfuehrer, Vorstand, "inhaltlich verantwortlich").
- Output valid JSON only.
"""

USER_PROMPT = "Extract the Impressum data from the text below and return JSON:\n\n%s"

ADDRESS_KEYS = ("street", "house_no", "postcode", "city", "country")
COMPLETE_ADDRESS_KEYS = ("street", "house_no", "postcode", "city")


def estimate_tokens(text_or_length):
    """Rough token estimate: about 4 characters per token."""
    length = text_or_length if isinstance(text_or_length, int) else len(text_or_length)
    return length // 4


def normalize_url(web):
    """None for an empty value, https:// is added when there is no scheme.

    Raises ValueError if the value cannot be a web address.
    """
    value = (web or "").strip()
    if not value:
        return None
    if value.startswith("//"):
        value = "https:" + value
    elif not re.match(r"^[a-zA-Z][a-zA-Z0-9+.\-]*://", value):
        value = "https://" + value
    parsed = urlparse(value)
    if parsed.scheme not in ("http", "https") or not parsed.netloc or " " in parsed.netloc:
        raise ValueError("invalid web address: %r" % web)
    return value


def make_soup(content):
    try:
        return BeautifulSoup(content, "lxml")
    except Exception:
        return BeautifulSoup(content, "html.parser")


def fetch_page(url, session=None):
    """GET a page; returns (final_url, content bytes). Raises requests exceptions on failure."""
    getter = session.get if session is not None else requests.get
    response = getter(url, headers={"User-Agent": USER_AGENT, "Accept-Language": "de,en;q=0.8"},
                      timeout=FETCH_TIMEOUT, allow_redirects=True)
    response.raise_for_status()
    return response.url or url, response.content


def find_impressum_link(content, base_url):
    """Absolute URL of the Impressum / Imprint link, or None.

    1. an <a> whose visible text (stripped, lower-cased) is "impressum" or "imprint"
    2. otherwise an <a> whose href contains "impressum" or "imprint"
    """
    soup = content if isinstance(content, BeautifulSoup) else make_soup(content)
    anchors = [a for a in soup.find_all("a", href=True) if _usable_href(a["href"])]
    for anchor in anchors:
        if anchor.get_text(" ", strip=True).strip().lower() in ("impressum", "imprint"):
            return urljoin(base_url, anchor["href"].strip())
    for anchor in anchors:
        href = anchor["href"].lower()
        if "impressum" in href or "imprint" in href:
            return urljoin(base_url, anchor["href"].strip())
    return None


def _usable_href(href):
    href = href.strip().lower()
    return bool(href) and not href.startswith(("#", "javascript:", "mailto:", "tel:"))


REMOVED_TAGS = ["script", "style", "noscript", "svg", "nav", "header", "footer", "form"]
ALWAYS_REMOVED_TAGS = ["script", "style", "noscript", "svg"]
BLOCK_TAGS = ["p", "div", "br", "li", "ul", "ol", "h1", "h2", "h3", "h4", "h5", "h6", "tr",
              "section", "article", "address", "table", "dd", "dt", "blockquote", "main", "aside"]


def normalize_whitespace(text):
    lines = [re.sub(r"[ \t\u00a0\u200b]+", " ", line).strip() for line in text.splitlines()]
    return "\n".join(line for line in lines if line)


def _visible_text(content, removed_tags):
    soup = make_soup(content)
    for tag in soup(removed_tags):
        tag.decompose()
    for tag in soup.find_all(BLOCK_TAGS):
        tag.insert_before("\n")
        tag.insert_after("\n")
    return normalize_whitespace(soup.get_text(" "))


def extract_visible_text(content):
    """Visible text of a page (no HTML): scripts, navigation, header, footer and forms removed.

    Some sites put the legal text into <header>/<footer>; if the cleaned text is
    almost empty, or has no contact data while the full page has, only scripts and
    styles are removed.
    """
    text = _visible_text(content, REMOVED_TAGS)
    if len(text) < MIN_TEXT_CHARS or not has_strong_signal(text):
        relaxed = _visible_text(content, ALWAYS_REMOVED_TAGS)
        if len(text) < MIN_TEXT_CHARS and len(relaxed) > len(text):
            text = relaxed
        elif has_strong_signal(relaxed):
            text = relaxed
    return text


PHONE = r"(?:\+|\b00)\s?\d{1,3}[\s().\-/]*\d[\d\s().\-/]{5,}\d"
PHONE_LABELLED = r"\b(?:tel(?:efon)?|fon|phone|mobil(?:e)?)\b\.?\s*:?\s*[+(\d]"
VAT = (r"\bDE\s?\d{9}\b|"
       r"(?i:\b(?:ust|umsatzsteuer|vat)[\w\s.\-]{0,25}(?:id|nr|number)[\w\s.\-]{0,8}:?\s*[A-Z]{2}\s?\d{8,12}\b)")
EMAIL = r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}"
REGISTER = r"\bHR[AB]\s?\d+|\bregistergericht\b|\bamtsgericht\b|\bhandelsregister\b|\bcommercial register\b"
RESPONSIBLE = (r"\bverantwortlich\b|\bvertreten durch\b|\bgesch[aä]ftsf[uü]hrer(?:in)?\b|"
               r"\bvertretungsberechtigt\b|\bgesellschafter\b|\binhaber(?:in)?\b|"
               r"\brepresented by\b|\bmanaging director\b")

STRONG_PATTERNS = [
    re.compile(PHONE),
    re.compile(PHONE_LABELLED, re.IGNORECASE),
    re.compile(VAT),
    re.compile(EMAIL),
    re.compile(REGISTER, re.IGNORECASE),
    re.compile(RESPONSIBLE, re.IGNORECASE),
]
CONTACT_PATTERNS = STRONG_PATTERNS[:5]

HEAD_ANCHOR = re.compile(
    r"^[ \t]*(?:impressum|imprint|legal notice|diensteanbieter|anbieter|"
    r"angaben\s+gem[aä]e?[sß]{1,2}\s*§\s*5|information pursuant to)\b",
    re.IGNORECASE | re.MULTILINE)

DISCLAIMER_START = re.compile(
    r"^[ \t]*(?:haftung\s+f[uü]r\s+(?:inhalte|links)|haftungsausschluss|urheberrecht|"
    r"streitschlichtung|(?:online-)?streitbeilegung|verbraucherstreitbeilegung|disclaimer|"
    r"datenschutz(?:erkl[aä]rung)?\b)",
    re.IGNORECASE | re.MULTILINE)

BOILERPLATE_LINES = {
    "datenschutz", "datenschutzerklärung", "datenschutzerklaerung", "agb",
    "allgemeine geschäftsbedingungen", "widerrufsbelehrung", "widerrufsrecht", "versand",
    "versandkosten", "zahlung", "zahlungsarten", "kontakt", "startseite", "home", "menü", "menu",
    "navigation", "suche", "warenkorb", "anmelden", "login", "registrieren", "newsletter",
    "cookies", "cookie-einstellungen", "cookie einstellungen", "alle akzeptieren", "akzeptieren",
    "ablehnen", "einstellungen", "deutsch", "english", "français", "italiano", "español",
    "nach oben", "top", "privacy policy", "terms", "terms and conditions", "sitemap",
    "skip to content", "zum inhalt springen", "mehr erfahren", "mehr lesen", "schließen",
}
BOILERPLATE_REGEXES = [
    (re.compile(r"cookie", re.IGNORECASE), 250),
    (re.compile(r"^(?:©|\(c\)|copyright)", re.IGNORECASE), 160),
    (re.compile(r"alle rechte vorbehalten|all rights reserved", re.IGNORECASE), 160),
]


def has_contact_signal(text):
    return any(pattern.search(text) for pattern in CONTACT_PATTERNS)


def has_strong_signal(text):
    return any(pattern.search(text) for pattern in STRONG_PATTERNS)


def strip_boilerplate(text):
    """Drop menu, cookie-banner and copyright lines; keep the first 'Impressum' line only."""
    result = []
    seen_impressum = False
    for line in text.splitlines():
        stripped = line.strip()
        key = re.sub(r"[\s|•·\-–—:]+$", "", stripped.lower())
        if key in ("impressum", "imprint"):
            if seen_impressum:
                continue
            seen_impressum = True
            result.append(line)
            continue
        if has_contact_signal(stripped):
            result.append(line)
            continue
        if key in BOILERPLATE_LINES:
            continue
        if any(len(stripped) <= limit and regex.search(stripped) for regex, limit in BOILERPLATE_REGEXES):
            continue
        result.append(line)
    return "\n".join(result)


@dataclass
class Optimized:
    text: str
    strategy: str
    before_chars: int
    after_chars: int

    @property
    def before_tokens(self):
        return estimate_tokens(self.before_chars)

    @property
    def after_tokens(self):
        return estimate_tokens(self.after_chars)

    @property
    def saved_percent(self):
        if not self.before_chars:
            return 0.0
        return 100.0 * (self.before_chars - self.after_chars) / self.before_chars

    def describe(self):
        return "%d -> %d chars (~%d -> ~%d tokens, -%.0f%%, %s)" % (
            self.before_chars, self.after_chars, self.before_tokens, self.after_tokens,
            self.saved_percent, self.strategy)


def head_tail_window(text, max_chars):
    half = max_chars // 2
    if len(text) <= max_chars:
        return text
    return text[:half].rstrip() + "\n...\n" + text[-half:].lstrip()


def _line_start(text, position):
    return text.rfind("\n", 0, max(position, 0)) + 1


def _line_end(text, position):
    end = text.find("\n", position)
    return len(text) if end == -1 else end


def _sandwich(text, head_margin, tail_margin):
    """Cut head and tail around the legal block; None if no cut point can be found."""
    anchor = HEAD_ANCHOR.search(text)
    head_start = _line_start(text, anchor.start() - head_margin) if anchor else 0

    limit = len(text)
    disclaimer = DISCLAIMER_START.search(text, anchor.end() if anchor else 0)
    if disclaimer and any(p.search(text[head_start:disclaimer.start()]) for p in STRONG_PATTERNS):
        limit = disclaimer.start()

    last_end = -1
    for pattern in STRONG_PATTERNS:
        for match in pattern.finditer(text, head_start, limit):
            last_end = max(last_end, match.end())
    if last_end < 0:
        return None
    end = min(_line_end(text, min(last_end + tail_margin, len(text))), limit)
    return text[head_start:end].strip("\n"), bool(anchor)


def optimize_text(text, max_chars=None, head_margin=HEAD_MARGIN, tail_margin=TAIL_MARGIN):
    """Reduce the text to the legally relevant block (see the module docstring)."""
    max_chars = MAX_TEXT_CHARS if max_chars is None else max_chars
    before = len(text)
    if before <= max_chars:
        return Optimized(text, "unchanged", before, before)

    cleaned = strip_boilerplate(text)
    cut = _sandwich(cleaned, head_margin, tail_margin)
    if cut is not None:
        candidate, had_anchor = cut
        verified = has_strong_signal(candidate) and (not had_anchor or HEAD_ANCHOR.search(candidate))
        if verified:
            strategy = "sandwich"
            if len(candidate) > max_chars:
                candidate = head_tail_window(candidate, max_chars)
                strategy = "sandwich+window"
            return Optimized(candidate, strategy, before, len(candidate))

    if len(cleaned) <= max_chars:
        return Optimized(cleaned, "boilerplate-only", before, len(cleaned))
    window = head_tail_window(cleaned, max_chars)
    return Optimized(window, "head-tail-window", before, len(window))


def clean_value(value):
    """None for empty values and typical 'nothing found' markers, otherwise a stripped string."""
    if value is None or isinstance(value, (dict, list)):
        return None
    text = str(value).strip()
    if not text or text.lower() in ("null", "none", "n/a", "-", "unknown"):
        return None
    return text


def address_parts(data):
    address = data.get("postal_address")
    if not isinstance(address, dict):
        address = {}
    return {key: clean_value(address.get(key)) for key in ADDRESS_KEYS}


def has_detected_fields(data):
    if not isinstance(data, dict) or not data:
        return False
    if any(clean_value(data.get(key)) for key in
           ("company_name", "handelsregister", "vat_number", "phone", "email", "responsible_person")):
        return True
    if any(address_parts(data).values()):
        return True
    return bool(clean_value(data.get("postal_address")))


def is_address_complete(data):
    parts = address_parts(data)
    return all(parts[key] for key in COMPLETE_ADDRESS_KEYS)


def decide_status(data):
    """2 = nothing detected, 3 = address incomplete, 0 = OK (see §4.6 of the task)."""
    if not has_detected_fields(data):
        return CompanyStatus.PARSING_FAILED
    if not is_address_complete(data):
        return CompanyStatus.ADDRESS_INCOMPLETE
    return CompanyStatus.OK


def join_address(data):
    parts = address_parts(data)
    if not any(parts.values()):
        return clean_value(data.get("postal_address"))
    street = " ".join(p for p in (parts["street"], parts["house_no"]) if p)
    city = " ".join(p for p in (parts["postcode"], parts["city"]) if p)
    return ", ".join(p for p in (street, city, parts["country"]) if p) or None


def to_db_fields(data, csv_company_name):
    """Column values for the extracted data (legal_name falls back to the CSV name)."""
    email = clean_value(data.get("email"))
    return {
        "legal_name": clean_value(data.get("company_name")) or csv_company_name,
        "postal_address": join_address(data),
        "handelsregister": clean_value(data.get("handelsregister")),
        "vat_number": clean_value(data.get("vat_number")),
        "phone": clean_value(data.get("phone")),
        "email": email.lower() if email else None,
        "responsible_person": clean_value(data.get("responsible_person")),
    }


class DeepSeekError(RuntimeError):
    """Network error, HTTP error or an unusable API answer (company status ERROR)."""


@dataclass
class Extraction:
    data: Dict
    prompt_tokens: int = 0
    completion_tokens: int = 0
    attempts: int = 0
    raw: list = field(default_factory=list)


def parse_json_content(content):
    """Parse the model output as a JSON object; None if it is blank or not valid JSON."""
    if content is None:
        return None
    text = content.strip()
    if not text:
        return None
    fenced = re.match(r"^```(?:json)?\s*(.*?)\s*```$", text, re.DOTALL | re.IGNORECASE)
    if fenced:
        text = fenced.group(1)
    try:
        data = json.loads(text)
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def build_payload(text, model=None, max_tokens=DEEPSEEK_MAX_TOKENS):
    return {
        "model": model or DEEPSEEK_MODEL,
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": USER_PROMPT % text},
        ],
        "response_format": {"type": "json_object"},
        "max_tokens": max_tokens,
        "temperature": 0,
    }


def extract_with_deepseek(text, api_key, model=None, base_url=None, retries=DEEPSEEK_RETRIES,
                          backoff=1.0, timeout=DEEPSEEK_TIMEOUT, session=None,
                          sleep: Callable = time.sleep):
    """Ask DeepSeek (JSON mode) for the structured Impressum data.

    Blank or non-JSON answers are retried (the API returns blank content when it
    could not produce valid JSON); after the last retry an empty dict is returned
    (company status PARSING_FAILED). Network errors and HTTP errors raise DeepSeekError.
    The API key is only sent in the Authorization header and never logged.
    """
    if not api_key:
        raise DeepSeekError("DEEPSEEK_API_KEY is not set.")
    url = (base_url or DEEPSEEK_BASE_URL).rstrip("/") + "/chat/completions"
    post = session.post if session is not None else requests.post
    payload = build_payload(text, model)
    result = Extraction(data={})

    for attempt in range(retries + 1):
        result.attempts = attempt + 1
        try:
            response = post(url, headers={"Authorization": "Bearer %s" % api_key},
                            json=payload, timeout=timeout)
        except requests.RequestException as exc:
            raise DeepSeekError("DeepSeek request failed: %s" % exc.__class__.__name__) from exc
        if response.status_code >= 400:
            raise DeepSeekError("DeepSeek HTTP %d: %s" % (response.status_code, response.text[:200].strip()))
        try:
            body = response.json()
            content = body["choices"][0]["message"]["content"]
        except (ValueError, KeyError, IndexError, TypeError):
            body, content = {}, None
        usage = body.get("usage") or {} if isinstance(body, dict) else {}
        result.prompt_tokens += int(usage.get("prompt_tokens") or 0)
        result.completion_tokens += int(usage.get("completion_tokens") or 0)

        data = parse_json_content(content)
        if data is not None:
            result.data = data
            return result
        if attempt < retries:
            sleep(backoff * (2 ** attempt))
    return result
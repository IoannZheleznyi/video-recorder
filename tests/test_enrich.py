"""enrich_one() with fake pages and a fake DeepSeek: every status path of the task, no network."""
import json

import requests

import enrich_companies as enrich
import impressum as imp
from impressum import CompanyStatus

HOME = '<html><body><a href="/produkte">Produkte</a><footer><a href="/impressum">Impressum</a></footer></body></html>'
IMPRESSUM = """<html><body><nav>Menü</nav><main><h1>Impressum</h1>
<p>Muster GmbH<br>Beispielstraße 12<br>10115 Berlin</p><p>Telefon: +49 30 1234567</p>
<p>E-Mail: info@muster.de</p><p>USt-IdNr.: DE123456789</p></main><footer>Datenschutz</footer></body></html>"""

GOOD = {"company_name": "Muster GmbH", "postal_address": {"street": "Beispielstraße", "house_no": "12",
        "postcode": "10115", "city": "Berlin", "country": "Deutschland"}, "email": "info@muster.de",
        "vat_number": "DE123456789", "phone": "+49 30 1234567", "handelsregister": None,
        "responsible_person": None}


class Pages:
    def __init__(self, pages):
        self.pages = pages
        self.requested = []

    def __call__(self, url):
        self.requested.append(url)
        page = self.pages[url]
        if isinstance(page, Exception):
            raise page
        return url, page.encode("utf-8")


class FakeLlm:
    def __init__(self, data=None, error=None):
        self.data, self.error, self.texts = data, error, []

    def __call__(self, text):
        self.texts.append(text)
        if self.error:
            raise self.error
        return imp.Extraction(data=self.data, prompt_tokens=300, completion_tokens=60, attempts=1)


def run(row, pages, llm=None, **kwargs):
    return enrich.enrich_one(row, Pages(pages), llm or FakeLlm(GOOD), delay=0, sleep=lambda s: None, **kwargs)


ROW = {"company_name": "Muster GmbH", "web": "www.muster.de"}
PAGES = {"https://www.muster.de": HOME, "https://www.muster.de/impressum": IMPRESSUM}


def test_empty_web_gives_no_website():
    llm = FakeLlm()
    outcome = run({"company_name": "X", "web": "  "}, {}, llm)
    assert outcome.status == CompanyStatus.NO_WEBSITE
    assert llm.texts == []


def test_invalid_web_gives_error():
    assert run({"company_name": "X", "web": "ftp://x.de"}, {}).status == CompanyStatus.ERROR


def test_home_page_without_impressum_link_gives_status_1_and_logs_the_home_url():
    outcome = run(ROW, {"https://www.muster.de": "<html><a href='/shop'>Shop</a></html>"})
    assert outcome.status == CompanyStatus.NO_IMPRESSUM_LINK_FOUND == 1
    assert "https://www.muster.de" in outcome.reason


def test_unreachable_home_page_gives_error():
    outcome = run(ROW, {"https://www.muster.de": requests.ConnectionError("down")})
    assert outcome.status == CompanyStatus.ERROR


def test_http_error_on_the_home_page_gives_error():
    response = requests.Response()
    response.status_code = 503
    outcome = run(ROW, {"https://www.muster.de": requests.HTTPError("503", response=response)})
    assert outcome.status == CompanyStatus.ERROR
    assert "503" in outcome.reason


def test_http_error_on_the_impressum_page_gives_error_but_keeps_the_url():
    pages = dict(PAGES, **{"https://www.muster.de/impressum": requests.Timeout("slow")})
    outcome = run(ROW, pages)
    assert outcome.status == CompanyStatus.ERROR
    assert outcome.fields["impressum_url"] == "https://www.muster.de/impressum"


def test_deepseek_api_error_gives_error():
    outcome = run(ROW, PAGES, FakeLlm(error=imp.DeepSeekError("DeepSeek HTTP 401: Authentication Fails")))
    assert outcome.status == CompanyStatus.ERROR
    assert "401" in outcome.reason


def test_complete_extraction_gives_ok_and_stores_all_fields():
    llm = FakeLlm(GOOD)
    outcome = run(ROW, PAGES, llm)
    assert outcome.status == CompanyStatus.OK == 0
    assert outcome.fields["impressum_url"] == "https://www.muster.de/impressum"
    assert outcome.fields["legal_name"] == "Muster GmbH"
    assert outcome.fields["postal_address"] == "Beispielstraße 12, 10115 Berlin, Deutschland"
    assert outcome.fields["vat_number"] == "DE123456789"
    assert outcome.fields["raw_json"] == GOOD
    assert (outcome.prompt_tokens, outcome.completion_tokens) == (300, 60)


def test_only_visible_text_is_sent_to_deepseek():
    llm = FakeLlm(GOOD)
    run(ROW, PAGES, llm)
    sent = llm.texts[0]
    assert "<" not in sent and "Menü" not in sent and "Datenschutz" not in sent
    assert "Muster GmbH" in sent and "+49 30 1234567" in sent


def test_empty_json_gives_parsing_failed():
    assert run(ROW, PAGES, FakeLlm({})).status == CompanyStatus.PARSING_FAILED == 2


def test_incomplete_address_gives_status_3():
    data = dict(GOOD, postal_address={"street": "Beispielstraße", "house_no": None, "postcode": "10115", "city": "Berlin"})
    assert run(ROW, PAGES, FakeLlm(data)).status == CompanyStatus.ADDRESS_INCOMPLETE == 3


def test_page_without_text_does_not_call_deepseek():
    pages = dict(PAGES, **{"https://www.muster.de/impressum": "<html><body><script>x()</script></body></html>"})
    llm = FakeLlm(GOOD)
    outcome = run(ROW, pages, llm)
    assert outcome.status == CompanyStatus.PARSING_FAILED
    assert llm.texts == []


def test_long_impressum_page_is_cut_and_the_counts_are_reported():
    noise = "".join("<p>Shop Kategorie Angebot Sale Neuheiten %d</p>" % i for i in range(600))
    big = "<html><body><main>%s<h1>Impressum</h1><p>Muster GmbH</p><p>Telefon: +49 30 1234567</p>%s</main></body></html>" % (noise, noise)
    llm = FakeLlm(GOOD)
    outcome = run(ROW, dict(PAGES, **{"https://www.muster.de/impressum": big}), llm)
    assert outcome.chars_before > 8000
    assert outcome.chars_after < outcome.chars_before / 4
    assert "sandwich" in outcome.reason and "tokens" in outcome.reason
    assert len(llm.texts[0]) == outcome.chars_after


def test_dry_run_does_not_call_deepseek_and_shows_the_text():
    llm = FakeLlm(GOOD)
    outcome = run(ROW, PAGES, llm, dry_run=True)
    assert outcome.status is None
    assert llm.texts == []
    assert "Muster GmbH" in outcome.reason


def test_query_selection():
    sql, params = enrich.build_query(None, None, None)
    assert "(status IS NULL OR status <> 0)" in sql and params == []
    sql, params = enrich.build_query("ACME GmbH", None, None)
    assert "company_name = %s" in sql and "status" not in sql and params == ["ACME GmbH"]
    sql, params = enrich.build_query(None, 0, 5)
    assert "status = %s" in sql and "LIMIT %s" in sql and params == [0, 5]
    sql, params = enrich.build_query(None, "pending", None)
    assert "status IS NULL" in sql and params == []
    assert sql.endswith("ORDER BY id")
    assert enrich.parse_status_option("pending") == "pending"
    assert enrich.parse_status_option("3") == 3
    assert enrich.parse_status_option(None) is None


def test_env_file_does_not_override_existing_variables(tmp_path, monkeypatch=None):
    import os
    path = tmp_path / ".env"
    path.write_text("# comment\nDEEPSEEK_TEST_A=from-file\nDEEPSEEK_TEST_B='quoted'\n", encoding="utf-8")
    os.environ["DEEPSEEK_TEST_A"] = "from-env"
    os.environ.pop("DEEPSEEK_TEST_B", None)
    enrich.load_env_file(str(path))
    assert os.environ["DEEPSEEK_TEST_A"] == "from-env"
    assert os.environ["DEEPSEEK_TEST_B"] == "quoted"
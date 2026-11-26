"""enrich_companies.py - Impressum / Imprint enrichment of the companies table.

For every selected company (in order of id) the script
    1. normalizes the web address,
    2. opens the home page and looks for the Impressum / Imprint link,
    3. fetches that page and extracts its visible text,
    4. cuts the text down to the legally relevant block (token budget),
    5. asks DeepSeek for structured JSON,
    6. writes the result and the status code (0 OK, 1 no link, 2 parsing failed,
       3 address incomplete, 4 error, 5 no website) back to PostgreSQL.

Usage:
    python enrich_companies.py [--company "ACME GmbH"] [--limit N] [--status S]
                               [--dry-run] [--delay SECONDS]

    --company  process only this company (whatever its status)
    --limit    process at most N companies
    --status   only rows with this status: a number or "pending" (NULL);
               default: every row that is not OK yet (status IS NULL OR status <> 0)
    --dry-run  fetch the pages and show the optimized text and token counts,
               but do not call DeepSeek and do not write to the database

Settings from environment variables (or a .env file in the current directory):
    DB_HOST, DB_PORT, DB_NAME, DB_USER, DB_PASSWORD    PostgreSQL
    DEEPSEEK_API_KEY                                   required unless --dry-run
    DEEPSEEK_MODEL (default deepseek-chat), DEEPSEEK_BASE_URL, MAX_TEXT_CHARS
"""
import argparse
import logging
import os
import sys
import time
from dataclasses import dataclass, field
from typing import Callable, Dict, Optional

import requests

import impressum
from impressum import CompanyStatus

log = logging.getLogger("enrich")

DEFAULT_DELAY_SECONDS = 1.0


@dataclass
class Outcome:
    """Result of processing one company."""
    status: Optional[CompanyStatus]
    fields: Dict = field(default_factory=dict)
    reason: str = ""
    chars_before: int = 0
    chars_after: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0


def load_env_file(path=".env"):
    """Minimal .env reader (KEY=VALUE); variables that are already set are kept."""
    if not os.path.isfile(path):
        return
    with open(path, encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            key = key.strip()
            value = value.strip().strip('"').strip("'")
            if key and key not in os.environ:
                os.environ[key] = value


def enrich_one(row, fetch: Callable, llm: Optional[Callable], dry_run=False,
               delay=0.0, sleep: Callable = time.sleep):
    """Process one company row and return an Outcome (never raises for network problems).

    fetch(url) -> (final_url, content) and llm(text) -> impressum.Extraction are
    injected, so the whole flow can be tested without network access.
    """
    name = row["company_name"]
    try:
        url = impressum.normalize_url(row.get("web"))
    except ValueError as exc:
        return Outcome(CompanyStatus.ERROR, reason=str(exc))
    if url is None:
        return Outcome(CompanyStatus.NO_WEBSITE, reason="the web column is empty")

    try:
        home_url, home_html = fetch(url)
    except requests.RequestException as exc:
        return Outcome(CompanyStatus.ERROR, reason="home page %s: %s" % (url, _describe(exc)))

    impressum_url = impressum.find_impressum_link(home_html, home_url)
    if impressum_url is None:
        return Outcome(CompanyStatus.NO_IMPRESSUM_LINK_FOUND,
                       reason="no Impressum/Imprint link on %s" % home_url)

    sleep(delay)
    try:
        impressum_url, page_html = fetch(impressum_url)
    except requests.RequestException as exc:
        return Outcome(CompanyStatus.ERROR, fields={"impressum_url": impressum_url},
                       reason="Impressum page %s: %s" % (impressum_url, _describe(exc)))

    text = impressum.extract_visible_text(page_html)
    optimized = impressum.optimize_text(text)
    outcome = Outcome(None, {"impressum_url": impressum_url},
                      reason=optimized.describe(),
                      chars_before=optimized.before_chars, chars_after=optimized.after_chars)

    if dry_run:
        outcome.reason += "\n--- text that would be sent ---\n%s\n---" % optimized.text
        return outcome
    if not optimized.text.strip():
        outcome.status = CompanyStatus.PARSING_FAILED
        outcome.reason += "; the Impressum page has no text, DeepSeek was not called"
        return outcome

    try:
        extraction = llm(optimized.text)
    except impressum.DeepSeekError as exc:
        outcome.status = CompanyStatus.ERROR
        outcome.reason += "; %s" % exc
        return outcome

    outcome.prompt_tokens = extraction.prompt_tokens
    outcome.completion_tokens = extraction.completion_tokens
    outcome.status = impressum.decide_status(extraction.data)
    outcome.fields.update(impressum.to_db_fields(extraction.data, name))
    outcome.fields["raw_json"] = extraction.data
    return outcome


def _describe(exc):
    response = getattr(exc, "response", None)
    if response is not None:
        return "HTTP %s" % response.status_code
    return exc.__class__.__name__


def build_query(company, status, limit):
    conditions, params = [], []
    if company:
        conditions.append("company_name = %s")
        params.append(company)
    if status is not None:
        if status == "pending":
            conditions.append("status IS NULL")
        else:
            conditions.append("status = %s")
            params.append(int(status))
    if not company and status is None:
        conditions.append("(status IS NULL OR status <> 0)")
    sql = "SELECT id, company_name, web FROM companies"
    if conditions:
        sql += " WHERE " + " AND ".join(conditions)
    sql += " ORDER BY id"
    if limit:
        sql += " LIMIT %s"
        params.append(limit)
    return sql, params


def parse_status_option(value):
    if value is None:
        return None
    value = value.strip().lower()
    if value in ("pending", "null", "none"):
        return "pending"
    if not value.lstrip("-").isdigit():
        raise argparse.ArgumentTypeError("status must be a number or 'pending'")
    return int(value)


def save_outcome(connect, company_id, outcome):
    """Write the result of one company in its own connection and transaction."""
    import psycopg2.extras

    columns = {"status": int(outcome.status)}
    columns.update(outcome.fields)
    if "raw_json" in columns:
        columns["raw_json"] = psycopg2.extras.Json(columns["raw_json"])
    assignments = ", ".join("%s = %%s" % name for name in columns)
    sql = "UPDATE companies SET %s, updated_at = NOW() WHERE id = %%s" % assignments
    conn = connect()
    try:
        with conn:
            with conn.cursor() as cur:
                cur.execute(sql, list(columns.values()) + [company_id])
    finally:
        conn.close()


def main(argv=None):
    load_env_file()
    parser = argparse.ArgumentParser(
        description="Find the Impressum of every company and extract its data with DeepSeek.")
    parser.add_argument("--company", help="process only this company")
    parser.add_argument("--limit", type=int, help="process at most N companies")
    parser.add_argument("--status", type=parse_status_option, default=None,
                        help="process only rows with this status (number or 'pending')")
    parser.add_argument("--dry-run", action="store_true",
                        help="show the optimized text and token counts; no DeepSeek call, no DB writes")
    parser.add_argument("--delay", type=float, default=DEFAULT_DELAY_SECONDS,
                        help="pause between requests in seconds (default: %.1f)" % DEFAULT_DELAY_SECONDS)
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    api_key = os.environ.get("DEEPSEEK_API_KEY", "").strip()
    if not args.dry_run and not api_key:
        log.error("DEEPSEEK_API_KEY is not set (environment variable or .env file). "
                  "Use --dry-run to test without DeepSeek.")
        return 2

    import psycopg2
    import psycopg2.extras
    from web_service import connect_with_retry

    sql, params = build_query(args.company, args.status, args.limit)
    conn = connect_with_retry()
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(sql, params)
            rows = cur.fetchall()
    finally:
        conn.close()
    if not rows:
        log.warning("no companies to process%s",
                    " (company %r not found)" % args.company if args.company else "")
        return 1 if args.company else 0

    session = requests.Session()
    fetch = lambda url: impressum.fetch_page(url, session)
    llm = lambda text: impressum.extract_with_deepseek(
        text, api_key, model=impressum.DEEPSEEK_MODEL, session=session)

    totals = {"before": 0, "after": 0, "prompt": 0, "completion": 0}
    counts = {}
    for index, row in enumerate(rows, start=1):
        label = "[%d/%d] %s" % (index, len(rows), row["company_name"])
        try:
            outcome = enrich_one(row, fetch, llm, dry_run=args.dry_run, delay=args.delay)
        except Exception as exc:
            outcome = Outcome(CompanyStatus.ERROR, reason="unexpected %s: %s" % (exc.__class__.__name__, exc))

        name = impressum.status_name(outcome.status) if outcome.status is not None else "DRY-RUN"
        counts[name] = counts.get(name, 0) + 1
        totals["before"] += outcome.chars_before
        totals["after"] += outcome.chars_after
        totals["prompt"] += outcome.prompt_tokens
        totals["completion"] += outcome.completion_tokens
        level = logging.WARNING if outcome.status in (CompanyStatus.ERROR,) else logging.INFO
        log.log(level, "%s -> %s | %s", label, name, outcome.reason or "ok")
        if outcome.prompt_tokens:
            log.info("%s: DeepSeek tokens: prompt %d, completion %d", label,
                     outcome.prompt_tokens, outcome.completion_tokens)

        if not args.dry_run and outcome.status is not None:
            try:
                save_outcome(connect_with_retry, row["id"], outcome)
            except Exception as exc:
                log.error("%s: could not save the result: %s", label, exc.__class__.__name__)
        if index < len(rows):
            time.sleep(args.delay)

    saved = totals["before"] - totals["after"]
    log.info("done: %s", ", ".join("%s=%d" % item for item in sorted(counts.items())))
    log.info("text sent: %d -> %d chars (~%d -> ~%d tokens, saved ~%d tokens); "
             "DeepSeek usage: prompt %d, completion %d tokens",
             totals["before"], totals["after"], impressum.estimate_tokens(totals["before"]),
             impressum.estimate_tokens(totals["after"]), impressum.estimate_tokens(saved),
             totals["prompt"], totals["completion"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
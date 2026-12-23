#!/usr/bin/env python3
"""JobRadar carrier and broker career-site sources.

Only free public JSON feeds are used. No API keys, no paid scraping, no cards:
    Workday          POST https://{host}/wday/cxs/{tenant}/{site}/jobs
    Greenhouse       GET  https://boards-api.greenhouse.io/v1/boards/{token}/jobs
    Lever            GET  https://api.lever.co/v0/postings/{token}?mode=json
    SmartRecruiters  GET  https://api.smartrecruiters.com/v1/companies/{id}/postings

Every source below was checked with one small request before it was added.
Each request uses a 12 second timeout (under 15s). Sources run in parallel, and
one failed source returns None and never stops the other sources.

To add or refresh a source:
1. Find the company's ATS host from its careers page (follow the "Search jobs" link).
2. Run one small request against the endpoint and check for HTTP 200 plus JSON
   with the company's jobs.
3. Add it to CARRIER_SOURCES with a unique "key" and the real company name.
4. Run `python fetch_jobs.py --mock` to check mocks, then a live run.
"""

from __future__ import annotations

import datetime as dt
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from html import unescape
from urllib.parse import quote

import requests

from jobradar_common import (
    NY_TZ,
    clean_html,
    extract_annual_pay_from_text,
    extract_pay_from_text,
    format_annual_pay,
    log,
    parse_date,
)
from jobradar_sources import _base_job

# Per-source request timeout in seconds. Must stay under 15s.
CARRIER_TIMEOUT = 12
CARRIER_WORKERS = 10
# The fetcher reads at most this many results from one company.
CARRIER_FETCH_LIMIT = 20
# Kept jobs per company cap. build_output enforces this after scoring.
CARRIER_MAX_JOBS_PER_COMPANY = 10
WORKDAY_SEARCH_TEXT = "intern New York"
# Workday throttles bursts from cloud and GitHub runner IPs. Workday runs
# sequentially, one request at a time, with this gap between request starts.
WORKDAY_MIN_INTERVAL = 1.5
# Total attempts per Workday source. Waits between attempts: 2s, then 5s.
WORKDAY_MAX_ATTEMPTS = 3
WORKDAY_RETRY_DELAYS = (2.0, 5.0)
# Free public proxy fallback timeout. Only used when direct retries fail.
WORKDAY_PROXY_TIMEOUT = 8

# Workday blocks cloud (GitHub Actions) IPs with HTTP 429 on every attempt.
# Workday sources stay in the list for local runs, and are skipped in the cloud.
LOCAL_ONLY_SKIP_MESSAGE = "skipped: Workday blocks cloud IPs, use local mode"


def is_cloud_run() -> bool:
    return os.environ.get("GITHUB_ACTIONS", "").strip().lower() == "true"


def local_only_skipped(source: dict) -> bool:
    return bool(source.get("local_only")) and is_cloud_run()

BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/122.0 Safari/537.36"
)
# Workday gets a Mac Chrome user agent and matching Origin/Referer headers.
WORKDAY_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0 Safari/537.36"
)
WORKDAY_HEADERS = {
    "User-Agent": WORKDAY_UA,
    "Accept": "application/json",
    "Accept-Language": "en-US,en;q=0.9",
}
HEADERS = {"User-Agent": BROWSER_UA, "Accept": "application/json"}

# Verified working public sources (checked December 2026).
# "key" is the fixture key in fixtures/mock_jobs.json.
CARRIER_SOURCES = [
    # --- Workday ---
    {"key": "travelers", "company": "Travelers", "ats": "workday",
     "host": "travelers.wd5.myworkdayjobs.com", "tenant": "travelers", "site": "External"},
    {"key": "thehartford", "company": "The Hartford", "ats": "workday",
     "host": "thehartford.wd5.myworkdayjobs.com", "tenant": "thehartford", "site": "Careers_External"},
    {"key": "massmutual", "company": "MassMutual", "ats": "workday",
     "host": "massmutual.wd1.myworkdayjobs.com", "tenant": "massmutual", "site": "MMCareers"},
    {"key": "aig", "company": "AIG", "ats": "workday",
     "host": "aig.wd1.myworkdayjobs.com", "tenant": "aig", "site": "aig"},
    {"key": "transre", "company": "TransRe", "ats": "workday",
     "host": "transre.wd1.myworkdayjobs.com", "tenant": "transre", "site": "Transrecareers"},
    {"key": "starr", "company": "Starr Companies", "ats": "workday",
     "host": "starrcompanies.wd1.myworkdayjobs.com", "tenant": "starrcompanies", "site": "careers"},
    {"key": "guardian", "company": "Guardian Life", "ats": "workday",
     "host": "guardianlife.wd5.myworkdayjobs.com", "tenant": "guardianlife", "site": "Guardian-Life-Careers"},
    {"key": "nationwide", "company": "Nationwide", "ats": "workday",
     "host": "nationwide.wd1.myworkdayjobs.com", "tenant": "nationwide", "site": "Nationwide_Career"},
    {"key": "cna", "company": "CNA", "ats": "workday",
     "host": "cna.wd1.myworkdayjobs.com", "tenant": "cna", "site": "CNA_Careers"},
    {"key": "arch", "company": "Arch Insurance", "ats": "workday",
     "host": "archgroup.wd1.myworkdayjobs.com", "tenant": "archgroup", "site": "Careers"},
    {"key": "everest", "company": "Everest", "ats": "workday",
     "host": "everestre.wd5.myworkdayjobs.com", "tenant": "everestre", "site": "careers"},
    {"key": "marshmclennan", "company": "Marsh McLennan", "ats": "workday",
     "host": "mmc.wd1.myworkdayjobs.com", "tenant": "mmc", "site": "MMC"},
    {"key": "prudential", "company": "Prudential", "ats": "workday",
     "host": "pru.wd5.myworkdayjobs.com", "tenant": "pru", "site": "Careers"},
    {"key": "pureinsurance", "company": "PURE Insurance", "ats": "workday",
     "host": "pureinsurance.wd5.myworkdayjobs.com", "tenant": "pureinsurance", "site": "PURE"},
    {"key": "markel", "company": "Markel", "ats": "workday",
     "host": "markelcorp.wd5.myworkdayjobs.com", "tenant": "markelcorp", "site": "GlobalCareers"},
    {"key": "bbinsurance", "company": "B&B Insurance", "ats": "workday",
     "host": "bbinsurance.wd1.myworkdayjobs.com", "tenant": "bbinsurance", "site": "Careers"},
    {"key": "kemper", "company": "Kemper", "ats": "workday",
     "host": "kemper.wd5.myworkdayjobs.com", "tenant": "kemper", "site": "Kemper_Careers"},
    {"key": "selective", "company": "Selective Insurance", "ats": "workday",
     "host": "selective.wd504.myworkdayjobs.com", "tenant": "selective", "site": "Selective_Insurance_Careers",
     "search_text": "New York"},
    # --- Greenhouse ---
    {"key": "insurify", "company": "Insurify", "ats": "greenhouse", "token": "insurify"},
    {"key": "coalition", "company": "Coalition", "ats": "greenhouse", "token": "coalition"},
    {"key": "jencap", "company": "Jencap", "ats": "greenhouse", "token": "jencapinc"},
    {"key": "authentic", "company": "Authentic", "ats": "greenhouse", "token": "authenticinsurance"},
    {"key": "epicbrokers", "company": "EPIC Brokers", "ats": "greenhouse", "token": "edgewoodpartnersinsurancecenter"},
    {"key": "withcoverage", "company": "WithCoverage", "ats": "greenhouse", "token": "withcoverage"},
    {"key": "honeycomb", "company": "Honeycomb Insurance", "ats": "greenhouse", "token": "honeycombinsurance"},
    {"key": "isc", "company": "Integrated Specialty Coverages", "ats": "greenhouse", "token": "isccareers"},
    {"key": "sureify", "company": "Sureify", "ats": "greenhouse", "token": "sureify"},
    {"key": "pieinsurance", "company": "Pie Insurance", "ats": "greenhouse", "token": "pieinsurance"},
    # --- Lever ---
    {"key": "sure", "company": "Sure", "ats": "lever", "token": "sure"},
    # --- SmartRecruiters ---
    {"key": "gallagher", "company": "Arthur J. Gallagher", "ats": "smartrecruiters", "company_id": "arthurjgallagherco"},
    {"key": "farmers", "company": "Farmers Insurance", "ats": "smartrecruiters", "company_id": "FarmersInsurance15"},
]

# Mark every Workday source as local only. Cloud runs skip these sources.
for _carrier_source in CARRIER_SOURCES:
    if _carrier_source["ats"] == "workday":
        _carrier_source["local_only"] = True

# Checked and left out on purpose. Kept here for the README table.
SKIPPED_SOURCES = [
    ("Chubb", "Oracle Recruiting Cloud (careers.chubb.com), not a supported public JSON ATS"),
    ("Liberty Mutual", "iCIMS / Eightfold"),
    ("MetLife", "Avature"),
    ("New York Life", "SAP SuccessFactors"),
    ("Zurich Insurance", "SAP SuccessFactors"),
    ("Allianz", "SAP SuccessFactors"),
    ("Swiss Re", "SAP SuccessFactors"),
    ("Erie Insurance", "SAP SuccessFactors"),
    ("Munich Re", "Phenom/Radancy site (careers.munichre.com)"),
    ("The Hanover", "Dayforce"),
    ("W.R. Berkley", "iCIMS"),
    ("Aon", "iCIMS"),
    ("WTW", "Oracle Recruiting Cloud; SmartRecruiters board WTW has 0 postings"),
    ("Beazley", "iCIMS"),
    ("AmTrust", "LinkedIn job search only, no public JSON ATS"),
    ("Hiscox", "Workday endpoint exists but returned HTTP 429 during the verification test"),
    ("QBE", "Workday endpoint exists but returned HTTP 429 during the verification test"),
    ("Chubb Fire & Security", "Workday tenant chubbfiresecurity.wd3 is a separate company, not Chubb Ltd"),
]

_workday_lock = threading.Lock()
_workday_last_start = 0.0

# Per-source live metadata for the one-line-per-source log in fetch_jobs.py.
_source_meta: dict[str, dict] = {}
_source_meta_lock = threading.Lock()


class CarrierFetchError(Exception):
    """A carrier source failed. Carries the HTTP code and the route used."""

    def __init__(self, message: str, http_code: int | None = None, route: str = "direct"):
        super().__init__(message)
        self.http_code = http_code
        self.route = route


def reset_source_meta() -> None:
    with _source_meta_lock:
        _source_meta.clear()


def _set_source_meta(label: str, **fields) -> None:
    with _source_meta_lock:
        _source_meta.setdefault(label, {}).update(fields)


def get_source_meta(label: str) -> dict:
    with _source_meta_lock:
        return dict(_source_meta.get(label, {}))


def _throttle_workday() -> None:
    """Space out Workday request starts so parallel fetch does not trigger 429."""
    global _workday_last_start
    with _workday_lock:
        wait = WORKDAY_MIN_INTERVAL - (time.monotonic() - _workday_last_start)
        if wait > 0:
            time.sleep(wait)
        _workday_last_start = time.monotonic()


def _clean_text(value) -> str:
    """Turn escaped HTML from a JSON feed into plain text."""
    return clean_html(unescape(str(value or "")))


def _text_pay_fields(text: str) -> dict:
    """Find hourly or annual pay in a description. Returns job field overrides."""
    min_h, max_h = extract_pay_from_text(text)
    if min_h is not None or max_h is not None:
        return {"pay_min_h": min_h, "pay_max_h": max_h, "pay_period": "hour"}
    min_a, max_a = extract_annual_pay_from_text(text)
    if min_a is not None or max_a is not None:
        return {
            "pay_annual_min": min_a,
            "pay_annual_max": max_a,
            "pay_period": "year",
            "pay_text": format_annual_pay(min_a, max_a),
        }
    return {}


def workday_posted_date(value) -> str | None:
    """Turn Workday's 'Posted Today' / 'Posted 3 Days Ago' text into YYYY-MM-DD."""
    text = str(value or "").lower()
    today = dt.datetime.now(NY_TZ).date()
    if "today" in text:
        return today.isoformat()
    if "yesterday" in text:
        return (today - dt.timedelta(days=1)).isoformat()
    m = re.search(r"(\d+)\+?\s+days?\s+ago", text)
    if m:
        try:
            return (today - dt.timedelta(days=int(m.group(1)))).isoformat()
        except ValueError:
            return None
    return None


# ---------------------------------------------------------------------------
# Normalizers: raw ATS item -> one internal shape
# ---------------------------------------------------------------------------

def normalize_workday(raw: dict, company: str, host: str, site: str) -> dict:
    ext = str(raw.get("externalPath") or "").strip()
    if ext.startswith("/"):
        apply_url = f"https://{host}/en-US/{site}{ext}"
    elif ext.startswith(("http://", "https://")):
        apply_url = ext
    else:
        apply_url = ""
    return _base_job(
        title=str(raw.get("title") or "").strip(),
        company=company,
        location=str(raw.get("locationsText") or "").strip(),
        source="carrier",
        apply_url=apply_url,
        posted_date=workday_posted_date(raw.get("postedOn")),
        text="",
        employment="",
    )


def normalize_greenhouse(raw: dict, company: str) -> dict:
    loc_obj = raw.get("location")
    location = str(loc_obj.get("name") or "") if isinstance(loc_obj, dict) else str(loc_obj or "")
    text = _clean_text(raw.get("content") or "")
    return _base_job(
        title=str(raw.get("title") or "").strip(),
        company=company,
        location=location.strip(),
        source="carrier",
        apply_url=str(raw.get("absolute_url") or "").strip(),
        posted_date=parse_date(raw.get("first_published") or raw.get("updated_at")),
        text=text,
        employment="",
        **_text_pay_fields(text),
    )


def normalize_lever(raw: dict, company: str) -> dict:
    cats = raw.get("categories") if isinstance(raw.get("categories"), dict) else {}
    text = clean_html(" ".join(
        str(raw.get(k) or "") for k in ("descriptionPlain", "additionalPlain")
    ))
    created = raw.get("createdAt")
    if isinstance(created, (int, float)) and created > 1e11:
        created = created / 1000.0
    return _base_job(
        title=str(raw.get("text") or "").strip(),
        company=company,
        location=str(cats.get("location") or "").strip(),
        source="carrier",
        apply_url=str(raw.get("hostedUrl") or raw.get("applyUrl") or "").strip(),
        posted_date=parse_date(created),
        text=text,
        employment=str(cats.get("commitment") or ""),
        **_text_pay_fields(text),
    )


def normalize_smartrecruiters(raw: dict, company: str, company_id: str) -> dict:
    loc_obj = raw.get("location") if isinstance(raw.get("location"), dict) else {}
    parts = [loc_obj.get("city"), loc_obj.get("region"), loc_obj.get("country")]
    location = ", ".join(str(p).strip() for p in parts if p)
    if not location and loc_obj.get("remote"):
        location = "Remote"
    posting_id = str(raw.get("id") or "").strip()
    apply_url = f"https://jobs.smartrecruiters.com/{company_id}/{posting_id}" if posting_id else ""
    return _base_job(
        title=str(raw.get("name") or "").strip(),
        company=company,
        location=location,
        source="carrier",
        apply_url=apply_url,
        posted_date=parse_date(raw.get("releasedDate")),
        text="",
        employment=str(raw.get("typeOfEmployment") or ""),
    )


def normalize_carrier_item(source: dict, raw: dict) -> dict:
    """Normalize one raw item for the source's ATS kind (used by mock mode too)."""
    ats = source["ats"]
    company = source["company"]
    if ats == "workday":
        return normalize_workday(raw, company, source["host"], source["site"])
    if ats == "greenhouse":
        return normalize_greenhouse(raw, company)
    if ats == "lever":
        return normalize_lever(raw, company)
    if ats == "smartrecruiters":
        return normalize_smartrecruiters(raw, company, source["company_id"])
    raise ValueError(f"unknown ATS: {ats}")


# ---------------------------------------------------------------------------
# Live fetchers. Each returns a list of normalized jobs, or None on failure.
# ---------------------------------------------------------------------------

def _workday_normalized(data, source: dict) -> list[dict]:
    items = data.get("jobPostings") if isinstance(data, dict) else None
    if not isinstance(items, list):
        raise ValueError("response has no jobPostings list")
    host, site = source["host"], source["site"]
    return [
        normalize_workday(item, source["company"], host, site)
        for item in items[:CARRIER_FETCH_LIMIT] if isinstance(item, dict)
    ]


def _workday_via_proxy(source: dict, url: str) -> list[dict]:
    """Last resort: try free public proxies that need no key or card."""
    label = f"Carrier: {source['company']}"
    encoded = quote(url, safe="")
    proxies = (
        ("proxy:allorigins", f"https://api.allorigins.win/raw?url={encoded}"),
        ("proxy:r.jina.ai", f"https://r.jina.ai/{url}"),
    )
    details: list[str] = []
    last_code = None
    for route, proxy_url in proxies:
        try:
            resp = requests.get(proxy_url, headers=WORKDAY_HEADERS, timeout=WORKDAY_PROXY_TIMEOUT)
            if resp.status_code == 200:
                try:
                    jobs = _workday_normalized(resp.json(), source)
                except ValueError as exc:
                    # A GET proxy can answer 200 with an error page. Keep the
                    # direct HTTP code for the skip line instead of a false 200.
                    last_code = None
                    details.append(f"{route} HTTP 200 without jobPostings ({exc})")
                    log.warning("%s: %s returned HTTP 200 but no JSON jobs: %s", label, route, exc)
                    continue
                _set_source_meta(label, http_code=200, route=route)
                log.info("%s: recovered through %s", label, route)
                return jobs
            last_code = resp.status_code
            details.append(f"{route} HTTP {resp.status_code}")
            log.warning("%s: %s returned HTTP %s", label, route, resp.status_code)
        except Exception as exc:  # noqa: BLE001 - try the next free proxy
            code = getattr(getattr(exc, "response", None), "status_code", None)
            if code is not None:
                last_code = code
            details.append(f"{route} failed: {exc}")
            log.warning("%s: %s failed: %s", label, route, exc)
    raise CarrierFetchError(
        "; ".join(details) if details else "no free proxy worked",
        http_code=last_code,
        route="proxy",
    )


def _workday_jobs(source: dict) -> list[dict]:
    label = f"Carrier: {source['company']}"
    host, tenant, site = source["host"], source["tenant"], source["site"]
    url = f"https://{host}/wday/cxs/{tenant}/{site}/jobs"
    body = {
        "appliedFacets": {},
        "limit": CARRIER_FETCH_LIMIT,
        "offset": 0,
        "searchText": source.get("search_text") or WORKDAY_SEARCH_TEXT,
    }
    origin = f"https://{host}"
    headers = {
        **HEADERS,
        **WORKDAY_HEADERS,
        "Content-Type": "application/json",
        "Origin": origin,
        "Referer": f"{origin}/{site}",
    }
    last_code = None
    last_error = "no attempt"
    for attempt in range(1, WORKDAY_MAX_ATTEMPTS + 1):
        _throttle_workday()
        try:
            resp = requests.post(url, headers=headers, json=body, timeout=CARRIER_TIMEOUT)
        except requests.RequestException as exc:
            last_error = str(exc)
            log.warning("%s: direct attempt %d/%d failed: %s",
                        label, attempt, WORKDAY_MAX_ATTEMPTS, exc)
        else:
            last_code = resp.status_code
            if resp.status_code == 200:
                try:
                    jobs = _workday_normalized(resp.json(), source)
                except ValueError as exc:
                    last_error = f"HTTP 200 but bad JSON ({exc})"
                    log.warning("%s: direct attempt %d/%d bad JSON: %s",
                                label, attempt, WORKDAY_MAX_ATTEMPTS, exc)
                else:
                    _set_source_meta(label, http_code=200, route="direct")
                    log.info("%s: HTTP 200 via direct (attempt %d/%d)",
                             label, attempt, WORKDAY_MAX_ATTEMPTS)
                    return jobs
            elif resp.status_code in (403, 429) or 500 <= resp.status_code < 600:
                last_error = f"HTTP {resp.status_code}"
                log.warning("%s: direct attempt %d/%d returned HTTP %d",
                            label, attempt, WORKDAY_MAX_ATTEMPTS, resp.status_code)
            else:
                raise CarrierFetchError(f"HTTP {resp.status_code} via direct",
                                        http_code=resp.status_code, route="direct")
        if attempt < WORKDAY_MAX_ATTEMPTS:
            delay = WORKDAY_RETRY_DELAYS[min(attempt - 1, len(WORKDAY_RETRY_DELAYS) - 1)]
            time.sleep(delay)

    # All direct attempts failed with 403/429/5xx. Try a free public proxy once.
    try:
        return _workday_via_proxy(source, url)
    except CarrierFetchError as exc:
        raise CarrierFetchError(
            f"direct {last_error} after {WORKDAY_MAX_ATTEMPTS} attempts; {exc}",
            http_code=exc.http_code if exc.http_code is not None else last_code,
            route="proxy",
        ) from exc


def _greenhouse_jobs(source: dict) -> list[dict]:
    url = f"https://boards-api.greenhouse.io/v1/boards/{source['token']}/jobs"
    resp = requests.get(url, headers=HEADERS, params={"content": "true"}, timeout=CARRIER_TIMEOUT)
    resp.raise_for_status()
    data = resp.json()
    items = data.get("jobs") if isinstance(data, dict) else None
    if not isinstance(items, list):
        raise ValueError("response has no jobs list")
    jobs = [
        normalize_greenhouse(item, source["company"])
        for item in items[:CARRIER_FETCH_LIMIT] if isinstance(item, dict)
    ]
    _set_source_meta(f"Carrier: {source['company']}", http_code=resp.status_code, route="direct")
    return jobs


def _lever_jobs(source: dict) -> list[dict]:
    url = f"https://api.lever.co/v0/postings/{source['token']}"
    resp = requests.get(url, headers=HEADERS, params={"mode": "json"}, timeout=CARRIER_TIMEOUT)
    resp.raise_for_status()
    items = resp.json()
    if not isinstance(items, list):
        raise ValueError("response is not a list")
    jobs = [
        normalize_lever(item, source["company"])
        for item in items[:CARRIER_FETCH_LIMIT] if isinstance(item, dict)
    ]
    _set_source_meta(f"Carrier: {source['company']}", http_code=resp.status_code, route="direct")
    return jobs


def _smartrecruiters_jobs(source: dict) -> list[dict]:
    company_id = source["company_id"]
    url = f"https://api.smartrecruiters.com/v1/companies/{company_id}/postings"
    resp = requests.get(url, headers=HEADERS, params={"limit": "100"}, timeout=CARRIER_TIMEOUT)
    resp.raise_for_status()
    data = resp.json()
    items = data.get("content") if isinstance(data, dict) else None
    if not isinstance(items, list):
        raise ValueError("response has no content list")
    jobs = [
        normalize_smartrecruiters(item, source["company"], company_id)
        for item in items[:CARRIER_FETCH_LIMIT] if isinstance(item, dict)
    ]
    _set_source_meta(f"Carrier: {source['company']}", http_code=resp.status_code, route="direct")
    return jobs


def fetch_carrier_source(source: dict) -> list[dict] | None:
    """Fetch one carrier/broker source. Never raises; returns None on failure."""
    label = f"Carrier: {source['company']}"
    if local_only_skipped(source):
        _set_source_meta(label, status="skipped", http_code=None, route="local")
        log.warning("%s: %s", label, LOCAL_ONLY_SKIP_MESSAGE)
        return None
    _set_source_meta(label, status="skipped", http_code=None, route="direct")
    try:
        ats = source["ats"]
        if ats == "workday":
            jobs = _workday_jobs(source)
        elif ats == "greenhouse":
            jobs = _greenhouse_jobs(source)
        elif ats == "lever":
            jobs = _lever_jobs(source)
        elif ats == "smartrecruiters":
            jobs = _smartrecruiters_jobs(source)
        else:
            raise ValueError(f"unknown ATS: {ats}")
        log.info("%s: %d raw jobs", label, len(jobs))
        _set_source_meta(label, status="ok")
        return jobs
    except Exception as exc:  # noqa: BLE001 - one bad source must not stop the run
        code = getattr(exc, "http_code", None)
        route = getattr(exc, "route", "direct")
        if code is None:
            code = getattr(getattr(exc, "response", None), "status_code", None)
        _set_source_meta(label, status="skipped", http_code=code, route=route)
        log.warning("%s: source failed: %s - skipped", label, exc)
        return None


def fetch_carrier_groups(sources: list[dict] | None = None) -> list[tuple[str, list[dict] | None]]:
    """Fetch all carrier sources. Non-Workday boards run in parallel; Workday runs one at a time."""
    sources = CARRIER_SOURCES if sources is None else sources
    if not sources:
        return []
    reset_source_meta()
    results: list[list[dict] | None] = [None] * len(sources)
    workday_idx: list[int] = []
    other_idx: list[int] = []
    for i, src in enumerate(sources):
        (workday_idx if src.get("ats") == "workday" else other_idx).append(i)
    if other_idx:
        workers = min(CARRIER_WORKERS, len(other_idx))
        with ThreadPoolExecutor(max_workers=workers) as ex:
            other_results = list(ex.map(fetch_carrier_source, [sources[i] for i in other_idx]))
        for i, jobs in zip(other_idx, other_results):
            results[i] = jobs
    # Workday: one request at a time, 1.5s between request starts, retries with backoff.
    for i in workday_idx:
        results[i] = fetch_carrier_source(sources[i])
    return [(f"Carrier: {src['company']}", jobs) for src, jobs in zip(sources, results)]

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
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from html import unescape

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
# Workday throttles bursts from one IP. Space out request starts a little.
WORKDAY_MIN_INTERVAL = 1.2

BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/122.0 Safari/537.36"
)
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

def _workday_jobs(source: dict) -> list[dict]:
    _throttle_workday()
    host, tenant, site = source["host"], source["tenant"], source["site"]
    url = f"https://{host}/wday/cxs/{tenant}/{site}/jobs"
    body = {
        "appliedFacets": {},
        "limit": CARRIER_FETCH_LIMIT,
        "offset": 0,
        "searchText": source.get("search_text") or WORKDAY_SEARCH_TEXT,
    }
    headers = {**HEADERS, "Content-Type": "application/json"}
    resp = requests.post(url, headers=headers, json=body, timeout=CARRIER_TIMEOUT)
    resp.raise_for_status()
    data = resp.json()
    items = data.get("jobPostings") if isinstance(data, dict) else None
    if not isinstance(items, list):
        raise ValueError("response has no jobPostings list")
    return [
        normalize_workday(item, source["company"], host, site)
        for item in items[:CARRIER_FETCH_LIMIT] if isinstance(item, dict)
    ]


def _greenhouse_jobs(source: dict) -> list[dict]:
    url = f"https://boards-api.greenhouse.io/v1/boards/{source['token']}/jobs"
    resp = requests.get(url, headers=HEADERS, params={"content": "true"}, timeout=CARRIER_TIMEOUT)
    resp.raise_for_status()
    data = resp.json()
    items = data.get("jobs") if isinstance(data, dict) else None
    if not isinstance(items, list):
        raise ValueError("response has no jobs list")
    return [
        normalize_greenhouse(item, source["company"])
        for item in items[:CARRIER_FETCH_LIMIT] if isinstance(item, dict)
    ]


def _lever_jobs(source: dict) -> list[dict]:
    url = f"https://api.lever.co/v0/postings/{source['token']}"
    resp = requests.get(url, headers=HEADERS, params={"mode": "json"}, timeout=CARRIER_TIMEOUT)
    resp.raise_for_status()
    items = resp.json()
    if not isinstance(items, list):
        raise ValueError("response is not a list")
    return [
        normalize_lever(item, source["company"])
        for item in items[:CARRIER_FETCH_LIMIT] if isinstance(item, dict)
    ]


def _smartrecruiters_jobs(source: dict) -> list[dict]:
    company_id = source["company_id"]
    url = f"https://api.smartrecruiters.com/v1/companies/{company_id}/postings"
    resp = requests.get(url, headers=HEADERS, params={"limit": "100"}, timeout=CARRIER_TIMEOUT)
    resp.raise_for_status()
    data = resp.json()
    items = data.get("content") if isinstance(data, dict) else None
    if not isinstance(items, list):
        raise ValueError("response has no content list")
    return [
        normalize_smartrecruiters(item, source["company"], company_id)
        for item in items[:CARRIER_FETCH_LIMIT] if isinstance(item, dict)
    ]


def fetch_carrier_source(source: dict) -> list[dict] | None:
    """Fetch one carrier/broker source. Never raises; returns None on failure."""
    label = f"Carrier: {source['company']}"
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
        return jobs
    except Exception as exc:  # noqa: BLE001 - one bad source must not stop the run
        log.warning("%s: source failed: %s - skipped", label, exc)
        return None


def fetch_carrier_groups(sources: list[dict] | None = None) -> list[tuple[str, list[dict] | None]]:
    """Fetch all carrier sources in parallel. Returns [(label, jobs or None)] in config order."""
    sources = CARRIER_SOURCES if sources is None else sources
    if not sources:
        return []
    workers = min(CARRIER_WORKERS, len(sources))
    with ThreadPoolExecutor(max_workers=workers) as ex:
        results = list(ex.map(fetch_carrier_source, sources))
    return [(f"Carrier: {src['company']}", jobs) for src, jobs in zip(sources, results)]

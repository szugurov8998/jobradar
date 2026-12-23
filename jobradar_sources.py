#!/usr/bin/env python3
"""JobRadar source layer: raw normalizers, parsers, and the live fetchers."""

from __future__ import annotations

import datetime as dt
import json
import os
import re
import time
from html import unescape
from urllib.parse import urljoin

import requests

from jobradar_common import (
    NY_TZ,
    REQUEST_TIMEOUT,
    clean_html,
    extract_annual_pay_from_text,
    extract_pay_from_text,
    extract_pay_ru_from_text,
    format_annual_pay,
    log,
    parse_date,
)


# ---------------------------------------------------------------------------
# Profile settings (edit here to change the search)
# ---------------------------------------------------------------------------

# JSearch rotation: 5 calls per run. Even New York dates use 4 carrier
# queries + 1 insurance query. Odd New York dates use 3 carrier queries +
# 1 insurance query + the part-time student query. The carrier cursor moves
# by the number of carrier calls used (4 or 3), so every carrier query still
# rotates in order and the student query does not move the cursor. The list
# runs all "intern New York" forms first, then all "underwriting OR claims
# New York" forms. The insurance slot rotates through 4 queries.
JSEARCH_INSURANCE_QUERIES = [
    "claims assistant New York",
    "underwriting assistant New York",
    "insurance agency customer service representative New York",
    "insurance intern New York",
]

JSEARCH_CARRIER_NAMES = [
    "Travelers", "Chubb", "The Hartford", "AIG", "MetLife",
    "New York Life", "Prudential", "MassMutual", "Guardian", "Zurich",
    "Allianz", "Nationwide", "CNA", "Markel", "Everest",
    "W.R. Berkley", "Arch", "Starr", "Munich Re", "Swiss Re",
    "Hiscox", "Marsh", "Aon", "WTW", "Gallagher",
]

JSEARCH_CARRIER_QUERIES = [
    f"{name} intern New York" for name in JSEARCH_CARRIER_NAMES
] + [
    f"{name} underwriting OR claims New York" for name in JSEARCH_CARRIER_NAMES
]

# General student query, used on odd New York dates. It does not move the
# carrier cursor. The old weekend query is not in the 5-call rotation.
JSEARCH_STUDENT_QUERY = "part time student jobs in New York, NY"

# The free JSearch plan allows 200 calls a month. One run makes 5 calls.

JSEARCH_MAX_CALLS = 5
JSEARCH_CARRIER_CALLS_PER_RUN = 4
# Cursor anchor: this date starts at the same carrier index the old 4-per-day
# formula gave it, so the move to 3/4 alternating does not jump the cursor.
JSEARCH_CARRIER_CURSOR_EPOCH = dt.date(2026, 12, 24)

# All saved queries in the cloud rotation (50 carrier + 4 insurance + 1 student).
JSEARCH_QUERIES = (
    JSEARCH_CARRIER_QUERIES + JSEARCH_INSURANCE_QUERIES + [JSEARCH_STUDENT_QUERY]
)
JSEARCH_CARRIER_QUERY_SET = frozenset(JSEARCH_CARRIER_QUERIES)

# rusrek.com: work listings ("Работа – требуются"). No key, no login, no cookies.


RUSREK_BASE = "https://rusrek.com"


RUSREK_LIST_URLS = [
    "https://rusrek.com/mall/job_help_wanted-b381934_0-ru/",
    "https://rusrek.com/mall/job_help_wanted-b381934_0-ru/?PAGEN_1=2",
]


RUSREK_MAX_DETAILS = 12


RUSREK_PAUSE_SECONDS = 0.8


BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/122.0 Safari/537.36"
)

# NYC Open Data: "Jobs NYC Postings" (official DCAS city job board). Keyless Socrata API.


NYC_JOBS_API = "https://data.cityofnewyork.us/resource/kpav-sd4t.json"


NYC_JOBS_LIMIT = 1000


NYC_JOBS_WHERE = "full_time_part_time_indicator='P'"
# The API rows have no apply URL field today. Fall back to the NYC jobs search page.


NYC_JOBS_SEARCH_URL = "https://www.nyc.gov/employment"


NYC_LINK_FIELDS = ("posting_url", "apply_url", "job_url", "job_link", "url", "link")


NYC_BOROUGH_PATTERNS = (
    ("Manhattan, NY", re.compile(r"\bmanhattan\b", re.I)),
    ("Brooklyn, NY", re.compile(r"\b(?:brooklyn|bklyn)\b", re.I)),
    ("Queens, NY", re.compile(r"\b(?:queens|qns)\b|\bl\s*i\s*city\b|\blong\s+island\s+city\b", re.I)),
    ("Bronx, NY", re.compile(r"\bbronx\b", re.I)),
    ("Staten Island, NY", re.compile(r"\bstaten\s+island\b", re.I)),
)
# NYC Jobs only: keep student-style rows, drop professional roles and high hourly rates.


NYC_STUDENT_TITLE_RE = re.compile(
    r"\b(?:college\s+aide|student|intern|trainee|clerk|aide|assistant)\b", re.I
)


NYC_BLOCKED_TITLE_RE = re.compile(
    r"physician|nurse|attorney|lawyer|director|supervisor|manager|commissioner|"
    r"engineer|architect|psychologist|therapist|prosecutor|administrator|officer|"
    r"inspector|examiner",
    re.I,
)


NYC_MAX_HOURLY = 40.0

# Locations that count as "reachable commute".


# ---------------------------------------------------------------------------
# Normalizers: each source raw item -> one internal shape
# ---------------------------------------------------------------------------

def _base_job(**kw) -> dict:
    return {
        "title": "", "company": "", "location": "", "source": "",
        "apply_url": "", "posted_date": None,
        "pay_min_h": None, "pay_max_h": None, "pay_estimated": False,
        "pay_annual_min": None, "pay_annual_max": None,
        "pay_text": None, "pay_period": "",
        "text": "", "employment": "", "sample": False,
        "carrier_search": False,
        **kw,
    }


def normalize_jsearch(raw: dict) -> dict:
    parts = [raw.get("job_city"), raw.get("job_state"), raw.get("job_country")]
    location = ", ".join(str(p).strip() for p in parts if p)
    text = clean_html(raw.get("job_description") or "")
    min_h = max_h = None
    annual_min = annual_max = None
    pay_text = None
    pay_period = ""
    period = str(raw.get("job_salary_period") or "").lower()
    currency = str(raw.get("job_salary_currency") or "USD").upper()
    per_hour = {"hour": 1.0, "day": 8.0, "week": 40.0, "month": 173.33, "year": 2080.0}
    factor = per_hour.get(period)
    if currency == "USD" and factor:
        if raw.get("job_min_salary") is not None:
            min_h = float(raw["job_min_salary"]) / factor
        if raw.get("job_max_salary") is not None:
            max_h = float(raw["job_max_salary"]) / factor
        if min_h is not None or max_h is not None:
            pay_period = period
        if period in ("year", "annual", "yearly"):
            if raw.get("job_min_salary") is not None:
                annual_min = float(raw["job_min_salary"])
            if raw.get("job_max_salary") is not None:
                annual_max = float(raw["job_max_salary"])
    if min_h is None and max_h is None and annual_min is None and annual_max is None:
        min_h, max_h = extract_pay_from_text(text)
        if min_h is not None or max_h is not None:
            pay_period = "hour"
        else:
            annual_min, annual_max = extract_annual_pay_from_text(text)
            if annual_min is not None or annual_max is not None:
                pay_period = "year"
                pay_text = format_annual_pay(annual_min, annual_max)
    return _base_job(
        title=str(raw.get("job_title") or "").strip(),
        company=str(raw.get("employer_name") or "").strip(),
        location=location,
        source="jsearch",
        apply_url=str(raw.get("job_apply_link") or raw.get("job_google_link") or "").strip(),
        posted_date=parse_date(raw.get("job_posted_at_datetime_utc") or raw.get("job_posted_at_timestamp")),
        pay_min_h=min_h,
        pay_max_h=max_h,
        pay_annual_min=annual_min,
        pay_annual_max=annual_max,
        pay_period=pay_period,
        pay_text=pay_text,
        text=text,
        employment=str(raw.get("job_employment_type") or ""),
        carrier_search=bool(raw.get("carrier_search")),
    )


def nyc_posting_allowed(raw: dict) -> bool:
    """NYC Jobs: skip Internal postings (city employees only)."""
    return str(raw.get("posting_type") or "").strip().lower() != "internal"


def nyc_is_student_row(raw: dict) -> bool:
    """True when the row looks like a student / entry support role."""
    if str(raw.get("career_level") or "").strip().lower() == "student":
        return True
    title = str(raw.get("business_title") or "")
    if NYC_STUDENT_TITLE_RE.search(title):
        return True
    return "college aide" in str(raw.get("civil_service_title") or "").lower()


def nyc_reject_reason(raw: dict) -> str | None:
    """Return why an NYC Jobs row is not student-friendly, or None to keep it."""
    if not nyc_posting_allowed(raw):
        return "internal posting"
    if not nyc_is_student_row(raw):
        return "not a student row"
    titles = f"{raw.get('business_title') or ''} {raw.get('civil_service_title') or ''}"
    blocked = NYC_BLOCKED_TITLE_RE.search(titles)
    if blocked:
        return f"professional title: {blocked.group(0).lower()}"
    if str(raw.get("salary_frequency") or "").strip().lower() == "hourly":
        start = None
        for field in ("salary_range_from", "salary_range_to"):
            try:
                start = float(raw.get(field))
                break
            except (TypeError, ValueError):
                continue
        if start is not None and start > NYC_MAX_HOURLY:
            return f"hourly pay starts above ${NYC_MAX_HOURLY:.0f}/hr"
    elif not nyc_is_student_row(raw):
        return "non-hourly pay and not a student row"
    return None


def nyc_location(work_location: str) -> str:
    """Detect the borough from the street address text. Never guess: default New York."""
    loc = work_location or ""
    for label, pattern in NYC_BOROUGH_PATTERNS:
        if pattern.search(loc):
            return label
    return "New York, NY"


def _money_text(value) -> str | None:
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    if v.is_integer():
        return f"${int(v):,}"
    return f"${v:,.2f}".rstrip("0").rstrip(".")


def nyc_salary_text(from_v, to_v, frequency: str) -> str | None:
    """Show a non-hourly salary as listed, e.g. '$41,600–$43,680/year'."""
    low = _money_text(from_v)
    high = _money_text(to_v)
    if low is None and high is None:
        return None
    suffix = {
        "annual": "/year", "yearly": "/year", "daily": "/day",
        "weekly": "/week", "monthly": "/month",
    }.get((frequency or "").strip().lower(), "")
    if low is not None and high is not None and low != high:
        return f"{low}–{high}{suffix}"
    return f"{low or high}{suffix}"


def normalize_nyc_jobs(raw: dict) -> dict:
    """Raw Socrata row from NYC Open Data kpav-sd4t (Jobs NYC Postings)."""
    text = clean_html(raw.get("job_description") or "")
    title = str(raw.get("business_title") or raw.get("civil_service_title") or "").strip()
    company = str(raw.get("agency") or "").strip()
    frequency = str(raw.get("salary_frequency") or "").strip()
    min_h = max_h = None
    annual_min = annual_max = None
    pay_text = None
    if frequency.lower() == "hourly":
        try:
            if raw.get("salary_range_from") not in (None, ""):
                min_h = float(raw["salary_range_from"])
            if raw.get("salary_range_to") not in (None, ""):
                max_h = float(raw["salary_range_to"])
        except (TypeError, ValueError):
            min_h = max_h = None
    else:
        pay_text = nyc_salary_text(raw.get("salary_range_from"), raw.get("salary_range_to"), frequency)
        if frequency.lower() in ("annual", "yearly"):
            try:
                if raw.get("salary_range_from") not in (None, ""):
                    annual_min = float(raw["salary_range_from"])
                if raw.get("salary_range_to") not in (None, ""):
                    annual_max = float(raw["salary_range_to"])
            except (TypeError, ValueError):
                annual_min = annual_max = None

    if min_h is not None or max_h is not None:
        pay_period = "hour"
    elif pay_text:
        pay_period = frequency.lower()
    else:
        pay_period = ""

    url = ""
    for key in NYC_LINK_FIELDS:
        value = str(raw.get(key) or "").strip()
        if value.startswith(("http://", "https://")):
            url = value
            break
    if not url:
        url = NYC_JOBS_SEARCH_URL

    indicator = str(raw.get("full_time_part_time_indicator") or "").strip().upper()
    return _base_job(
        title=title,
        company=company,
        location=nyc_location(str(raw.get("work_location") or raw.get("work_location_1") or "")),
        source="nyc_jobs",
        apply_url=url,
        posted_date=parse_date(raw.get("posting_date")),
        pay_min_h=min_h,
        pay_max_h=max_h,
        pay_annual_min=annual_min,
        pay_annual_max=annual_max,
        pay_text=pay_text,
        pay_period=pay_period,
        text=text,
        employment="PART_TIME" if indicator == "P" else "",
    )


def normalize_rusrek(raw: dict) -> dict:
    """Raw item: title, company, location, date, url, text, employment."""
    text = clean_html(raw.get("text") or "")
    min_h, max_h = extract_pay_ru_from_text(text)
    if min_h is None and max_h is None:
        min_h, max_h = extract_pay_from_text(text)
    pay_period = "hour" if (min_h is not None or max_h is not None) else ""
    return _base_job(
        title=str(raw.get("title") or "").strip(),
        company=str(raw.get("company") or "").strip() or "RusRek poster",
        location=str(raw.get("location") or "").strip() or "New York, NY",
        source="rusrek",
        apply_url=str(raw.get("url") or "").strip(),
        posted_date=parse_date(raw.get("date")),
        pay_min_h=min_h,
        pay_max_h=max_h,
        pay_period=pay_period,
        text=text,
        employment=str(raw.get("employment") or ""),
    )


# ---------------------------------------------------------------------------
# rusrek.com parser. The site is a Bitrix board. A listing link looks like
# /mall/<slug>__<id>/ or /mall/<slug>_<id>/. Detail pages carry a schema.org
# JobPosting JSON-LD block; plain HTML is the fallback.
# ---------------------------------------------------------------------------

LD_JSON_RE = re.compile(
    r'<script[^>]+type=["\']application/ld\+json["\'][^>]*>(.*?)</script>', re.S | re.I
)


DETAIL_PATH_RE = re.compile(r"/mall/[a-z0-9_]+_{1,2}\d{5,}/?$", re.I)


LIST_ITEM_RE = re.compile(
    r'<h2[^>]+class="[^"]*ads-header[^"]*"[^>]*>\s*<a[^>]+href="([^"]+)"[^>]*>(.*?)</a>',
    re.S | re.I,
)


ROUGH_DATE_RE = re.compile(
    r'<li[^>]+title="[^"]*Дата обновления[^"]*"[^>]*>.*?(\d{1,2}/\d{1,2}/\d{4})', re.S | re.I
)


RUSREK_CITY_MAP = {
    "new-york": "New York, NY",
    "new york": "New York, NY",
    "nyc": "New York, NY",
    "brooklyn": "Brooklyn, NY",
    "queens": "Queens, NY",
    "bronx": "Bronx, NY",
    "staten island": "Staten Island, NY",
    "jersey city": "Jersey City, NJ",
    "newark": "Newark, NJ",
    "hoboken": "Hoboken, NJ",
    "miami": "Miami, FL",
}


def clean_rusrek_city(locality: str) -> str:
    loc = re.sub(r"\s+", " ", (locality or "").strip()).lower()
    if not loc:
        return "New York, NY"
    if loc in RUSREK_CITY_MAP:
        return RUSREK_CITY_MAP[loc]
    if re.search(r"[а-яё]", loc):
        return "New York, NY"
    return f"{loc.title()}, NY"


def parse_rusrek_list(html: str, base_url: str = RUSREK_BASE) -> list[dict]:
    """Return [{"title", "url"}] for listing links on a category page."""
    items: list[dict] = []
    seen: set[str] = set()
    for href, title_html in LIST_ITEM_RE.findall(html or ""):
        href = unescape(href).strip()
        path = href.split("?")[0].split("#")[0]
        if not DETAIL_PATH_RE.search(path):
            continue
        url = urljoin(base_url + "/", href)
        if url in seen:
            continue
        seen.add(url)
        items.append({"title": clean_html(title_html), "url": url})
    return items


def parse_rusrek_detail(html: str, url: str, fallback_title: str = "") -> dict | None:
    """Parse one rusrek listing page into a raw job dict. Returns None if empty."""
    html = html or ""
    title = ""
    text = ""
    date = None
    location = ""
    company = ""
    employment = ""

    # 1) schema.org JobPosting JSON-LD (most reliable when present)
    for block in LD_JSON_RE.findall(html):
        try:
            data = json.loads(block.strip())
        except (ValueError, TypeError):
            continue
        if isinstance(data, list):
            data = next((d for d in data if isinstance(d, dict)), {})
        if not isinstance(data, dict) or data.get("@type") != "JobPosting":
            continue
        title = str(data.get("title") or "").strip()
        text = clean_html(str(data.get("description") or ""))
        date = parse_date(data.get("datePosted"))
        org = data.get("hiringOrganization")
        if isinstance(org, dict) and org.get("name"):
            company = str(org["name"]).strip()
        loc = data.get("jobLocation")
        if isinstance(loc, list) and loc:
            loc = loc[0]
        if isinstance(loc, dict):
            address = loc.get("address") if isinstance(loc.get("address"), dict) else {}
            location = clean_rusrek_city(str(address.get("addressLocality") or ""))
        etype = str(data.get("employmentType") or "")
        if etype.upper() in ("PART_TIME", "FULL_TIME", "CONTRACTOR", "TEMPORARY", "INTERN"):
            employment = etype
        break

    # 2) Plain HTML fallback
    if not title:
        m = re.search(r'<div[^>]+class="[^"]*der-title[^"]*"[^>]*>\s*<h1[^>]*>(.*?)</h1>', html, re.S | re.I)
        if m:
            title = clean_html(re.sub(r"<small[^>]*>.*?</small>", " ", m.group(1), flags=re.S | re.I))
    if not text:
        m = re.search(r'<div[^>]+class="[^"]*tab_content[^"]*"[^>]*>(.*?)</div>\s*(?:<form|<div[^>]+class="[^"]*(?:review|detail-box))', html, re.S | re.I)
        if m:
            text = clean_html(m.group(1))
    m = ROUGH_DATE_RE.search(html)
    if m:
        updated = parse_date(m.group(1))
        if updated:
            date = updated

    title = title or fallback_title
    if not title or not text:
        return None
    return {
        "title": title,
        "company": company or "RusRek poster",
        "location": location or "New York, NY",
        "date": date,
        "url": url,
        "text": text,
        "employment": employment,
    }


# ---------------------------------------------------------------------------
# Live fetchers. Each returns a list of normalized jobs, or None when skipped.
# ---------------------------------------------------------------------------

def _carrier_cursor_index(date: dt.date) -> int:
    """Return the next carrier query index for a New York date.

    Odd dates use 3 carrier queries, even dates use 4. The cursor moves by the
    number used, so the 50 carrier queries run in order without gaps.
    """
    epoch = JSEARCH_CARRIER_CURSOR_EPOCH
    base = (epoch.toordinal() * JSEARCH_CARRIER_CALLS_PER_RUN) % len(JSEARCH_CARRIER_QUERIES)
    total = 0
    day = epoch
    if date >= epoch:
        while day < date:
            total += 3 if day.day % 2 == 1 else JSEARCH_CARRIER_CALLS_PER_RUN
            day += dt.timedelta(days=1)
    else:
        while day > date:
            day -= dt.timedelta(days=1)
            total -= 3 if day.day % 2 == 1 else JSEARCH_CARRIER_CALLS_PER_RUN
    return (base + total) % len(JSEARCH_CARRIER_QUERIES)


def select_jsearch_queries(now: dt.datetime | None = None) -> list[str]:
    """Return 5 queries for one run.

    Even New York dates: 4 carrier queries + 1 insurance query.
    Odd New York dates: 3 carrier queries + 1 insurance query + student query.
    """
    now = now or dt.datetime.now(NY_TZ)
    date = now.date()
    is_odd = date.day % 2 == 1
    carrier_calls = JSEARCH_CARRIER_CALLS_PER_RUN - 1 if is_odd else JSEARCH_CARRIER_CALLS_PER_RUN
    start = _carrier_cursor_index(date)
    carrier_queries = [
        JSEARCH_CARRIER_QUERIES[(start + i) % len(JSEARCH_CARRIER_QUERIES)]
        for i in range(carrier_calls)
    ]
    insurance_query = JSEARCH_INSURANCE_QUERIES[date.toordinal() % len(JSEARCH_INSURANCE_QUERIES)]
    queries = carrier_queries + [insurance_query]
    if is_odd:
        queries.append(JSEARCH_STUDENT_QUERY)
    return queries


def fetch_jsearch() -> list[dict] | None:
    key = os.environ.get("RAPIDAPI_KEY", "").strip()
    if not key:
        log.warning("jsearch: RAPIDAPI_KEY not set - source skipped")
        return None
    headers = {"X-RapidAPI-Key": key, "X-RapidAPI-Host": "jsearch.p.rapidapi.com"}
    queries = select_jsearch_queries()
    log.info("jsearch: running %d of %d saved queries (max %d calls per run)",
             len(queries), len(JSEARCH_QUERIES), JSEARCH_MAX_CALLS)
    jobs: list[dict] = []
    ok = 0
    for query in queries:
        try:
            resp = requests.get(
                "https://jsearch.p.rapidapi.com/search-v2",
                headers=headers,
                params={
                    "query": query, "page": "1", "num_pages": "1",
                    "date_posted": "week", "country": "us",
                },
                timeout=REQUEST_TIMEOUT,
            )
            resp.raise_for_status()
            payload = resp.json()
            data = payload.get("data") if isinstance(payload, dict) else None
            items = data.get("jobs") if isinstance(data, dict) else None
            if not isinstance(items, list):
                log.warning("jsearch: response for %r has no data.jobs list - skipped", query)
                continue
            ok += 1
            is_carrier_query = query in JSEARCH_CARRIER_QUERY_SET
            for item in items:
                if not isinstance(item, dict):
                    continue
                job = normalize_jsearch(item)
                if is_carrier_query:
                    job["carrier_search"] = True
                jobs.append(job)
            log.info("jsearch: %d raw jobs for %r%s", len(items), query,
                     " [carrier search]" if is_carrier_query else "")
        except Exception as exc:  # noqa: BLE001 - keep other sources working
            log.warning("jsearch: query %r failed: %s", query, exc)
    return jobs if ok else None


def _resp_text(resp) -> str:
    """Decode a response as UTF-8 when the server does not name a charset."""
    ctype = (resp.headers.get("Content-Type") or "").lower()
    if "charset=" not in ctype:
        resp.encoding = "utf-8"
    return resp.text


def fetch_nyc_jobs() -> list[dict] | None:
    """Read NYC Open Data "Jobs NYC Postings" (keyless). Never raises."""
    headers = {"User-Agent": BROWSER_UA, "Accept": "application/json"}
    try:
        resp = requests.get(
            NYC_JOBS_API,
            headers=headers,
            params={"$limit": str(NYC_JOBS_LIMIT), "$where": NYC_JOBS_WHERE},
            timeout=REQUEST_TIMEOUT,
        )
        resp.raise_for_status()
        rows = resp.json()
        if not isinstance(rows, list):
            log.warning("nyc jobs: response is not a list - source skipped")
            return None
        jobs: list[dict] = []
        rejected: dict[str, int] = {}
        for item in rows:
            if not isinstance(item, dict):
                continue
            reason = nyc_reject_reason(item)
            if reason:
                key = reason.split(":")[0]
                rejected[key] = rejected.get(key, 0) + 1
                continue
            jobs.append(normalize_nyc_jobs(item))
        rejected_total = sum(rejected.values())
        log.info("nyc jobs: %d part-time rows, %d filtered out (%s), %d raw jobs",
                 len(rows), rejected_total,
                 ", ".join(f"{k}={v}" for k, v in sorted(rejected.items())) or "none",
                 len(jobs))
        return jobs if jobs else None
    except Exception as exc:  # noqa: BLE001 - never block JSearch results
        log.warning("nyc jobs: source failed: %s", exc)
        return None


def fetch_rusrek() -> list[dict] | None:
    """Read rusrek.com without a key, gently. Never raises; returns None on failure."""
    headers = {
        "User-Agent": BROWSER_UA,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "ru-RU,ru;q=0.9,en;q=0.8",
    }
    try:
        session = requests.Session()
        links: list[dict] = []
        for page_url in RUSREK_LIST_URLS:
            try:
                resp = session.get(page_url, headers=headers, timeout=REQUEST_TIMEOUT)
                if resp.status_code != 200:
                    log.warning("rusrek: list page %s returned HTTP %s (blocked or moved?) - skipped",
                                page_url, resp.status_code)
                else:
                    found = parse_rusrek_list(_resp_text(resp), RUSREK_BASE)
                    log.info("rusrek: %d listing links on %s", len(found), page_url)
                    links.extend(found)
            except Exception as exc:  # noqa: BLE001
                log.warning("rusrek: list page %s failed: %s", page_url, exc)
            time.sleep(RUSREK_PAUSE_SECONDS)

        unique: list[dict] = []
        seen: set[str] = set()
        for item in links:
            if item["url"] in seen:
                continue
            seen.add(item["url"])
            unique.append(item)

        if not unique:
            log.warning("rusrek: no listing links found - source skipped")
            return None

        jobs: list[dict] = []
        for item in unique[:RUSREK_MAX_DETAILS]:
            try:
                resp = session.get(item["url"], headers=headers, timeout=REQUEST_TIMEOUT)
                if resp.status_code != 200:
                    log.warning("rusrek: detail %s returned HTTP %s", item["url"], resp.status_code)
                else:
                    raw = parse_rusrek_detail(_resp_text(resp), item["url"], item.get("title", ""))
                    if raw:
                        jobs.append(normalize_rusrek(raw))
                    else:
                        log.info("rusrek: could not parse %s", item["url"])
            except Exception as exc:  # noqa: BLE001
                log.warning("rusrek: detail %s failed: %s", item["url"], exc)
            time.sleep(RUSREK_PAUSE_SECONDS)

        log.info("rusrek: %d raw jobs", len(jobs))
        return jobs if jobs else None
    except Exception as exc:  # noqa: BLE001
        log.warning("rusrek: source failed: %s", exc)
        return None

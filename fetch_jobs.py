#!/usr/bin/env python3
"""JobRadar: fetch, filter, score, encrypt, and save NYC student-friendly jobs.

Run:
    python fetch_jobs.py          # live fetch (JSearch + rusrek.com), asks for JOBRADAR_PASSPHRASE
    python fetch_jobs.py --mock   # use fixtures/mock_jobs.json (sample data)

Sources:
    JSearch (RapidAPI, /search-v2)   needs RAPIDAPI_KEY
    NYC Jobs (NYC Open Data, Socrata) no key, part-time postings
    rusrek.com (public HTML pages)   no key, read gently with a browser user agent

Output: docs/jobs.json, an AES-GCM encrypted envelope. docs/index.html asks
for the passphrase and decrypts it in the browser. Plain job data is never
written to docs/ and must never be committed.

Keys and the passphrase come from environment variables only. A local .env
file (gitignored) is loaded when present; real environment variables win.
"""

from __future__ import annotations

import argparse
import base64
import datetime as dt
import json
import logging
import os
import re
import sys
import time
from html import unescape
from pathlib import Path
from urllib.parse import urljoin
from zoneinfo import ZoneInfo

import requests
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC

ROOT = Path(__file__).resolve().parent
DOCS_FILE = ROOT / "docs" / "jobs.json"
MOCK_FILE = ROOT / "fixtures" / "mock_jobs.json"
NY_TZ = ZoneInfo("America/New_York")

PAY_FLOOR_HOURLY = 18.0
MAX_JOBS = 20
REQUEST_TIMEOUT = 20

# Encryption settings. docs/index.html reads these from the file, so keep the
# format and the KDF in sync with docs/app.js.
ENVELOPE_FORMAT = "jobradar-encrypted-v1"
PASSPHRASE_ENV = "JOBRADAR_PASSPHRASE"
# Local mock runs only. Sample data only. Real runs require the secret.
MOCK_PASSPHRASE = "jobradar-sample-pass"
PBKDF2_ITERATIONS = 250_000

# ---------------------------------------------------------------------------
# Profile settings (edit here to change the search)
# ---------------------------------------------------------------------------

JSEARCH_QUERIES = [
    "part time student jobs in New York, NY",
    "weekend part time jobs in New York, NY",
]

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
NYC_AREAS = [
    "new york", "manhattan", "brooklyn", "queens", "bronx", "staten island",
    "nyc", "new york city", "long island city", "astoria", "flushing",
    "jamaica", "harlem", "soho", "midtown", "williamsburg", "bushwick",
    "downtown brooklyn", "forest hills", "bay ridge", "coney island",
    "yorkville", "sunnyside", "ridgewood", "park slope", "brooklyn heights",
]
NEARBY_NJ = [
    "jersey city", "hoboken", "newark", "union city", "west new york",
    "weehawken", "north bergen", "secaucus", "kearny", "bayonne", "guttenberg",
    "hackensack", "fort lee", "cliffside park", "palisades park", "englewood",
    "bloomfield", "montclair", "belleville", "harrison", "east orange",
    "irvington", "elizabeth", "linden", "rahway", "passaic", "clifton",
    "fairview", "ridgefield", "teaneck", "paramus",
]
NEARBY_NY = [
    "yonkers", "mount vernon", "new rochelle", "great neck", "mineola",
    "valley stream", "hempstead", "floral park", "elmont",
]

# Listings with these words are never a fit (English and Russian).
EXCLUDE_PHRASES = [
    "commission only", "commission-only", "100% commission", "only commission",
    "unpaid", "volunteer", "no pay", "equity only", "for credit",
    "без оплаты", "волонт",
]
# Hard blocklist: MLM and commission spam. Dropped before scoring.
BLOCKED_COMPANY_RE = re.compile(
    r"\b(?:vector marketing|cutco|primerica|world financial group|wfg|"
    r"southwestern advantage|american income life|globe life)\b",
    re.I,
)
BLOCKED_PHRASE_RE = re.compile(
    r"uncapped commission|100%\s*commission|base-appt|per appointment|"
    r"be your own boss|1099 contractor|make up to \$[0-9,]{3,}",
    re.I,
)
SENIOR_TITLE_RE = re.compile(
    r"\b(senior|sr\.?|director|principal|vice president|vp|chief|head of|owner|cdl)\b",
    re.I,
)
WEEKEND_RE = re.compile(
    r"\b(weekend|weekends|saturday|sundays?|sat/sun|sat\.?\s*[-–/]\s*sun\.?)\b|выходн",
    re.I,
)
WEEKDAY_ONLY_RE = re.compile(
    r"\bm\s*[-/]\s*f\b|\b(пн|понедельник)\s*[-–—]\s*(пт|пятниц\w*)",
    re.I,
)
# Fixed day ranges like "Monday through Friday" or "Tuesday to Saturday".
DAY_RANGE_RE = re.compile(
    r"\b(mon(?:day)?|tues?(?:day)?|wed(?:nesday)?|thu(?:rs?(?:day)?)?|fri(?:day)?|sat(?:urday)?|sun(?:day)?)"
    r"\s*(?:-|–|—|to|through)\s*"
    r"(mon(?:day)?|tues?(?:day)?|wed(?:nesday)?|thu(?:rs?(?:day)?)?|fri(?:day)?|sat(?:urday)?|sun(?:day)?)\b",
    re.I,
)
DAY_INDEX = {"mon": 0, "tue": 1, "wed": 2, "thu": 3, "fri": 4, "sat": 5, "sun": 6}
HIS_DAYS = {0, 3, 5, 6}  # Monday, Thursday, Saturday, Sunday
FULL_TIME_ONLY_RE = re.compile(
    r"\bfull[\s-]?time\s+only\b|\bonly\s+full[\s-]?time\b"
    r"|\bmust\s+(?:be\s+)?(?:available\s+)?full[\s-]?time\b",
    re.I,
)
OPEN_AVAIL_RE = re.compile(
    r"\bmust\s+have\s+open\s+availability\b|\bopen\s+availability\s+(?:is\s+)?required\b"
    r"|\brequires?\s+open\s+availability\b|\bopen\s+availability\s+only\b",
    re.I,
)
SHIFT_FLEX_RE = re.compile(
    r"\b(?:shift\s+work|shift\s+schedules?|choose\s+your\s+own\s+shifts?|pick\s+your\s+shifts?|per\s+diem)\b",
    re.I,
)
EVENT_GIG_RE = re.compile(
    r"\b(?:event\s+staff|event\s+staffing|catering|banquets?|brand\s+ambassador)\b", re.I
)
TUTOR_STUDENT_WORKER_RE = re.compile(r"\b(?:student\s+worker|tutors?|tutoring)\b", re.I)
WEEKDAY_MENTION_RE = re.compile(
    r"\b(?:monday|tuesday|wednesday|thursday|friday|saturday|sunday|weekdays?|weekends?)\b",
    re.I,
)
NO_EXPERIENCE_RE = re.compile(
    r"\b(no experience|no prior experience|will train|training provided|no experience needed|no experience required)\b"
    r"|без опыта|опыт не требуется|не требуется опыт",
    re.I,
)
FLEXIBLE_RE = re.compile(r"flexible|гибк", re.I)
STUDENT_RE = re.compile(r"student|студент", re.I)
PART_TIME_RE = re.compile(
    r"part[\s-]?time|parttime|подработк|неполн\w*\s+(?:рабоч\w+\s+)?день|неполная занятость",
    re.I,
)
HOURLY_RANGE_RE = re.compile(
    r"\$\s?(\d{1,2}(?:\.\d{1,2})?)\s*(?:-|–|—|to)\s*\$\s?(\d{1,2}(?:\.\d{1,2})?)\s*(?:/|per\s*)?\s*(?:hr|hour)\b",
    re.I,
)
HOURLY_SINGLE_RE = re.compile(
    r"\$\s?(\d{1,2}(?:\.\d{1,2})?)\s*(?:/|per\s*)\s*(?:hr|hour)\b", re.I
)
# Russian hourly pay: "от 19 до 21 в час", "$18 в час", "20$ в час".
PAY_RU_RANGE_RE = re.compile(
    r"(?:от\s+)?\$?\s?(\d{1,2}(?:[.,]\d{1,2})?)\s*(?:-|–|—|до)\s*\$?\s?(\d{1,2}(?:[.,]\d{1,2})?)"
    r"\s*(?:долл\w*|\$)?\s*(?:в\s*час|за\s*час|/час|в\s*ч\.|in\s*hour|/\s*hr|per\s*hour)",
    re.I,
)
PAY_RU_SINGLE_RE = re.compile(
    r"(?:от\s+)?\$?\s?(\d{1,2}(?:[.,]\d{1,2})?)\s*(?:\$|долл\w*)?\s*(?:в\s*час|за\s*час|/час|в\s*ч\.|in\s*hour|/hr|per\s*hour)",
    re.I,
)

log = logging.getLogger("jobradar")


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------

def load_dotenv(path: Path = ROOT / ".env") -> None:
    """Load KEY=VALUE lines from a local .env file. Existing env vars win."""
    if not path.is_file():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


TAG_RE = re.compile(r"<[^>]+>")
SPACE_RE = re.compile(r"\s+")


def clean_html(text: str) -> str:
    return SPACE_RE.sub(" ", unescape(TAG_RE.sub(" ", text or ""))).strip()


def norm_key(text: str) -> str:
    """Lowercase key that keeps letters and digits of any script (Latin, Cyrillic...)."""
    return re.sub(r"[\W_]+", "", (text or "").lower())


def parse_date(value) -> str | None:
    """Return YYYY-MM-DD from an ISO string, MM/DD/YYYY, or a unix timestamp."""
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)):
        try:
            return dt.datetime.fromtimestamp(value, dt.timezone.utc).date().isoformat()
        except (OverflowError, OSError, ValueError):
            return None
    s = str(value).strip()
    m = re.match(r"^(\d{4})-(\d{2})-(\d{2})", s)
    if m:
        return f"{m.group(1)}-{m.group(2)}-{m.group(3)}"
    m = re.match(r"^(\d{1,2})/(\d{1,2})/(\d{4})$", s)
    if m:
        month, day, year = int(m.group(1)), int(m.group(2)), int(m.group(3))
        if 1 <= month <= 12 and 1 <= day <= 31:
            return f"{year:04d}-{month:02d}-{day:02d}"
    return None


def _num(text: str) -> float:
    return float(text.replace(",", "."))


def extract_pay_from_text(text: str) -> tuple[float | None, float | None]:
    """Find an hourly rate written in the description, e.g. '$20/hr'."""
    if not text:
        return None, None
    m = HOURLY_RANGE_RE.search(text)
    if m:
        return float(m.group(1)), float(m.group(2))
    m = HOURLY_SINGLE_RE.search(text)
    if m:
        return float(m.group(1)), float(m.group(1))
    return None, None


def extract_pay_ru_from_text(text: str) -> tuple[float | None, float | None]:
    """Find a Russian hourly rate, e.g. 'от 19 до 21 в час' or '$18 в час'."""
    if not text:
        return None, None
    m = PAY_RU_RANGE_RE.search(text)
    if m:
        return _num(m.group(1)), _num(m.group(2))
    m = PAY_RU_SINGLE_RE.search(text)
    if m:
        return _num(m.group(1)), _num(m.group(1))
    return None, None


def format_pay(min_h: float | None, max_h: float | None, estimated: bool = False) -> str | None:
    if min_h is None and max_h is None:
        return None

    def fmt(v: float) -> str:
        return f"${round(v, 2):.2f}".rstrip("0").rstrip(".")

    if min_h is not None and max_h is not None and abs(max_h - min_h) >= 0.01:
        text = f"{fmt(min_h)}–{fmt(max_h)}/hr"
    else:
        text = f"{fmt(min_h if min_h is not None else max_h)}/hr"
    if estimated:
        text += " (est.)"
    return text


# ---------------------------------------------------------------------------
# Normalizers: each source raw item -> one internal shape
# ---------------------------------------------------------------------------

def _base_job(**kw) -> dict:
    return {
        "title": "", "company": "", "location": "", "source": "",
        "apply_url": "", "posted_date": None,
        "pay_min_h": None, "pay_max_h": None, "pay_estimated": False,
        "pay_text": None,
        "text": "", "employment": "", "sample": False,
        **kw,
    }


def normalize_jsearch(raw: dict) -> dict:
    parts = [raw.get("job_city"), raw.get("job_state"), raw.get("job_country")]
    location = ", ".join(str(p).strip() for p in parts if p)
    text = clean_html(raw.get("job_description") or "")
    min_h = max_h = None
    period = str(raw.get("job_salary_period") or "").lower()
    currency = str(raw.get("job_salary_currency") or "USD").upper()
    per_hour = {"hour": 1.0, "day": 8.0, "week": 40.0, "month": 173.33, "year": 2080.0}
    factor = per_hour.get(period)
    if currency == "USD" and factor:
        if raw.get("job_min_salary") is not None:
            min_h = float(raw["job_min_salary"]) / factor
        if raw.get("job_max_salary") is not None:
            max_h = float(raw["job_max_salary"]) / factor
    if min_h is None and max_h is None:
        min_h, max_h = extract_pay_from_text(text)
    return _base_job(
        title=str(raw.get("job_title") or "").strip(),
        company=str(raw.get("employer_name") or "").strip(),
        location=location,
        source="jsearch",
        apply_url=str(raw.get("job_apply_link") or raw.get("job_google_link") or "").strip(),
        posted_date=parse_date(raw.get("job_posted_at_datetime_utc") or raw.get("job_posted_at_timestamp")),
        pay_min_h=min_h,
        pay_max_h=max_h,
        text=text,
        employment=str(raw.get("job_employment_type") or ""),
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
        pay_text=pay_text,
        text=text,
        employment="PART_TIME" if indicator == "P" else "",
    )


def normalize_rusrek(raw: dict) -> dict:
    """Raw item: title, company, location, date, url, text, employment."""
    text = clean_html(raw.get("text") or "")
    min_h, max_h = extract_pay_ru_from_text(text)
    if min_h is None and max_h is None:
        min_h, max_h = extract_pay_from_text(text)
    return _base_job(
        title=str(raw.get("title") or "").strip(),
        company=str(raw.get("company") or "").strip() or "RusRek poster",
        location=str(raw.get("location") or "").strip() or "New York, NY",
        source="rusrek",
        apply_url=str(raw.get("url") or "").strip(),
        posted_date=parse_date(raw.get("date")),
        pay_min_h=min_h,
        pay_max_h=max_h,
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

def fetch_jsearch() -> list[dict] | None:
    key = os.environ.get("RAPIDAPI_KEY", "").strip()
    if not key:
        log.warning("jsearch: RAPIDAPI_KEY not set - source skipped")
        return None
    headers = {"X-RapidAPI-Key": key, "X-RapidAPI-Host": "jsearch.p.rapidapi.com"}
    jobs: list[dict] = []
    ok = 0
    for query in JSEARCH_QUERIES:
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
            jobs.extend(normalize_jsearch(item) for item in items if isinstance(item, dict))
            log.info("jsearch: %d raw jobs for %r", len(items), query)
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
    except Exception as exc:  # noqa: BLE001 - never block JSearch results
        log.warning("rusrek: source failed: %s", exc)
        return None


# ---------------------------------------------------------------------------
# Filter and score
# ---------------------------------------------------------------------------

def classify_location(location: str, text: str) -> tuple[str | None, str]:
    loc = (location or "").lower()
    if any(k in loc for k in NYC_AREAS):
        return "nyc", location.strip()
    if any(k in loc for k in NEARBY_NJ):
        return "nj", location.strip()
    if any(k in loc for k in NEARBY_NY):
        return "nearby", location.strip()
    if "remote" in loc or re.search(r"\bremote\b", text.lower()[:400]):
        if "new york" in text.lower() or "new york" in loc or ", ny" in loc:
            return "remote", location.strip() or "Remote"
        return None, location.strip()
    # No usable location field: accept only if the text clearly says New York.
    if not loc and "new york" in text.lower():
        return "nyc", "New York area"
    return None, location.strip()


def conflicting_day_range(hay: str) -> str | None:
    """Return 'Mon-Fri' style text when the post states a fixed day range that excludes his days."""
    for m in DAY_RANGE_RE.finditer(hay):
        start = DAY_INDEX[m.group(1)[:3].lower()]
        end = DAY_INDEX[m.group(2)[:3].lower()]
        span = (end - start) % 7 + 1
        days = {(start + i) % 7 for i in range(span)}
        # A fixed range of 5 or more days that misses one of his days is a clear conflict.
        if span >= 5 and not HIS_DAYS <= days:
            return f"{m.group(1).title()}–{m.group(2).title()}"
    return None


def evaluate(job: dict) -> tuple[int | None, list[str], str]:
    """Return (score, reasons, skip_reason). score is None when the job is skipped."""
    title = job["title"]
    company = job["company"]
    url = job["apply_url"]
    text = job["text"] or ""
    employment = (job["employment"] or "").lower()
    hay = f"{title} {text}".lower()
    title_l = title.lower()

    # Hard blocklist: MLM and commission spam. Drop before scoring.
    if BLOCKED_COMPANY_RE.search(company) or BLOCKED_PHRASE_RE.search(f"{title} {text}"):
        return None, [], "blocked MLM/commission post"

    if not title or not company or not url:
        return None, [], "missing title, company, or link"

    for phrase in EXCLUDE_PHRASES:
        if phrase in hay:
            return None, [], f"excluded phrase: {phrase}"

    if SENIOR_TITLE_RE.search(title_l):
        return None, [], "senior or non-student title"

    kind, loc_short = classify_location(job["location"], text)
    if kind is None:
        return None, [], "not in the NYC commute area"

    listed = job["pay_min_h"] is not None or job["pay_max_h"] is not None
    low = min(v for v in (job["pay_min_h"], job["pay_max_h"]) if v is not None) if listed else None
    if listed and low < PAY_FLOOR_HOURLY:
        return None, [], f"pay below ${PAY_FLOOR_HOURLY:.0f}/hr floor"

    pay_text = job.get("pay_text") or None
    has_part_time = bool(PART_TIME_RE.search(hay)) or "part" in employment
    has_weekend = bool(WEEKEND_RE.search(hay))
    has_flexible = bool(FLEXIBLE_RE.search(hay))
    has_shift_flex = bool(SHIFT_FLEX_RE.search(hay))
    has_event_gig = bool(EVENT_GIG_RE.search(hay))
    has_tutor_student = bool(TUTOR_STUDENT_WORKER_RE.search(hay))
    has_student = bool(STUDENT_RE.search(hay))
    has_no_exp = bool(NO_EXPERIENCE_RE.search(hay))
    has_entry = "entry level" in hay or "entry-level" in hay
    is_intern = bool(re.search(r"\bintern(ship)?\b", title_l))
    full_time = "full" in employment and "part" not in employment
    day_range_conflict = conflicting_day_range(hay)
    weekday_only = bool(WEEKDAY_ONLY_RE.search(hay))

    # Hard day conflicts: full-time only, open availability, and schedules that
    # exclude his days (Monday-Friday, m-f, Tuesday-Saturday, and similar).
    if FULL_TIME_ONLY_RE.search(hay):
        return None, [], "asks for full-time only"
    if OPEN_AVAIL_RE.search(hay):
        return None, [], "requires open availability"
    # A full-time field is fine when the text also offers part-time.
    if full_time and not has_part_time:
        return None, [], "full-time role"
    if day_range_conflict:
        return None, [], f"fixed schedule {day_range_conflict}"
    if weekday_only and not has_weekend:
        return None, [], "Monday-Friday schedule"

    score = 20
    reasons: list[str] = []

    # Pay
    if listed:
        pay_str = format_pay(job["pay_min_h"], job["pay_max_h"], job["pay_estimated"])
        score += 25
        if low >= 21:
            score += 5
        reasons.append(f"Pay listed at {pay_str}")
    elif pay_text:
        score += 10
        reasons.append(f"Pay listed as {pay_text}")
    else:
        pay_str = None

    # Schedule and student fit: strong boosts for the days and gigs he can take.
    if has_part_time:
        score += 10
        reasons.append("Part-time role")
    if has_weekend:
        score += 16
        reasons.append("Weekend or Saturday/Sunday shifts mentioned")
    if has_flexible:
        score += 10
        reasons.append("Flexible schedule mentioned")
    if has_shift_flex:
        score += 10
        reasons.append("Shift work or per diem mentioned")
    if has_event_gig:
        score += 10
        reasons.append("Event, catering, or banquet work")
    if has_tutor_student:
        score += 8
        reasons.append("Student worker or tutor role")
    if has_student:
        score += 8
        reasons.append("Student-friendly posting")
    if has_no_exp:
        score += 6
        reasons.append("No experience needed")
    elif has_entry:
        score += 4
        reasons.append("Entry-level role")
    if is_intern:
        score += 5
        reasons.append("Paid internship" if listed else "Internship")

    # Location
    if kind == "nyc":
        score += 15
        reasons.append(f"NYC commute: {loc_short}")
    elif kind == "nj":
        score += 12
        reasons.append(f"Nearby NJ commute: {loc_short}")
    elif kind == "nearby":
        score += 8
        reasons.append(f"Reachable commute: {loc_short}")
    else:  # remote with New York link
        score += 4
        reasons.append("Remote role with a New York link")

    if not listed and not pay_text:
        reasons.append("Pay not listed — check the rate before you apply")

    # Neutral posts: no day or schedule words. Tell him the days are not stated.
    has_day_info = (
        has_weekend or has_flexible or has_shift_flex
        or bool(WEEKDAY_MENTION_RE.search(hay))
    )
    if not has_day_info:
        if len(reasons) > 4:
            reasons = reasons[:4]
        # Put it near the front: the card shows the first two reasons.
        reasons.insert(1 if reasons else 0, "Days: confirm with employer")

    score = max(0, min(100, score))
    return score, reasons[:5], ""


def clean_location_key(location: str) -> str:
    """Normalize a location for dedupe: drop country names, keep city and state."""
    drop = {"us", "usa", "u.s.", "united states", "united states of america"}
    parts = [p.strip() for p in (location or "").split(",") if p.strip()]
    parts = [p for p in parts if p.lower() not in drop]
    return norm_key(" ".join(parts[:2]))


def dedupe_key(job: dict) -> str:
    return "|".join((
        norm_key(job["company"]),
        norm_key(job["title"]),
        clean_location_key(job["location"]),
    ))


def dedupe_better(new: dict, old: dict) -> bool:
    """True when `new` should replace `old` for the same dedupe key."""
    new_pay = new["pay"] is not None
    old_pay = old["pay"] is not None
    if new_pay != old_pay:
        return new_pay
    if new["score"] != old["score"]:
        return new["score"] > old["score"]
    return (new["posted_date"] or "") > (old["posted_date"] or "")


# ---------------------------------------------------------------------------
# Encrypt the output payload for docs/index.html (WebCrypto compatible)
# ---------------------------------------------------------------------------

def encrypt_payload(payload: dict, passphrase: str) -> dict:
    """Encrypt the payload with AES-GCM. Key = PBKDF2-SHA256(passphrase, salt).

    Same pieces as WebCrypto: PBKDF2-SHA256 -> AES-GCM 256 bit, 12-byte IV,
    and the 16-byte auth tag appended to the ciphertext (WebCrypto format).
    """
    salt = os.urandom(16)
    iv = os.urandom(12)
    kdf = PBKDF2HMAC(
        algorithm=hashes.SHA256(),
        length=32,
        salt=salt,
        iterations=PBKDF2_ITERATIONS,
    )
    key = kdf.derive(passphrase.encode("utf-8"))
    plaintext = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    ciphertext = AESGCM(key).encrypt(iv, plaintext, None)
    return {
        "format": ENVELOPE_FORMAT,
        "kdf": "PBKDF2-SHA256",
        "iterations": PBKDF2_ITERATIONS,
        "cipher": "AES-GCM",
        "salt": base64.b64encode(salt).decode("ascii"),
        "iv": base64.b64encode(iv).decode("ascii"),
        "ciphertext": base64.b64encode(ciphertext).decode("ascii"),
    }


# ---------------------------------------------------------------------------
# Main pipeline
# ---------------------------------------------------------------------------

def build_output(groups: list[tuple[str, list[dict] | None]], is_sample: bool, max_jobs: int) -> dict:
    source_status = []
    scored: list[dict] = []
    for label, jobs in groups:
        if jobs is None:
            source_status.append({"name": label, "status": "skipped", "raw_count": 0,
                                  "kept_count": 0, "blocked_count": 0})
            continue
        kept = 0
        blocked = 0
        for job in jobs:
            score, reasons, skip = evaluate(job)
            if score is None:
                if skip.startswith("blocked"):
                    blocked += 1
                    log.info("blocked [%s] %r at %r: %s", label, job["title"], job["company"], skip)
                else:
                    log.info("skip [%s] %r at %r: %s", label, job["title"], job["company"], skip)
                continue
            kept += 1
            scored.append({
                "title": job["title"],
                "company": job["company"],
                "pay": format_pay(job["pay_min_h"], job["pay_max_h"], job["pay_estimated"])
                       or job.get("pay_text"),
                "location": job["location"] or "New York, NY",
                "source": label,
                "apply_url": job["apply_url"],
                "posted_date": job["posted_date"],
                "match_reasons": reasons,
                "score": score,
                **({"sample": True} if is_sample else {}),
            })
        source_status.append({
            "name": label, "status": "ok",
            "raw_count": len(jobs), "kept_count": kept, "blocked_count": blocked,
        })
        log.info("%s: %d raw, %d kept, %d blocked (MLM/commission)", label, len(jobs), kept, blocked)

    # Dedupe by company + title + location.
    unique: dict[str, dict] = {}
    for job in scored:
        key = dedupe_key(job)
        if key not in unique or dedupe_better(job, unique[key]):
            unique[key] = job
    jobs = sorted(
        unique.values(),
        key=lambda j: (j["score"], j["posted_date"] or "", j["pay"] is not None),
        reverse=True,
    )[:max_jobs]

    output = {
        "generated_at": dt.datetime.now(NY_TZ).isoformat(timespec="seconds"),
        "sample": is_sample,
        "pay_floor_hourly": PAY_FLOOR_HOURLY,
        "count": len(jobs),
        "sources": source_status,
        "jobs": jobs,
    }
    return output


def write_output(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    tmp.replace(path)


def load_mock_groups() -> list[tuple[str, list[dict] | None]]:
    raw = json.loads(MOCK_FILE.read_text(encoding="utf-8"))
    groups: list[tuple[str, list[dict] | None]] = []
    for key, label, normalizer in (
        ("jsearch", "JSearch", normalize_jsearch),
        ("rusrek", "RusRek", normalize_rusrek),
        ("nyc_jobs", "NYC Jobs", normalize_nyc_jobs),
    ):
        items = [item for item in raw.get(key, []) if isinstance(item, dict)]
        if key == "nyc_jobs":
            kept_items = []
            for item in items:
                reason = nyc_reject_reason(item)
                if reason:
                    log.info("nyc jobs filter: skip %r at %r: %s",
                             item.get("business_title"), item.get("agency"), reason)
                else:
                    kept_items.append(item)
            items = kept_items
        groups.append((label, [dict(normalizer(item), sample=True) for item in items]))
    return groups


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Fetch, score, and encrypt JobRadar job matches.")
    parser.add_argument("--mock", action="store_true",
                        help="Use fixtures/mock_jobs.json instead of live APIs (writes sample data).")
    parser.add_argument("--out", default=str(DOCS_FILE), help="Output JSON path (default: docs/jobs.json).")
    parser.add_argument("--max", type=int, default=MAX_JOBS, help="Max jobs to keep (default: 20).")
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    load_dotenv()
    out_path = Path(args.out)
    passphrase = os.environ.get(PASSPHRASE_ENV, "").strip()

    if args.mock:
        if not passphrase:
            passphrase = MOCK_PASSPHRASE
            log.warning("Mock mode: using the local mock passphrase %r. Set %s to use your own.",
                        MOCK_PASSPHRASE, PASSPHRASE_ENV)
        groups = load_mock_groups()
        is_sample = True
    else:
        if not passphrase:
            log.error("%s is not set. Add it to the environment or .env. "
                      "docs/jobs.json was not changed.", PASSPHRASE_ENV)
            return 1
        is_sample = False
        groups = [
            ("JSearch", fetch_jsearch()),
            ("NYC Jobs", fetch_nyc_jobs()),
            ("RusRek", fetch_rusrek()),
        ]
        if all(jobs is None for _, jobs in groups):
            log.error("No source could run. Set RAPIDAPI_KEY in env or .env. "
                      "docs/jobs.json was not changed.")
            return 1

    payload = build_output(groups, is_sample=is_sample, max_jobs=args.max)
    envelope = encrypt_payload(payload, passphrase)
    write_output(out_path, envelope)
    log.info("Wrote %d jobs (encrypted) to %s%s", payload["count"], out_path,
             " (SAMPLE DATA)" if is_sample else "")
    return 0


if __name__ == "__main__":
    sys.exit(main())

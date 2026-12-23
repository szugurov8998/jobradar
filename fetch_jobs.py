#!/usr/bin/env python3
"""JobRadar: fetch, filter, score, encrypt, and save NYC student-friendly jobs.

Run:
    python fetch_jobs.py          # live fetch (JSearch + The Muse), asks for JOBRADAR_PASSPHRASE
    python fetch_jobs.py --mock   # use fixtures/mock_jobs.json (sample data)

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
from html import unescape
from pathlib import Path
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
MUSE_PAGES = (0, 1)
MUSE_LOCATION = "New York"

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

# Listings with these words are never a fit.
EXCLUDE_PHRASES = [
    "commission only", "commission-only", "100% commission", "only commission",
    "unpaid", "volunteer", "no pay", "equity only", "for credit",
]
SENIOR_TITLE_RE = re.compile(
    r"\b(senior|sr\.?|director|principal|vice president|vp|chief|head of|owner|cdl)\b",
    re.I,
)
WEEKEND_RE = re.compile(
    r"\b(weekend|weekends|saturday|sundays?|sat/sun|sat\.?\s*[-–/]\s*sun\.?)\b", re.I
)
WEEKDAY_ONLY_RE = re.compile(
    r"\b(mon(?:day)?)\s*(?:-|–|—|to|through)\s*(fri(?:day)?)\b|\bm\s*[-/]\s*f\b", re.I
)
NO_EXPERIENCE_RE = re.compile(
    r"\b(no experience|no prior experience|will train|training provided|no experience needed|no experience required)\b",
    re.I,
)
HOURLY_RANGE_RE = re.compile(
    r"\$\s?(\d{1,2}(?:\.\d{1,2})?)\s*(?:-|–|—|to)\s*\$\s?(\d{1,2}(?:\.\d{1,2})?)\s*(?:/|per\s*)?\s*(?:hr|hour)\b",
    re.I,
)
HOURLY_SINGLE_RE = re.compile(
    r"\$\s?(\d{1,2}(?:\.\d{1,2})?)\s*(?:/|per\s*)\s*(?:hr|hour)\b", re.I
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
    return re.sub(r"[^a-z0-9]+", "", (text or "").lower())


def parse_date(value) -> str | None:
    """Return YYYY-MM-DD from an ISO string or a unix timestamp."""
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)):
        try:
            return dt.datetime.fromtimestamp(value, dt.timezone.utc).date().isoformat()
        except (OverflowError, OSError, ValueError):
            return None
    m = re.match(r"(\d{4}-\d{2}-\d{2})", str(value).strip())
    return m.group(1) if m else None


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


def normalize_muse(raw: dict) -> dict:
    company = ((raw.get("company") or {}).get("name") or "").strip()
    all_locations = [loc.get("name") for loc in raw.get("locations") or [] if loc.get("name")]
    location = next(
        (loc for loc in all_locations if any(k in loc.lower() for k in NYC_AREAS)),
        all_locations[0] if all_locations else "",
    )
    text = clean_html(raw.get("contents") or "")
    hay = f"{text} {' '.join(all_locations)}"
    min_h, max_h = extract_pay_from_text(text)
    refs = raw.get("refs") or {}
    levels = " ".join(raw.get("levels") or [])
    return _base_job(
        title=str(raw.get("name") or "").strip(),
        company=company,
        location=location,
        source="themuse",
        apply_url=str(refs.get("landing_page") or "").strip(),
        posted_date=parse_date(raw.get("publication_date")),
        pay_min_h=min_h,
        pay_max_h=max_h,
        text=hay,
        employment=levels,
    )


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
                "https://jsearch.p.rapidapi.com/search",
                headers=headers,
                params={
                    "query": query, "page": "1", "num_pages": "1",
                    "date_posted": "week", "country": "us",
                },
                timeout=REQUEST_TIMEOUT,
            )
            resp.raise_for_status()
            data = resp.json().get("data") or []
            ok += 1
            jobs.extend(normalize_jsearch(item) for item in data)
            log.info("jsearch: %d raw jobs for %r", len(data), query)
        except Exception as exc:  # noqa: BLE001 - keep other sources working
            log.warning("jsearch: query %r failed: %s", query, exc)
    return jobs if ok else None


def fetch_muse() -> list[dict] | None:
    key = os.environ.get("THEMUSE_KEY", "").strip()
    if not key:
        log.warning("themuse: THEMUSE_KEY not set - source skipped")
        return None
    jobs: list[dict] = []
    ok = 0
    for page in MUSE_PAGES:
        try:
            resp = requests.get(
                "https://www.themuse.com/api/public/jobs",
                params={"api_key": key, "page": page, "location": MUSE_LOCATION},
                timeout=REQUEST_TIMEOUT,
            )
            resp.raise_for_status()
            data = resp.json().get("results") or []
            ok += 1
            jobs.extend(normalize_muse(item) for item in data)
            log.info("themuse: %d raw jobs on page %d", len(data), page)
        except Exception as exc:  # noqa: BLE001
            log.warning("themuse: page %d failed: %s", page, exc)
    return jobs if ok else None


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


def evaluate(job: dict) -> tuple[int | None, list[str], str]:
    """Return (score, reasons, skip_reason). score is None when the job is skipped."""
    title = job["title"]
    company = job["company"]
    url = job["apply_url"]
    text = job["text"] or ""
    employment = (job["employment"] or "").lower()
    hay = f"{title} {text}".lower()
    title_l = title.lower()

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

    has_part_time = ("part-time" in hay or "part time" in hay or "parttime" in hay
                     or "part" in employment)
    has_weekend = bool(WEEKEND_RE.search(hay))
    has_flexible = "flexible" in hay
    has_student = "student" in hay
    has_no_exp = bool(NO_EXPERIENCE_RE.search(hay))
    has_entry = "entry level" in hay or "entry-level" in hay
    is_intern = bool(re.search(r"\bintern(ship)?\b", title_l))
    weekday_only = bool(WEEKDAY_ONLY_RE.search(hay))
    full_time = "full" in employment and "part" not in employment

    # Full-time roles, and jobs tied to Monday-Friday, do not fit the days he can work.
    if full_time and not (has_part_time and (has_weekend or has_flexible or has_student)):
        return None, [], "full-time role"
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
    else:
        pay_str = None

    # Schedule and student fit
    if has_part_time:
        score += 10
        reasons.append("Part-time role")
    if has_weekend:
        score += 12
        reasons.append("Weekend or Saturday/Sunday shifts mentioned")
    if has_flexible:
        score += 8
        reasons.append("Flexible schedule mentioned")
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

    if not listed:
        reasons.append("Pay not listed — check the rate before you apply")

    score = max(0, min(100, score))
    return score, reasons[:4], ""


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
            source_status.append({"name": label, "status": "skipped", "raw_count": 0, "kept_count": 0})
            continue
        kept = 0
        for job in jobs:
            score, reasons, skip = evaluate(job)
            if score is None:
                log.info("skip [%s] %r at %r: %s", label, job["title"], job["company"], skip)
                continue
            kept += 1
            scored.append({
                "title": job["title"],
                "company": job["company"],
                "pay": format_pay(job["pay_min_h"], job["pay_max_h"], job["pay_estimated"]),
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
            "raw_count": len(jobs), "kept_count": kept,
        })
        log.info("%s: %d raw, %d kept", label, len(jobs), kept)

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
        ("themuse", "The Muse", normalize_muse),
    ):
        items = [dict(normalizer(item), sample=True) for item in raw.get(key, [])]
        groups.append((label, items))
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
            ("The Muse", fetch_muse()),
        ]
        if all(jobs is None for _, jobs in groups):
            log.error("No source could run. Set RAPIDAPI_KEY and/or THEMUSE_KEY in env or .env. "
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

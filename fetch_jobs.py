#!/usr/bin/env python3
"""JobRadar: fetch, filter, score, encrypt, and save NYC student-friendly jobs.

Run:
    python fetch_jobs.py          # live fetch (JSearch + rusrek.com), asks for JOBRADAR_PASSPHRASE
    python fetch_jobs.py --mock   # use fixtures/mock_jobs.json (sample data)

Sources:
    JSearch (RapidAPI, /search-v2)   needs RAPIDAPI_KEY
    NYC Jobs (NYC Open Data, Socrata) no key, part-time postings
    rusrek.com (public HTML pages)   no key, read gently with a browser user agent
    Carrier and broker career sites (Workday, Greenhouse, Lever, SmartRecruiters)
                                     no key, public JSON feeds in jobradar_careers.py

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
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import requests
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC

from jobradar_careers import (
    CARRIER_MAX_JOBS_PER_COMPANY,
    CARRIER_SOURCES,
    LOCAL_ONLY_SKIP_MESSAGE,
    fetch_carrier_groups,
    get_source_meta,
    local_only_skipped,
    normalize_carrier_item,
)
from jobradar_common import (
    DOCS_FILE,
    ENVELOPE_FORMAT,
    MAX_JOBS,
    MOCK_FILE,
    MOCK_PASSPHRASE,
    NY_TZ,
    PASSPHRASE_ENV,
    PAY_FLOOR_ANNUAL,
    PAY_FLOOR_HOURLY,
    PBKDF2_ITERATIONS,
    REQUEST_TIMEOUT,
    format_pay,
    load_dotenv,
    log,
    norm_key,
)
from jobradar_sources import (
    fetch_jsearch,
    fetch_nyc_jobs,
    fetch_rusrek,
    normalize_jsearch,
    normalize_nyc_jobs,
    normalize_rusrek,
    nyc_reject_reason,
)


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
# Insurance tag: TITLE only. Description text never tags a job.
INSURANCE_TITLE_RE = re.compile(
    r"\b(?:insurance|underwriting|underwriter|adjuster|actuarial|claims?|policyholders?|policies|policy)\b",
    re.I,
)
# Common non-insurance uses of these words in a title (benefits, store rules).
INSURANCE_OFF_TOPIC_RE = re.compile(
    r"\b(?:health|dental|vision|medical|pet)\s+insurance\b(?!\s+(?:agency|company|carrier|broker|agent|firm))"
    r"|\binsurance\s+(?:benefits?|coverage)\b"
    r"|\b(?:company|store|shop|privacy|return|refund|safety|attendance|sick|leave)\s+polic(?:y|ies)\b"
    r"|\bpolic(?:y|ies)\s+and\s+procedures\b"
    r"|\b(?:follow|following|adhere\s+to|comply\s+with)\b[^.]{0,40}\bpolic(?:y|ies)\b",
    re.I,
)
INSURANCE_SENIOR_TITLE_RE = re.compile(r"\b(?:senior|sr\.?|lead|manager|director|head\s+of)\b", re.I)
# Entry-level filter: title must match a keep word and must not match a drop word.
ROLE_KEEP_TITLE_RE = re.compile(
    r"\b(?:interns?|internship|co-?op|summer\s+analyst|trainee|apprentice|assistant|"
    r"associate|clerk|aide|coordinator|representative|rep|technician|junior)\b",
    re.I,
)
ROLE_DROP_TITLE_RE = re.compile(
    r"\b(?:senior|sr\.?|lead|manager|director|head\s+of|principal|chief|vp|"
    r"vice\s+president|president|officer|specialist|underwriter|adjuster|attorney|"
    r"lawyer|counsel(?:or)?|physician|nurse|engineer|architect|analyst|estimator|"
    r"consultant|supervisor|administrator|examiner|inspector)\b",
    re.I,
)
INTERN_TITLE_RE = re.compile(r"\b(?:interns?|internship|co-?op|summer\s+analyst)\b", re.I)
# Senior titles that still drop even when the title says intern or co-op.
ROLE_HARD_DROP_TITLE_RE = re.compile(
    r"\b(?:senior|sr\.?|lead|director|head\s+of|principal|chief|vp|"
    r"vice\s+president|president|attorney|lawyer|counsel(?:or)?|physician|"
    r"nurse|engineer|architect)\b",
    re.I,
)
JUNIOR_ANALYST_RE = re.compile(r"\bjunior\s+analyst\b", re.I)
ROLE_EXTRA_DROP_TITLE_RE = re.compile(
    r"\b(?:warehouse|driver|babysitter|nanny|caregiver|pet|dishwasher|barista|"
    r"server|cook|cleaner|brand\s+ambassador|animal\s+care|wine|cellar|closer)\b",
    re.I,
)
CARRIER_BOOST = 15
# Career-site jobs get this reason after the Internship / Entry level reason.
CARRIER_REASON = "Carrier site"
# JSearch results from a company-targeted carrier query get this reason.
CARRIER_SEARCH_REASON = "Carrier search"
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
# ---------------------------------------------------------------------------
# Filter and score
# ---------------------------------------------------------------------------

def insurance_signal(title: str) -> str | None:
    """Return a label like 'claims role' when the TITLE says insurance work.

    Strict: description text never tags a job. Only the title counts.
    """
    t = title or ""
    if not INSURANCE_TITLE_RE.search(t):
        return None
    cleaned = INSURANCE_OFF_TOPIC_RE.sub(" ", t)
    if not INSURANCE_TITLE_RE.search(cleaned):
        return None
    labels = (
        (r"\bclaims?\b", "claims role"),
        (r"\bunderwrit(?:ing|er)\b", "underwriting role"),
        (r"\badjusters?\b", "adjuster role"),
        (r"\bactuarial\b", "actuarial role"),
        (r"\bpolic(?:y|ies|yholders?)\b", "policy role"),
    )
    for pattern, label in labels:
        if re.search(pattern, t, re.I):
            return label
    return "insurance role"


def role_title_kind(title: str) -> str | None:
    """Return 'Internship' or 'Entry level' when the title fits; None to drop."""
    t = title or ""
    intern_like = bool(INTERN_TITLE_RE.search(t))
    has_intern_student = bool(re.search(r"\b(?:interns?|internship|student)\b", t, re.I))
    # Drop titles: senior/professional roles. "junior analyst" is allowed.
    # Intern, co-op, and summer analyst titles keep soft role words such as
    # analyst, specialist, or manager, but still drop true senior titles.
    drop_check = JUNIOR_ANALYST_RE.sub(" ", t)
    if intern_like:
        if ROLE_HARD_DROP_TITLE_RE.search(drop_check):
            return None
    elif ROLE_DROP_TITLE_RE.search(drop_check):
        return None
    # Drop side-job words unless the title also says intern or student.
    if ROLE_EXTRA_DROP_TITLE_RE.search(t) and not has_intern_student:
        return None
    if not ROLE_KEEP_TITLE_RE.search(t):
        return None
    if intern_like:
        return "Internship"
    return "Entry level"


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
    insurance = insurance_signal(title)
    insurance_post = insurance is not None
    role_kind = role_title_kind(title)
    is_carrier = str(job.get("source") or "") == "carrier"
    is_carrier_search = bool(job.get("carrier_search")) and not is_carrier

    # Hard blocklist: MLM and commission spam. Drop before scoring.
    if BLOCKED_COMPANY_RE.search(company) or BLOCKED_PHRASE_RE.search(f"{title} {text}"):
        return None, [], "blocked MLM/commission post"

    if not title or not company or not url:
        return None, [], "missing title, company, or link"

    for phrase in EXCLUDE_PHRASES:
        if phrase in hay:
            return None, [], f"excluded phrase: {phrase}"

    if SENIOR_TITLE_RE.search(title_l) or (
        insurance_post and INSURANCE_SENIOR_TITLE_RE.search(title_l)
    ):
        return None, [], "senior or non-student title"

    # Entry-level / internship filter: applies to every source.
    if role_kind is None:
        return None, [], "not an internship or entry-level title"

    kind, loc_short = classify_location(job["location"], text)
    if kind is None:
        return None, [], "not in the NYC commute area"

    listed = job.get("pay_min_h") is not None or job.get("pay_max_h") is not None
    low = min(v for v in (job.get("pay_min_h"), job.get("pay_max_h")) if v is not None) if listed else None
    pay_period = str(job.get("pay_period") or "").lower()
    # Annual pay gets its own $38,000 floor. The $18/hr floor applies only to
    # hourly pay, and insurance jobs keep the hourly floor when pay is hourly.
    annual_vals = [v for v in (job.get("pay_annual_min"), job.get("pay_annual_max")) if v is not None]
    if not annual_vals and listed and pay_period in ("year", "annual", "yearly"):
        annual_vals = [low * 2080.0]
    if annual_vals and min(annual_vals) < PAY_FLOOR_ANNUAL:
        return None, [], f"annual pay below ${PAY_FLOOR_ANNUAL:,.0f} floor"
    if listed and not annual_vals and low < PAY_FLOOR_HOURLY:
        hourly_floor_applies = not insurance_post or pay_period in ("", "hour", "hourly")
        if hourly_floor_applies:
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

    # Insurance and career-site roles are often full-time: skip the part-time
    # and day checks. Title, location, senior, pay, and spam rules still apply.
    if not insurance_post and not is_carrier:
        # Hard day conflicts: full-time only, open availability, and schedules
        # that exclude his days (Monday-Friday, m-f, Tuesday-Saturday, similar).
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

    # The first reason tells him why the title fits: Internship or Entry level.
    reasons.append(role_kind)
    if is_intern:
        score += 5

    # Company-targeted JSearch results keep source "JSearch" and get a marker.
    if is_carrier_search:
        reasons.append(CARRIER_SEARCH_REASON)

    # Career-site jobs get a small boost so carriers rank above aggregator hits.
    if is_carrier:
        score += CARRIER_BOOST
        reasons.append(CARRIER_REASON)

    # Insurance career roles get a big boost and the next match reason.
    if insurance_post:
        score += 25
        reasons.append(f"Insurance: {insurance}")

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

    # Neutral non-insurance posts: no day or schedule words. Tell him the days
    # are not stated. Insurance roles skip the day checks, so they get no note.
    has_day_info = (
        has_weekend or has_flexible or has_shift_flex
        or bool(WEEKDAY_MENTION_RE.search(hay))
    )
    if not insurance_post and not has_day_info:
        if len(reasons) > 4:
            reasons = reasons[:4]
        # Put it near the front: the card shows the first two reasons.
        # Keep "Carrier site" / "Carrier search" as the second reason.
        keep_second = is_carrier or is_carrier_search
        insert_at = 2 if keep_second and len(reasons) >= 2 else (1 if reasons else 0)
        reasons.insert(insert_at, "Days: confirm with employer")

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
    # When a carrier site and an aggregator list the same job, keep the carrier.
    new_carrier = str(new.get("source") or "").startswith("Carrier: ")
    old_carrier = str(old.get("source") or "").startswith("Carrier: ")
    if new_carrier != old_carrier:
        return new_carrier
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
            meta = get_source_meta(label)
            log.info(
                "source: %s | status=skipped | http=%s | route=%s | raw=0 | kept=0 | blocked=0",
                label,
                meta.get("http_code") if meta.get("http_code") is not None else "n/a",
                meta.get("route") or ("mock" if is_sample else "direct"),
            )
            continue
        kept = 0
        blocked = 0
        is_carrier_group = label.startswith("Carrier: ")
        candidates: list[tuple[int, list[str], dict]] = []
        for job in jobs:
            score, reasons, skip = evaluate(job)
            if score is None:
                if skip.startswith("blocked"):
                    blocked += 1
                    log.info("blocked [%s] %r at %r: %s", label, job["title"], job["company"], skip)
                else:
                    log.info("skip [%s] %r at %r: %s", label, job["title"], job["company"], skip)
                continue
            candidates.append((score, reasons, job))
        if is_carrier_group and len(candidates) > CARRIER_MAX_JOBS_PER_COMPANY:
            candidates.sort(key=lambda item: item[0], reverse=True)
            log.info("cap [%s]: kept top %d of %d matches (max %d per company)",
                     label, CARRIER_MAX_JOBS_PER_COMPANY, len(candidates),
                     CARRIER_MAX_JOBS_PER_COMPANY)
            candidates = candidates[:CARRIER_MAX_JOBS_PER_COMPANY]
        for score, reasons, job in candidates:
            kept += 1
            tag = "insurance" if insurance_signal(job["title"]) else None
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
                **({"tag": tag} if tag else {}),
                **({"sample": True} if is_sample else {}),
            })
        source_status.append({
            "name": label, "status": "ok",
            "raw_count": len(jobs), "kept_count": kept, "blocked_count": blocked,
        })
        meta = get_source_meta(label)
        log.info(
            "source: %s | status=ok | http=%s | route=%s | raw=%d | kept=%d | blocked=%d",
            label,
            meta.get("http_code") if meta.get("http_code") is not None else "n/a",
            meta.get("route") or ("mock" if is_sample else "direct"),
            len(jobs), kept, blocked,
        )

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


PAGE_URL = "https://szugurov8998.github.io/jobradar/"


def build_ntfy_message(jobs: list[dict]) -> str:
    """Short plain text summary of the top 5 jobs."""
    top = jobs[:5]
    lines = [f"Top {len(top)} jobs:"]
    for i, job in enumerate(top, 1):
        pay = job.get("pay") or "Pay not listed"
        lines.append(
            f"{i}. [{job.get('score', 0)}] {job.get('title', '')} - "
            f"{job.get('company', '')} - {job.get('location', '')} - {pay}"
        )
    return "\n".join(lines)


def send_ntfy(payload: dict, dry_run: bool = False) -> None:
    """POST the top 5 jobs to ntfy.sh. Never raises; logs and returns."""
    jobs = payload.get("jobs") or []
    title = f"JobRadar: {payload.get('count', len(jobs))} new jobs"
    message = build_ntfy_message(jobs)
    headers = {"Title": title, "Click": PAGE_URL}
    if dry_run:
        log.info("ntfy dry run (no POST):")
        log.info("  Title: %s", title)
        log.info("  Click: %s", PAGE_URL)
        for line in message.splitlines():
            log.info("  %s", line)
        print(f"--- ntfy dry run ---\nTitle: {title}\nClick: {PAGE_URL}\n{message}")
        return
    topic = os.environ.get("NTFY_TOPIC", "").strip()
    if not topic:
        log.warning("ntfy: NTFY_TOPIC not set - push skipped")
        return
    try:
        resp = requests.post(
            f"https://ntfy.sh/{topic}",
            data=message.encode("utf-8"),
            headers=headers,
            timeout=REQUEST_TIMEOUT,
        )
        resp.raise_for_status()
        log.info("ntfy: sent push to topic %s", topic)
    except Exception as exc:  # noqa: BLE001 - never fail the run
        log.warning("ntfy: push failed: %s", exc)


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

    # Carrier and broker career sites. Each source is its own group, so the
    # label shows as "Carrier: <company>" and the 10-per-company cap applies.
    carrier_raw = raw.get("carriers") or {}
    for source in CARRIER_SOURCES:
        label = f"Carrier: {source['company']}"
        if local_only_skipped(source):
            log.warning("%s: %s", label, LOCAL_ONLY_SKIP_MESSAGE)
            groups.append((label, None))
            continue
        if source["key"] not in carrier_raw:
            groups.append((label, []))
            continue
        items = carrier_raw.get(source["key"])
        if items is None:
            # A null fixture entry simulates a failed source.
            groups.append((label, None))
            continue
        normalized = [
            dict(normalize_carrier_item(source, item), sample=True)
            for item in items if isinstance(item, dict)
        ]
        groups.append((label, normalized))
    return groups


LIVE_WORKERS = 10


def fetch_live_groups() -> list[tuple[str, list[dict] | None]]:
    """Run every live source. Normal sources run in parallel; carriers use fetch_carrier_groups."""
    base_tasks: list[tuple[str, Callable[[], list[dict] | None]]] = [
        ("JSearch", fetch_jsearch),
        ("NYC Jobs", fetch_nyc_jobs),
        ("RusRek", fetch_rusrek),
    ]

    def run(task: tuple[str, Callable[[], list[dict] | None]]):
        label, fn = task
        try:
            return label, fn()
        except Exception as exc:  # noqa: BLE001 - one bad source must not stop the run
            log.warning("%s: source failed: %s - skipped", label, exc)
            return label, None

    def run_carriers() -> list[tuple[str, list[dict] | None]]:
        try:
            return fetch_carrier_groups()
        except Exception as exc:  # noqa: BLE001 - keep the other sources running
            log.warning("carrier sources failed: %s - all skipped", exc)
            return [(f"Carrier: {src['company']}", None) for src in CARRIER_SOURCES]

    with ThreadPoolExecutor(max_workers=len(base_tasks) + 1) as ex:
        carrier_future = ex.submit(run_carriers)
        base_results = list(ex.map(run, base_tasks))
        carrier_groups = carrier_future.result()
    return base_results + carrier_groups


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Fetch, score, and encrypt JobRadar job matches.")
    parser.add_argument("--mock", action="store_true",
                        help="Use fixtures/mock_jobs.json instead of live APIs (writes sample data).")
    parser.add_argument("--out", default=str(DOCS_FILE), help="Output JSON path (default: docs/jobs.json).")
    parser.add_argument("--max", type=int, default=MAX_JOBS, help="Max jobs to keep (default: 20).")
    parser.add_argument("--dry-run-push", action="store_true",
                        help="Print the ntfy message and do not POST it.")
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
        groups = fetch_live_groups()
        if all(jobs is None for _, jobs in groups):
            log.error("No source could run. Set RAPIDAPI_KEY in env or .env. "
                      "docs/jobs.json was not changed.")
            return 1

    payload = build_output(groups, is_sample=is_sample, max_jobs=args.max)
    envelope = encrypt_payload(payload, passphrase)
    write_output(out_path, envelope)
    log.info("Wrote %d jobs (encrypted) to %s%s", payload["count"], out_path,
             " (SAMPLE DATA)" if is_sample else "")
    if args.dry_run_push:
        send_ntfy(payload, dry_run=True)
    elif not is_sample:
        send_ntfy(payload, dry_run=False)
    return 0


if __name__ == "__main__":
    sys.exit(main())

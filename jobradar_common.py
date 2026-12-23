#!/usr/bin/env python3
"""JobRadar shared helpers: paths, text and pay parsing, and the log object."""

from __future__ import annotations

import datetime as dt
import logging
import os
import re
from html import unescape
from pathlib import Path
from zoneinfo import ZoneInfo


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

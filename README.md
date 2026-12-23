# JobRadar

A small private job board for Shohjahon (NYC, class of 2029). It finds part-time,
student, and entry-level insurance jobs (claims and underwriting) in New York City,
removes the junk, and publishes one clean page with pay, a match score, and an
Apply link.

```
fetch_jobs.py ──► encrypt ──► docs/jobs.json ──► GitHub Pages ──► passphrase gate ──► cards
```

- **`fetch_jobs.py`**: fetches live jobs, filters and scores them, and writes the
  encrypted `docs/jobs.json`. It also contains the passphrase gate helpers and
  supports `--mock` for a local sample run.
- **`docs/`**: the GitHub Pages site. Static HTML, CSS, and JS with no build step.
  `docs/jobs.json` is encrypted; nothing loads until the passphrase is correct.
- **`fixtures/mock_jobs.json`**: made-up listings for local tests.
- **`.github/workflows/update-jobs.yml`**: runs the script every day at 7:00 AM
  New York time, then commits the refreshed `docs/jobs.json`.

## Security model

- `docs/jobs.json` holds AES-256-GCM ciphertext. The key comes from the passphrase
  with PBKDF2-SHA256 (600,000 iterations) and a random salt.
- The passphrase is **not** stored in the repo and is **not** in the workflow. The
  script reads it from the `JOBS_PASSPHRASE` environment variable (or a local
  `JOBS_PASSPHRASE` file that is gitignored).
- The workflow has no passphrase. It writes only the encrypted file.
- The site is marked `noindex, nofollow` and uses only relative links. It is private
  in practice, not by authentication. GitHub Pages is public, so the ciphertext is
  public too. A strong passphrase is the lock.
- The Apply links show the real job URLs after unlock. That list is meant for
  Shohjahon only.

## Sources

| Source | What it gives | Notes |
| --- | --- | --- |
| JSearch (RapidAPI) | Indeed, LinkedIn, Glassdoor, ZipRecruiter and more | Daily, `date_posted=today`; up to 5 calls per run |
| RusRek | Brooklyn Russian-language service jobs | Daily; skipped on HTTP 403 or error |
| NYC Jobs | Part-time city jobs (parks, libraries, recreation) | Daily; student rows only, no high hourly pay |

### JSearch queries

Six queries are saved in `JSEARCH_QUERIES`:

1. `part time jobs New York` (moved to the top when the script runs in
   November–December; the seasonal note stays in the code)
2. `part time jobs Brooklyn`
3. `student jobs New York`
4. `claims assistant New York`
5. `underwriting assistant New York`
6. `insurance agency customer service representative New York`
7. `insurance intern New York`

Wait: there are **seven** queries in that list, not six (`part time jobs New York`,
`part time jobs Brooklyn`, `student jobs New York` plus the four insurance ones).
The script runs `JSEARCH_MAX_CALLS = 5` queries per day. That keeps the free plan
(200 calls a month, daily workflow) safe. `select_jsearch_queries(now)` rotates
one query out each day using `date.toordinal() % len(queries)`, so every query runs
on 5 of 7 days and one run makes **5 calls** (about 155 a month).

JSearch needs a free RapidAPI key in the `RAPIDAPI_KEY` repo secret. If the key is
missing, the JSearch rows are skipped and the workflow continues. RusRek and NYC
Jobs still run. The workflow exits with an error at the end so the skipped source
is visible.

### Filters

Every kept job must pass all of these:

- **NYC commute area**: New York City and nearby New Jersey towns
  (`fetch_jobs.py` has the place list). Remote-only jobs are dropped.
- **No experience trap**: titles like "experience preferred" or "2+ years" are
  dropped when the pay does not balance it out.
- **Student-friendly**: part-time, student, intern, weekend, evening, or summer
  roles pass. Full-time roles are dropped for the part-time search.
- **Days**: if a listing mentions only Mon–Fri hours and no weekend, it is dropped
  for the part-time search, unless a weekend or student signal is present.
- **Pay floor**: list pay at or above $18/hr. Hourly rates under $18 are dropped;
  annual salaries are kept.
- **Junk**: commission-only, MLM, unpaid, and senior roles are dropped.

### Insurance track

All four NYC insurance queries run through the same pipeline with these changes:

- **Insurance posts skip the part-time and day checks.** A role whose title or
  description clearly mentions insurance, claims, underwriting, adjuster, or
  policy is kept even when it is full-time or Mon–Fri. `insurance_signal(title,
  text)` detects this; generic mentions like "health insurance benefits" or
  "company policy" do not count.
- **Still dropped for insurance posts**: senior titles (senior, lead, manager,
  director, sr., head of), commission-only and MLM, unpaid, and outside the NYC
  commute area.
- **$18/hr floor**: applied only when hourly pay is listed below it. Annual
  salaries are kept, and the hourly floor is skipped when pay is annual.
- **Score boost**: +25 and a first match reason like `Insurance: claims role`,
  `Insurance: underwriting role`, `Insurance: adjuster role`, `Insurance: policy
  role`, or `Insurance: insurance role`.
- **Tag**: insurance jobs get `"tag": "insurance"` in `jobs.json`.
- Non-insurance posts keep all of the rules above.

### Source filters

- **RusRek**: only listings with a Brooklyn address, and only if the pay is
  above the floor.
- **NYC Jobs**: only student rows from the city jobs feed, and no high hourly pay.
- **JSearch**: `date_posted=today`, up to 5 queries per run as described above.

## What the script does

1. Loads the passphrase from `JOBS_PASSPHRASE` (or the local `JOBS_PASSPHRASE`
   file). With `--mock`, it uses made-up data instead and never touches the
   network.
2. Fetches JSearch, RusRek, and NYC Jobs. Each source is optional; a failure marks
   that source as skipped and the run continues.
3. Normalizes every listing to one shape, drops duplicates, and drops blocked
   companies (MLM and commission-only names in `BLOCKED_COMPANIES`).
4. Filters and scores each job, then builds the encrypted page file.
5. Writes `docs/jobs.json` (or the path given with `--output`, or `--dry-run` to
   print a summary and write nothing).

## Scoring and match reasons

Each kept job gets a score and up to 5 short `match_reasons`. Higher is better.

- **Pay**: a listed pay range and higher hourly or annual pay add points.
- **Part-time hours**: roles that mention part-time, student, flexible, or weekend
  hours add points.
- **Student-friendly**: intern, student, trainee, or no-experience wording adds
  points.
- **Close to home**: NYC and nearby areas score slightly higher.
- **Freshness**: listings posted today or yesterday score higher.
- **Insurance**: insurance, claims, underwriting, adjuster, or policy roles get a
  +25 boost and put the insurance reason first, so they sit at the top.

A job's pay, day, and experience checks can drop it before scoring. See
`evaluate()` in `fetch_jobs.py`.

## The page

- **Passphrase gate**: a small unlock screen. A wrong passphrase shows an error.
- **Search**: filters the cards as you type.
- **Chips**: a horizontal row that scrolls on phones. `Insurance` comes first and
  shows only jobs tagged insurance. Then `All`, `Manhattan`, `Brooklyn`, `Queens`,
  `Bronx`, `Staten Island`, and `New Jersey`. The chip and the search box work
  together.
- **Cards**: title, company, pay, location, a short "Why it matched" line, the
  source, an `Insurance` tag when tagged, and an Apply link that opens in a new
  tab.
- **Sample banner**: shows while `docs/jobs.json` holds sample data. The first live
  workflow run removes it.

## Setup

1. Add a repo secret `JOBS_PASSPHRASE` (the page passphrase) and `RAPIDAPI_KEY`
   (a free RapidAPI key for JSearch). Do not put secrets in code.
2. In the repo settings, open **Pages** and set the source to **GitHub Actions**.
3. Run the workflow once by hand, or push to `main`, to publish the first live
   `docs/jobs.json`.

## Local use

```bash
python fetch_jobs.py --mock        # test with made-up jobs, writes docs/jobs.json
python fetch_jobs.py --dry-run     # live fetch, print a summary, write nothing
python fetch_jobs.py               # live fetch and write docs/jobs.json
```

The live mode needs `JOBS_PASSPHRASE` (or a `JOBS_PASSPHRASE` file) and
`RAPIDAPI_KEY` (or a `RAPIDAPI_KEY` file). RusRek and NYC Jobs need no key.

## Tuning

- `JSEARCH_QUERIES` (7 queries), `JSEARCH_MAX_CALLS = 5` (queries per run)
- `MIN_HOURLY = 18.0` ($18/hr floor for hourly pay)
- `SENIOR_TITLE_RE`, `EXPERIENCE_TRAP_RE` and `JUNK_TITLE_RE` (the drop patterns)
- `COMMUTE_WORDS` (the NYC commute area list)
- `INSURANCE_RE`, `INSURANCE_OFF_TOPIC_RE` and `INSURANCE_SENIOR_TITLE_RE`
  (insurance detection and senior title check)
- `JSEARCH_COUNTRY = "us"`, `JSEARCH_DATE_POSTED = "today"`
- `NYC_JOBS_STUDENT_RE` (the NYC Jobs student-row filter)

## Things to know

- No data is stored on a server. Everything is static files on GitHub Pages.
- This is a personal tool, not a public job service.
- Jobs come from public feeds and can change at any time.

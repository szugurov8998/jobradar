# JobRadar

A private, one-page job list for **Shohjahon Zugurov** (college student, class of 2029, NYC area).
Every morning it shows a short ranked list of part-time / student-friendly jobs in New York City
that fit his profile. It is a static site with no build step and no paid tools.

## What it does

- Fetches jobs from these sources:
  - **JSearch** (RapidAPI, `/search-v2`, covers Google for Jobs postings). Needs `RAPIDAPI_KEY`.
    Each run makes **5 calls** (the free plan allows 200 calls a month). On **even New York
    dates**: **4 company-targeted carrier queries + 1 insurance query**. On **odd New York
    dates**: **3 carrier queries + 1 insurance query + `part time student jobs in New York,
    NY`**. It has **50 carrier queries** for 25 big carriers (two forms each: `<company>
    intern New York` and `<company> underwriting OR claims New York`) plus **4 rotating
    insurance queries** and one student query. The rotation is described below. Results from
    a carrier query keep source `JSearch` and get **"Carrier search"** as the second match
    reason. The old weekend student query is not in the 5-call rotation.
  - **NYC Jobs** (NYC Open Data "Jobs NYC Postings", Socrata dataset `kpav-sd4t`, official DCAS
    city job board). Read without a key. Only part-time rows are requested, and `Internal`
    postings are skipped.
  - **rusrek.com** (R.Reklama, Brooklyn Russian classifieds; work listings under
    `/mall/job_help_wanted-.../`). Read without a key.
  - **Carrier and broker career sites**: 31 public JSON feeds (Workday, Greenhouse, Lever,
    SmartRecruiters) for insurance carriers, brokers, and insurtechs with New York City roles.
    No key, no card, no paid scraping. **In cloud runs, 13 sources stay active**: 10 Greenhouse
    boards, 1 Lever board, and 2 SmartRecruiters boards. The 18 Workday sources are **local
    only**: when `GITHUB_ACTIONS=true`, the code skips them before any request and logs
    `skipped: Workday blocks cloud IPs, use local mode`. In cloud runs, the company-targeted
    JSearch queries above cover the big Workday carriers. The card shows a source label like
    **"Carrier: Travelers"**. Each company is capped at **10 kept jobs**. Every career-site
    match gets **"Carrier site"** as the second reason and a **+15** score boost. The full
    source list and refresh steps are below.
- Normalizes every listing to one shape, dedupes by company + title + location. When a carrier
  career site and JSearch list the same job (company + title + location), the carrier entry
  wins. Non-Workday carrier boards run in parallel with the other sources; Workday sources run
  one at a time in local runs only. Each source has a **12 second**
  timeout (under 15s). One failed source is logged as `skipped` and the other sources still
  save.
- Drops MLM and commission spam before scoring. Company blocklist: Vector Marketing, Cutco,
  Primerica, World Financial Group, WFG, Southwestern Advantage, American Income Life, Globe
  Life. Phrase blocklist: *uncapped commission*, *100% commission*, *base-appt*, *per
  appointment*, *be your own boss*, *1099 contractor*, *make up to $X,XXX*. The log shows how
  many posts were blocked for each source.
- Filters out jobs that do not fit: hourly pay under **$18/hr**, annual pay under **$38,000/yr**
  (the hourly floor applies only to hourly pay; annual pay is checked against the $38,000 floor),
  unpaid or commission-only posts, senior titles, full-time jobs, and jobs outside the NYC
  commute area (5 boroughs, nearby NJ, nearby NY, or remote with a New York link).
- **Internship / entry-level titles only (all sources):** a job is kept only when its **title**
  matches one of: intern, internship, co-op, summer analyst, trainee, apprentice, assistant,
  associate, clerk, aide, coordinator, representative, rep, technician, junior. "Intern"
  variants like "Intern - Claims" count. A job is dropped when its title contains: senior, sr.,
  sr, lead, manager, director, head of, principal, chief, vp, vice president, president,
  officer, specialist, underwriter, adjuster, attorney, lawyer, counselor, counsel, physician,
  nurse, engineer, architect, analyst (except "junior analyst"), estimator, consultant,
  supervisor, administrator, examiner, inspector. Also dropped: warehouse, driver, babysitter,
  nanny, caregiver, pet, dishwasher, barista, server, cook, cleaner, brand ambassador, animal
  care, wine, cellar, closer, unless the title also has intern or student. The first match reason
  is **"Internship"** or **"Entry level"**. For carrier-site jobs, the second reason is
  **"Carrier site"**. For JSearch jobs from a company-targeted carrier query, the second
  reason is **"Carrier search"** (source stays `JSearch`).
- **Insurance track (strict title tag):** a job is tagged `"tag": "insurance"` only when its
  **title** contains insurance, claims, underwriting, underwriter, adjuster, actuarial, or
  policy. Description text never tags a job. Insurance-tagged jobs get +25 score points and a
  reason like **"Insurance: claims role"** after the Internship / Entry level reason. For these
  posts the part-time, full-time, and day checks are skipped. They still drop senior titles
  (senior, sr., lead, manager, director, head of), MLM or commission-only spam, unpaid posts,
  and jobs outside the NYC commute area. Annual salaries are checked against the $38,000/yr
  floor; the $18/hr floor applies only when hourly pay is listed. Carrier-site jobs also skip
  the part-time and day checks, so summer internships at carriers stay in the list. Common
  benefit text ("health insurance benefits") and store rules ("company policy") do not tag a post.
- Filters by days he can work: **Monday, Thursday, Saturday, Sunday**. Hard reject when a post
  asks for *full-time only*, *must have open availability*, or a fixed day range that excludes
  his days (for example *Monday through Friday*, *mon-fri*, *m-f 9*, *Tuesday to Saturday*). A
  post that mentions both full-time and part-time is kept.
- Scores each job 0–100. It adds points for pay, NYC location, and words like *part-time*,
  *weekend*, *Saturday/Sunday*, *flexible*, *student*, *no experience*, *entry level*, plus
  stronger boosts for *weekend/Saturday/Sunday*, *flexible schedule*, *shift work*, *choose
  your own shifts*, *per diem*, *event staff*, *catering*, *banquet*, *brand ambassador*,
  *student worker*, *tutor*. Russian posts count too: *выходные*, *гибкий график*, *студент*,
  *без опыта*, *подработка*. Posts with no day or schedule words stay in the list and get the
  reason **"Days: confirm with employer"**.
- Keeps the top **20** matches, sorted by score, then by newest date.
- **Encrypts** the result with AES-GCM and writes only the locked file to `docs/jobs.json`.
  Plain job data is never written to `docs/` and never committed.

Days he can work: **Monday, Thursday, Saturday, Sunday**. A post that clearly conflicts is
skipped. Neutral posts with no day words stay, with the reason "Days: confirm with employer".

The page has a passphrase gate, a search box, and a row of chips:
**Insurance, All, Manhattan, Brooklyn, Queens, Bronx, Staten Island, New Jersey**. The
**Insurance** chip shows only jobs tagged `insurance`. Chips and search work together.

### Notes on rusrek.com

- No key, no login, no cookies. The script reads two category pages (page 1 and 2), then up to
  12 listing pages, with a 0.8 second pause between requests and a normal browser user agent.
- Listing pages carry a schema.org `JobPosting` block (title, text, date, city). The parser falls
  back to plain HTML, and the whole source sits behind try/except so it never blocks JSearch.
- rusrek.com is behind Cloudflare. From cloud machines it often answers **403** (this includes
  GitHub Actions runners and other servers). When that happens the log shows
  `rusrek: list page ... returned HTTP 403 ... - skipped`, the source is marked `skipped` in
  `docs/jobs.json`, and the JSearch results still save normally.
- rusrek posts often have no company name. Those show as **"RusRek poster"**.

### Carrier and broker career sites

Each source below was checked with one small request in December 2026. Counts show the jobs the
endpoint returned for that test (Workday: matches for `searchText "intern New York"`, except
Selective which uses `"New York"`; other ATS: jobs on the public board). Kept counts after the
filters are lower and change daily, and one request reads at most 20 results per company.

**Workday is local only.** Workday blocks datacenter IPs: GitHub Actions run #7 got HTTP 429
for all 18 Workday sources on all 3 attempts, and both free proxies failed. So every Workday
source has `local_only: True`. When `GITHUB_ACTIONS=true`, the fetch skips it before any
request, logs `skipped: Workday blocks cloud IPs, use local mode`, and the source line shows
`status=skipped | route=local`. Greenhouse, Lever, and SmartRecruiters are not marked and stay
active in cloud runs (13 sources). The retry, header, and proxy steps below run only in local
mode (home IP).

**Local-mode Workday handling:**
- Workday sources run one at a time, **1.5 seconds apart**. Other boards (Greenhouse, Lever,
  SmartRecruiters) still run in parallel.
- Each Workday source gets up to **3 attempts**. A 403, 429, or 5xx reply waits **2 seconds**
  before attempt 2 and **5 seconds** before attempt 3.
- Workday requests send a Mac Chrome user agent, `Accept: application/json`,
  `Accept-Language: en-US,en;q=0.9`, and `Origin` / `Referer` for
  `https://{tenant}.wd{n}.myworkdayjobs.com/{site}`.
- If all 3 attempts still fail with 403/429/5xx, one free public proxy attempt is made
  (`api.allorigins.win/raw?url=...`, then `r.jina.ai/...`) with the Workday URL encoded. No
  key, no card, no paid proxy. The Workday search endpoint needs a POST, so these GET proxies
  usually fail (tested: allorigins returned 522 or a page with no JSON, r.jina.ai got HTTP 400
  from Workday). A failed proxy does not retry; the source is skipped and the direct HTTP code
  is logged.
- The workflow log has one line per source:
  `source: Carrier: Travelers | status=ok | http=200 | route=direct | raw=20 | kept=1 | blocked=0`.
  `route` is `direct` or `proxy` (and the proxy name when it works). Skipped sources show
  `status=skipped` with the HTTP code.

| Company | ATS | Endpoint | Test count |
| --- | --- | --- | --- |
| Travelers | Workday | `travelers.wd5.myworkdayjobs.com` / `travelers` / `External` | 26 |
| The Hartford | Workday | `thehartford.wd5.myworkdayjobs.com` / `thehartford` / `Careers_External` | 12 |
| MassMutual | Workday | `massmutual.wd1.myworkdayjobs.com` / `massmutual` / `MMCareers` | 6 |
| AIG | Workday | `aig.wd1.myworkdayjobs.com` / `aig` / `aig` | 60 |
| TransRe | Workday | `transre.wd1.myworkdayjobs.com` / `transre` / `Transrecareers` | 2 |
| Starr Companies | Workday | `starrcompanies.wd1.myworkdayjobs.com` / `starrcompanies` / `careers` | 57 |
| Guardian Life | Workday | `guardianlife.wd5.myworkdayjobs.com` / `guardianlife` / `Guardian-Life-Careers` | 65 |
| Nationwide | Workday | `nationwide.wd1.myworkdayjobs.com` / `nationwide` / `Nationwide_Career` | 7 |
| CNA | Workday | `cna.wd1.myworkdayjobs.com` / `cna` / `CNA_Careers` | 56 |
| Arch Insurance | Workday | `archgroup.wd1.myworkdayjobs.com` / `archgroup` / `Careers` | 14 |
| Everest | Workday | `everestre.wd5.myworkdayjobs.com` / `everestre` / `careers` | 6 |
| Marsh McLennan | Workday | `mmc.wd1.myworkdayjobs.com` / `mmc` / `MMC` | 80 |
| Prudential | Workday | `pru.wd5.myworkdayjobs.com` / `pru` / `Careers` | 9 |
| PURE Insurance | Workday | `pureinsurance.wd5.myworkdayjobs.com` / `pureinsurance` / `PURE` | 6 |
| Markel | Workday | `markelcorp.wd5.myworkdayjobs.com` / `markelcorp` / `GlobalCareers` | 13 |
| B&B Insurance | Workday | `bbinsurance.wd1.myworkdayjobs.com` / `bbinsurance` / `Careers` | 8 |
| Kemper | Workday | `kemper.wd5.myworkdayjobs.com` / `kemper` / `Kemper_Careers` | 2 |
| Selective Insurance | Workday | `selective.wd504.myworkdayjobs.com` / `selective` / `Selective_Insurance_Careers` | 2 |
| Insurify | Greenhouse | token `insurify` | 16 |
| Coalition | Greenhouse | token `coalition` | 33 |
| Jencap | Greenhouse | token `jencapinc` | 5 |
| Authentic | Greenhouse | token `authenticinsurance` | 15 |
| EPIC Brokers | Greenhouse | token `edgewoodpartnersinsurancecenter` | 25 |
| WithCoverage | Greenhouse | token `withcoverage` | 35 |
| Honeycomb Insurance | Greenhouse | token `honeycombinsurance` | 12 |
| Integrated Specialty Coverages | Greenhouse | token `isccareers` | 28 |
| Sureify | Greenhouse | token `sureify` | 8 |
| Pie Insurance | Greenhouse | token `pieinsurance` | 21 |
| Sure | Lever | token `sure` | 1 |
| Arthur J. Gallagher | SmartRecruiters | company `arthurjgallagherco` | 1 |
| Farmers Insurance | SmartRecruiters | company `FarmersInsurance15` | 10 |

Skipped sources (checked, but no usable free public JSON feed):

| Company | Reason |
| --- | --- |
| Chubb | Oracle Recruiting Cloud (`careers.chubb.com`), not a supported public JSON ATS |
| Liberty Mutual | iCIMS / Eightfold |
| MetLife | Avature |
| New York Life | SAP SuccessFactors |
| Zurich Insurance | SAP SuccessFactors |
| Allianz | SAP SuccessFactors |
| Swiss Re | SAP SuccessFactors |
| Erie Insurance | SAP SuccessFactors |
| Munich Re | Phenom/Radancy site (`careers.munichre.com`) |
| The Hanover | Dayforce |
| W.R. Berkley | iCIMS |
| Aon | iCIMS |
| WTW | Oracle Recruiting Cloud; SmartRecruiters board `WTW` has 0 postings |
| Beazley | iCIMS |
| AmTrust | LinkedIn job search only, no public JSON ATS |
| Hiscox | Workday endpoint exists, but returned HTTP 429 during the verification test |
| QBE | Workday endpoint exists, but returned HTTP 429 during the verification test |
| Chubb Fire & Security | Workday tenant `chubbfiresecurity.wd3` is a separate company, not Chubb Ltd |

#### How to refresh the carrier source list

1. Open the company's careers page and follow its "Search jobs" link. The address shows the
   ATS host, tenant, and site (Workday), or the board token (Greenhouse, Lever, SmartRecruiters).
2. Check the endpoint with one small request. It must return HTTP 200 and JSON with that
   company's jobs. Do not guess tenants.

   ```bash
   # Workday (POST)
   curl -sS -X POST 'https://travelers.wd5.myworkdayjobs.com/wday/cxs/travelers/External/jobs' \
     -H 'Content-Type: application/json' \
     -d '{"appliedFacets":{},"limit":20,"offset":0,"searchText":"intern New York"}' | head -c 400

   # Greenhouse, Lever, SmartRecruiters (GET)
   curl -sS 'https://boards-api.greenhouse.io/v1/boards/withcoverage/jobs' | head -c 400
   curl -sS 'https://api.lever.co/v0/postings/sure?mode=json' | head -c 400
   curl -sS 'https://api.smartrecruiters.com/v1/companies/FarmersInsurance15/postings' | head -c 400
   ```

3. Add or remove an entry in `CARRIER_SOURCES` in `jobradar_careers.py`. Each entry needs a
   unique `key`, the real `company` name (it becomes `Carrier: <company>`), and the ATS fields
   (`host`, `tenant`, `site` for Workday; `token` for Greenhouse/Lever; `company_id` for
   SmartRecruiters). Workday uses `searchText "intern New York"` by default; set `search_text`
   on a source to change it. Keep the list at roughly 25 to 35 working sources.
4. Add the same key under `carriers` in `fixtures/mock_jobs.json` with one sample row in that
   ATS's raw shape, or `[]` for no sample rows. A `null` entry simulates a failed source.
5. Run `python fetch_jobs.py --mock --out /tmp/mock_out.json` and check the source list in the
   log or the decrypted output. If a source fails in a live run, it is logged as `skipped` and
   the other sources still save.

### JSearch rotation (cloud carrier coverage)

Each daily run uses 5 JSearch calls. The New York calendar date picks the mix:

- **Even date:** **4 carrier queries + 1 insurance query**.
- **Odd date:** **3 carrier queries + 1 insurance query + `part time student jobs in New
  York, NY`**. The student query is the fifth call and does not move the carrier cursor.

Details:

- **Carrier names (25):** Travelers, Chubb, The Hartford, AIG, MetLife, New York Life,
  Prudential, MassMutual, Guardian, Zurich, Allianz, Nationwide, CNA, Markel, Everest,
  W.R. Berkley, Arch, Starr, Munich Re, Swiss Re, Hiscox, Marsh, Aon, WTW, Gallagher.
- **Carrier query forms (50):** first all 25 `<company> intern New York` queries, then all 25
  `<company> underwriting OR claims New York` queries. The cursor moves by the number of
  carrier calls used (**4** on even dates, **3** on odd dates) and wraps at the end. Every
  carrier query runs in order with no gaps; all 50 finish in about **14 days** at one run a
  day, then the cycle repeats.
- **Insurance query (4, one per run):** claims assistant New York; underwriting assistant New
  York; insurance agency customer service representative New York; insurance intern New York.
- **Marking:** JSearch jobs from a carrier query keep `"source": "JSearch"` and get
  **"Carrier search"** as the second match reason. Generic JSearch jobs, including the
  student query, do not get this reason. The site keeps older postings until they fall out of
  the top 20.
- Rotation is picked by the New York date, so the order is stable for the day. To see the
  next queries, call `select_jsearch_queries()` in `jobradar_sources.py`.

### Notes on NYC Jobs

- No key, no card. The script calls `https://data.cityofnewyork.us/resource/kpav-sd4t.json`
  with `$limit=1000` and `$where=full_time_part_time_indicator='P'`.
- `posting_type` values of `Internal` are skipped. `External` rows are kept.
- Only student-style rows are kept: `career_level` is "Student", or the title has
  *college aide*, *student*, *intern*, *trainee*, *clerk*, *aide*, or *assistant*, or
  `civil_service_title` contains "COLLEGE AIDE".
- Professional titles are dropped when the title or civil service title contains: physician,
  nurse, attorney, lawyer, director, supervisor, manager, commissioner, engineer, architect,
  psychologist, therapist, prosecutor, administrator, officer, inspector, examiner.
- Hourly rows whose hourly rate starts above **$40/hr** are dropped. Rows with an annual or
  other non-hourly salary are kept only when they pass the student check above.
- The dataset has **no apply URL field**. When a row has no real link field, the card links to
  the NYC jobs search page: `https://www.nyc.gov/employment`.
- Hourly rows use `salary_range_from` / `salary_range_to` and the $18/hr floor applies. Rows
  with an annual or other salary pass the student check and the salary is shown as listed.
- The borough is read from `work_location` text (Manhattan, Brooklyn, Queens, Bronx, Staten
  Island). If no borough is named, the location is **New York, NY**; the script does not guess.
- The whole source sits behind try/except so it never blocks JSearch.

## Files

| File | Purpose |
| --- | --- |
| `fetch_jobs.py` | Filter, score, encrypt, and write `docs/jobs.json`; CLI entry point |
| `jobradar_common.py` | Shared constants, text and pay helpers, and the log object |
| `jobradar_sources.py` | Source settings, normalizers, parsers, and live fetchers (JSearch, NYC Jobs, rusrek) |
| `jobradar_careers.py` | Carrier/broker source list and fetchers (Workday, Greenhouse, Lever, SmartRecruiters) |
| `fixtures/mock_jobs.json` | Invented test listings in each source's raw shape (test only) |
| `docs/index.html`, `docs/app.js`, `docs/styles.css`, `docs/icon.svg` | The static mobile page and passphrase gate |
| `docs/jobs.json` | Encrypted output (currently sample data, marked `"sample": true` inside) |
| `.github/workflows/fetch.yml` | Daily run at 7:00 AM New York time + manual run |
| `requirements.txt` | `requests` and `cryptography` |
| `.env.example` | Copy to `.env` for local runs (`.env` is gitignored) |

## The passphrase lock

- `fetch_jobs.py` takes the passphrase from the `JOBRADAR_PASSPHRASE` env var (repo secret in
  GitHub). It derives a key with **PBKDF2-SHA256** (250,000 iterations) from the passphrase and
  a random 16-byte salt. It encrypts the job list with **AES-GCM** (256-bit) and a random 12-byte
  IV. Salt, IV, iteration count, and ciphertext go in `docs/jobs.json`.
- `docs/index.html` asks for the passphrase, derives the same key in the browser with WebCrypto,
  decrypts `docs/jobs.json`, and shows the cards. A wrong passphrase shows
  **"Wrong passphrase. Check it and try again."** No CDN is used, and the page works offline
  after it loads (WebCrypto needs `https://` or `http://localhost`).
- Mock runs (`--mock`) use the fixed local passphrase **`jobradar-sample-pass`** when
  `JOBRADAR_PASSPHRASE` is empty. It only protects sample data, never real data.
- If the passphrase is lost, pick a new one, save it as the `JOBRADAR_PASSPHRASE` secret, and run
  the workflow again. The old file cannot be read without the old passphrase.
- The repo is public, so the script and the page are visible to anyone. Only the job list is
  encrypted. Use a passphrase that is not easy to guess.

## Test locally with sample data

```bash
python3 -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -r requirements.txt

python fetch_jobs.py --mock      # writes encrypted docs/jobs.json with sample data
python -m http.server 8000 -d docs
# open http://localhost:8000 and enter: jobradar-sample-pass
```

Do not open the page with `file://`; the browser needs `http://localhost` or `https://`
for WebCrypto. `--mock` marks the data `"sample": true` inside, so the page shows a yellow
"Sample data" banner. To preview the cloud skip behavior with mocks, run
`GITHUB_ACTIONS=true python fetch_jobs.py --mock --out /tmp/mock_cloud.json`; the 18 Workday
sources show as skipped and the 13 other carrier boards stay active. The first live run replaces it with real listings. If a source fails or a
key is missing, that source is skipped and logged. If no source can run, or
`JOBRADAR_PASSPHRASE` is missing in a live run, the script exits with an error and does not
overwrite `docs/jobs.json`.

## Keys and secrets (free, no card)

Add these repository secrets: repo → **Settings → Secrets and variables → Actions →
New repository secret**.

| Secret | What it is | Where to get it |
| --- | --- | --- |
| `RAPIDAPI_KEY` | JSearch API key (JSearch uses `/search-v2`) | rapidapi.com → JSearch → Basic (free) plan → copy the API key |
| `JOBRADAR_PASSPHRASE` | Passphrase that locks `docs/jobs.json` | You choose it. Put your own value here, for example `JOBRADAR_PASSPHRASE=<your passphrase>` |
| `NTFY_TOPIC` | ntfy.sh topic for the morning phone push (free, no account) | Open the ntfy app, subscribe to a topic name you choose, and put the same name here |

### Morning phone push (ntfy)

At the end of a live run, `fetch_jobs.py` POSTs a short plain text summary of the top 5 jobs
(score, title, company, location, pay) to `https://ntfy.sh/<NTFY_TOPIC>`. The `Title` header is
`JobRadar: N new jobs`, and the `Click` header opens
`https://szugurov8998.github.io/jobradar/`. If `NTFY_TOPIC` is missing or the POST fails, the
script logs a warning and the run still finishes. Mock runs skip the push. To print the message
without sending it, run `python fetch_jobs.py --dry-run-push` (works with `--mock` too).

**rusrek.com needs no key.** Adzuna and The Muse are not used (Adzuna asks for a card for real
access; The Muse's public endpoint now answers 403 to cloud machines).

For local testing, put the same names in `.env` (copy `.env.example`).

## GitHub setup: private first, then public

The one-commit repo is in the `jobradar/` folder. It has no plaintext job data.
The plan: keep the repo private until the first real run is checked, then make it public so
GitHub Pages can serve it for free.

1. On GitHub, create a new **private** repo named `jobradar` under `szugurov8998`. Do not add a
   README or .gitignore (the repo already has them).
2. Push the prepared repo:

   ```bash
   cd jobradar
   git remote add origin https://github.com/szugurov8998/jobradar.git
   git push -u origin main
   ```

3. Add the secrets from the table above.
4. Actions → **Fetch jobs** → **Run workflow**. Check the run log. Missing keys show as
   `source skipped`. On success the workflow commits the new encrypted `docs/jobs.json`.
5. Check the run log for errors, then make the repo **public**: Settings → General → scroll to
   Danger Zone → Change visibility → Public. Secrets stay hidden, and the history has no plain
   job data.
6. Turn on Pages: Settings → **Pages** → Source: **Deploy from a branch** → Branch: `main`,
   folder `/docs` → Save. The site is at `https://szugurov8998.github.io/jobradar/`.
7. Open that URL on a phone and enter the passphrase. After that the daily workflow keeps the
   list fresh, and GitHub Pages serves the new file automatically.

The first commit has sample data locked with the mock passphrase. Run step 4 once to replace it
with real, encrypted data before you share the link or the passphrase.

### Schedule note

GitHub Actions cron uses **UTC**. 7:00 AM New York is 11:00 UTC in summer (EDT) and 12:00 UTC in
winter (EST). The workflow triggers at both hours and a first step exits unless the New York
clock reads 07. So it runs at 7:00 AM New York all year.

## Change the profile

Edit the constants in `jobradar_common.py` (`PAY_FLOOR_HOURLY`, `PAY_FLOOR_ANNUAL`, `MAX_JOBS`) and
`jobradar_sources.py` (`JSEARCH_CARRIER_NAMES`, `JSEARCH_CARRIER_QUERIES`,
`JSEARCH_INSURANCE_QUERIES`, `JSEARCH_STUDENT_QUERY`, `JSEARCH_MAX_CALLS`,
`JSEARCH_CARRIER_CALLS_PER_RUN`, `JSEARCH_CARRIER_CURSOR_EPOCH`, `NYC_JOBS_LIMIT`,
`RUSREK_LIST_URLS`, `RUSREK_MAX_DETAILS`). Carrier sources are in
`jobradar_careers.py` (`CARRIER_SOURCES`, `CARRIER_MAX_JOBS_PER_COMPANY`, `CARRIER_TIMEOUT`,
`WORKDAY_SEARCH_TEXT`, `LOCAL_ONLY_SKIP_MESSAGE`).
Filter constants are at the top of `fetch_jobs.py`: `NYC_AREAS`, `NEARBY_NJ`, `NEARBY_NY`,
`EXCLUDE_PHRASES`, `BLOCKED_COMPANY_RE`, `BLOCKED_PHRASE_RE`, `SENIOR_TITLE_RE`,
`INSURANCE_TITLE_RE`, `INSURANCE_OFF_TOPIC_RE`, `INSURANCE_SENIOR_TITLE_RE`,
`ROLE_KEEP_TITLE_RE`, `ROLE_DROP_TITLE_RE`, `ROLE_EXTRA_DROP_TITLE_RE`,
`INTERN_TITLE_RE`, `ROLE_HARD_DROP_TITLE_RE`, `CARRIER_BOOST`,
`CARRIER_REASON`, `CARRIER_SEARCH_REASON`.
Scoring and skip rules are in `evaluate()`. Insurance detection is in `insurance_signal()`;
the entry-level title check is in `role_title_kind()`. The ntfy push is in `send_ntfy()`.
Area chips are in `docs/app.js` (`AREAS`).

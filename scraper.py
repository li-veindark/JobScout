"""
scraper.py - fetch recent job postings from public job-board APIs.

Why APIs and not scraping websites?
Greenhouse, Lever and Ashby are "applicant tracking systems" (ATS). Each one
exposes a free, public, read-only JSON API for a company's job board, because
companies WANT their jobs syndicated. That makes it legal, stable and
structured, unlike scraping LinkedIn (which forbids it and blocks bots).

Every source is converted into the SAME job dict shape (see make_job), so the
rest of the app never cares where a job came from. Adding a new source later
(e.g. a Playwright scraper on Day 4) just means writing one more fetch_* function.

Run it on its own to preview what it finds:
    python scraper.py
"""

import html
import re
from datetime import datetime, timedelta, timezone

import requests
from bs4 import BeautifulSoup

# ---------------------------------------------------------------------------
# Config - edit these freely
# ---------------------------------------------------------------------------

# Display name -> (ATS source, board slug).
# The slug is the part of the company's board URL after the domain, e.g.
# jobs.lever.co/paytm -> "paytm". Every entry here was checked to return jobs.
COMPANIES = {
    # Have Gurgaon / Delhi NCR openings
    "Paytm": ("lever", "paytm"),
    "Airbnb": ("greenhouse", "airbnb"),
    "Zscaler": ("greenhouse", "zscaler"),
    "Sarvam AI": ("ashby", "sarvam"),
    # Strong India / remote-India hiring
    "Stripe": ("greenhouse", "stripe"),
    "Databricks": ("greenhouse", "databricks"),
    "Coinbase": ("greenhouse", "coinbase"),
    "Groww": ("greenhouse", "groww"),
    "CRED": ("lever", "cred"),
    "Meesho": ("lever", "meesho"),
    "Zeta": ("lever", "zeta"),
    "InMobi": ("greenhouse", "inmobi"),
    "Atlan": ("ashby", "atlan"),
    "Mindtickle": ("lever", "mindtickle"),
}

# My original target list. None of these has a public Greenhouse/Lever/Ashby
# board (they use their own portals / Workday etc.), so they can't be fetched
# with a simple API call. Plan: Playwright scrapers for these on Day 4.
WATCHLIST = [
    "Eternal (Zomato)", "Blinkit", "MakeMyTrip", "Policybazaar (PB Fintech)",
    "Cars24", "Spinny", "Urban Company", "Delhivery", "OYO", "MobiKwik",
    "ixigo", "Tata 1mg", "Nagarro", "American Express", "Microsoft", "Google",
]

# A job title must contain at least one of these (matched as whole words)...
TITLE_INCLUDE = [
    "software engineer", "software developer", "software development engineer",
    "sde", "backend", "back end", "back-end", "full stack", "fullstack",
    "forward deployed", "deployment engineer", "ai engineer", "ml engineer",
    "machine learning engineer", "applied ai", "platform engineer",
]
# ...and none of these (too senior / not a fit for ~1.5 years of experience).
TITLE_EXCLUDE = [
    "senior", "sr", "staff", "principal", "lead", "manager", "director",
    "head", "architect", "intern", "vp",
]

# Location rule: any job in India (incl. "Remote - India") is kept, but jobs in
# Delhi NCR are sorted to the top so they survive the MAX_JOBS cap.
# (Strict "NCR or remote-India" only found ~2 jobs on these boards.)
NCR_KEYWORDS = ["gurgaon", "gurugram", "delhi", "ncr", "noida"]
INDIA_KEYWORDS = NCR_KEYWORDS + [
    "india", "ind",  # whole-word match, so "Indiana, USA" does NOT count
    "bangalore", "bengaluru", "hyderabad", "pune", "mumbai", "chennai",
    "kolkata", "ahmedabad", "jaipur", "mohali", "chandigarh",
]

MAX_AGE_DAYS = 60  # ignore postings older than this
MAX_JOBS = 20      # cap on how many jobs we return (keeps Gemini costs small)
TIMEOUT = 15       # seconds per HTTP request
HEADERS = {"User-Agent": "JobScout/0.1 (personal job-search tool)"}


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def html_to_text(raw_html):
    """Turn an HTML job description into clean plain text."""
    if not raw_html:
        return ""
    # Greenhouse double-encodes its HTML (&lt;div&gt;), so unescape first.
    soup = BeautifulSoup(html.unescape(raw_html), "html.parser")
    text = soup.get_text(separator="\n")
    # Collapse runs of blank lines / spaces left behind by the tags.
    return re.sub(r"\n\s*\n+", "\n\n", text).strip()


def has_word(text, words):
    """True if any of `words` appears in `text` as a whole word/phrase."""
    text = text.lower()
    return any(re.search(rf"\b{re.escape(w)}\b", text) for w in words)


def make_job(*, id, title, company, location, url, posted_at, description,
             source, remote=False):
    """The one job shape used everywhere in JobScout."""
    return {
        "id": f"{source}:{id}",  # prefixed so ids never clash across sources
        "title": title.strip(),
        "company": company,
        "location": location or "",
        "remote": remote,
        "url": url,
        "posted_at": posted_at,  # timezone-aware datetime (UTC)
        "description": description,
        "source": source,
    }


# ---------------------------------------------------------------------------
# One fetch function per job board. Each returns a list of make_job() dicts.
# ---------------------------------------------------------------------------

def fetch_greenhouse(company, slug):
    url = f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs?content=true"
    data = requests.get(url, headers=HEADERS, timeout=TIMEOUT).json()
    jobs = []
    for j in data.get("jobs", []):
        location = j.get("location", {}).get("name", "")
        # first_published = when the job went live; updated_at as a fallback
        posted = j.get("first_published") or j.get("updated_at")
        jobs.append(make_job(
            id=j["id"],
            title=j["title"],
            company=company,
            location=location,
            remote="remote" in location.lower(),
            url=j["absolute_url"],
            posted_at=datetime.fromisoformat(posted).astimezone(timezone.utc),
            description=html_to_text(j.get("content")),
            source="greenhouse",
        ))
    return jobs


def fetch_lever(company, slug):
    url = f"https://api.lever.co/v0/postings/{slug}?mode=json"
    data = requests.get(url, headers=HEADERS, timeout=TIMEOUT).json()
    jobs = []
    for j in data:
        location = j.get("categories", {}).get("location") or ""
        # Lever splits the JD into an intro + "lists" (responsibilities,
        # requirements, ...). Stitch them together so the matcher sees it all.
        parts = [j.get("descriptionPlain", "")]
        for section in j.get("lists", []):
            parts.append(section.get("text", ""))
            parts.append(html_to_text(section.get("content", "")))
        parts.append(j.get("additionalPlain", ""))
        jobs.append(make_job(
            id=j["id"],
            title=j["text"],
            company=company,
            # Lever gives a country code separately; add it so "Remote" -> "Remote, IN"
            location=f"{location}, {j.get('country', '')}".strip(", "),
            remote=j.get("workplaceType") == "remote" or "remote" in location.lower(),
            url=j["hostedUrl"],
            # createdAt is milliseconds since epoch
            posted_at=datetime.fromtimestamp(j["createdAt"] / 1000, tz=timezone.utc),
            description="\n\n".join(p for p in parts if p).strip(),
            source="lever",
        ))
    return jobs


def fetch_ashby(company, slug):
    url = f"https://api.ashbyhq.com/posting-api/job-board/{slug}"
    data = requests.get(url, headers=HEADERS, timeout=TIMEOUT).json()
    jobs = []
    for j in data.get("jobs", []):
        # A job can be listed in several cities; join them all into one string.
        locations = [j.get("location", "")]
        locations += [loc.get("location", "") for loc in j.get("secondaryLocations", [])]
        jobs.append(make_job(
            id=j["id"],
            title=j["title"],
            company=company,
            location=" / ".join(loc for loc in locations if loc),
            remote=bool(j.get("isRemote")),
            url=j["jobUrl"],
            posted_at=datetime.fromisoformat(j["publishedAt"]).astimezone(timezone.utc),
            description=j.get("descriptionPlain") or html_to_text(j.get("descriptionHtml")),
            source="ashby",
        ))
    return jobs


FETCHERS = {"greenhouse": fetch_greenhouse, "lever": fetch_lever, "ashby": fetch_ashby}


# ---------------------------------------------------------------------------
# Filters
# ---------------------------------------------------------------------------

def is_relevant_title(title):
    return has_word(title, TITLE_INCLUDE) and not has_word(title, TITLE_EXCLUDE)


def is_ncr(job):
    return has_word(job["location"], NCR_KEYWORDS)


def is_relevant_location(job):
    # "Remote - USA" fails this (no India keyword), "Remote - India" passes.
    # Lever locations end in a country code, e.g. "Pune, Maharashtra, IN".
    loc = job["location"].lower()
    return has_word(loc, INDIA_KEYWORDS) or bool(re.search(r",\s*in$", loc))


def is_recent(job):
    cutoff = datetime.now(timezone.utc) - timedelta(days=MAX_AGE_DAYS)
    return job["posted_at"] >= cutoff


def reject_reason(job):
    """Why a job fails the cheap rule-based filter, or None if it passes.
    The graph's prefilter node counts these reasons for the run summary."""
    if not is_relevant_title(job["title"]):
        return "title"
    if not is_relevant_location(job):
        return "location"
    if not is_recent(job):
        return "too old"
    if not job["description"]:
        return "no description"  # nothing for the LLM to judge
    return None


def rank_and_cap(jobs, max_jobs=MAX_JOBS):
    """NCR jobs first, newest first within each group, then cap.
    (Python sorts tuples left to right; True > False, so reverse=True
     puts NCR jobs before non-NCR ones.)"""
    return sorted(jobs, key=lambda j: (is_ncr(j), j["posted_at"]), reverse=True)[:max_jobs]


# ---------------------------------------------------------------------------
# Public entry points
# ---------------------------------------------------------------------------

def fetch_all_jobs(companies=COMPANIES):
    """Every posting from every board, normalised but NOT filtered.
    Used by the graph's fetch node; filtering is a separate step."""
    all_jobs = []
    for company, (source, slug) in companies.items():
        try:
            jobs = FETCHERS[source](company, slug)
        except Exception as e:
            # One broken board shouldn't kill the whole run.
            print(f"  [warn] {company} ({source}/{slug}) failed: {e}")
            continue
        print(f"  {company:<12} {len(jobs):>4} postings")
        all_jobs.extend(jobs)
    return all_jobs


def fetch_jobs(companies=COMPANIES, max_jobs=MAX_JOBS):
    """Fetch + filter + rank in one call, for quick previews and tests
    (python scraper.py / python matcher.py). Ignores the database."""
    jobs = [j for j in fetch_all_jobs(companies) if reject_reason(j) is None]
    return rank_and_cap(jobs, max_jobs)


if __name__ == "__main__":
    print("Fetching jobs...")
    jobs = fetch_jobs()
    print(f"\n{len(jobs)} jobs found:\n")
    for j in jobs:
        print(f"- [{j['posted_at']:%d %b}] {j['title']} @ {j['company']} "
              f"({j['location']})\n  {j['url']}")

"""
scraper.py - fetch job postings from public job-board APIs, and the rules
for deciding which jobs fit which user.

Why APIs and not scraping websites?
Greenhouse, Lever, Ashby, SmartRecruiters and Workable are "applicant
tracking systems" (ATS). Each exposes a free, public, read-only JSON API for a
company's job board, because companies WANT their jobs syndicated. That makes
it legal, stable and structured, unlike scraping LinkedIn (which forbids it).

Every source is converted into the SAME job dict shape (see make_job), so the
rest of the app never cares where a job came from.

Two kinds of filtering:
- the same for everyone (reject_reason): in India, posted recently
- per user (title_matches, seniority_blocked, plus city_tags and
  employment_type stored on each job): used by graph.py's match_users node

Run it on its own to preview what it finds with the default keywords:
    python scraper.py
"""

import html
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import requests
from bs4 import BeautifulSoup

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

# Seed list for the `companies` table (db.py). Users add more on the website;
# from then on the table, not this dict, decides what gets fetched.
# Display name -> (ATS source, board slug).
COMPANIES = {
    "Paytm": ("lever", "paytm"),
    "Airbnb": ("greenhouse", "airbnb"),
    "Zscaler": ("greenhouse", "zscaler"),
    "Sarvam AI": ("ashby", "sarvam"),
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

# Keywords for users who haven't picked their own yet.
DEFAULT_KEYWORDS = [
    "software engineer", "software developer", "software development engineer",
    "sde", "backend", "full stack", "forward deployed", "deployment engineer",
    "ai engineer", "ml engineer", "machine learning engineer", "applied ai",
    "platform engineer",
]

# Too senior for someone with less than SENIOR_YEARS of experience - unless
# the word is part of one of the user's own keywords (e.g. "Product Manager").
SENIOR_WORDS = ["senior", "sr", "staff", "principal", "lead", "architect",
                "director", "head", "vp", "manager"]
SENIOR_YEARS = 3

INTERN_WORDS = ["intern", "internship", "trainee", "apprentice"]

# Location choices offered to users: tag -> (label, words that mean it).
CITIES = {
    "bangalore": ("Bangalore", ["bangalore", "bengaluru"]),
    "pune": ("Pune", ["pune"]),
    "mumbai": ("Mumbai", ["mumbai", "navi mumbai", "thane"]),
    "hyderabad": ("Hyderabad", ["hyderabad", "secunderabad"]),
    "ncr": ("Gurgaon / Delhi NCR", ["gurgaon", "gurugram", "noida", "delhi", "new delhi", "ncr"]),
}
REMOTE_TAG = "remote"
LOCATION_OPTIONS = {**{tag: label for tag, (label, _) in CITIES.items()}, REMOTE_TAG: "Remote"}
JOB_TYPES = {"full_time": "Full-time", "intern": "Internship"}

INDIA_KEYWORDS = [w for _, words in CITIES.values() for w in words] + [
    "india", "ind",  # whole-word match, so "Indiana, USA" does NOT count
    "kolkata", "chennai", "ahmedabad", "jaipur", "mohali", "chandigarh",
]

MAX_AGE_DAYS = 60   # ignore postings older than this
MAX_JOBS = 20       # general (non-preferred) jobs scored per user per run
TIMEOUT = 15        # seconds per HTTP request
HEADERS = {"User-Agent": "JobScout/0.2 (job-search tool)"}

SMARTRECRUITERS_PAGE = 100
SMARTRECRUITERS_MAX_PAGES = 10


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


def normalise(text):
    """Lowercase, punctuation to spaces: "Back-End Sr. Engineer" -> "back end sr engineer"."""
    return " ".join(re.sub(r"[^a-z0-9+#]+", " ", text.lower()).split())


def employment_type(title, raw_type=None):
    """'intern' or 'full_time'. Uses the board's own field when it has one
    (Lever, Ashby, SmartRecruiters, Workable); Greenhouse has none, so the
    title decides."""
    if raw_type and "intern" in raw_type.lower():
        return "intern"
    return "intern" if has_word(title, INTERN_WORDS) else "full_time"


def city_tags(location, remote=False):
    """Which of the offered locations a job counts as, e.g. "Gurugram, Haryana" -> ["ncr"]."""
    tags = [tag for tag, (_, words) in CITIES.items() if has_word(location, words)]
    if remote or has_word(location, ["remote"]):
        tags.append(REMOTE_TAG)
    return tags


def make_job(*, id, title, company, source, slug, location, url, posted_at,
             description, remote=False, raw_type=None, detail_url=None):
    """The one job shape used everywhere in JobScout."""
    title, location = title.strip(), location or ""
    return {
        "id": f"{source}:{id}",              # prefixed so ids never clash across sources
        "title": title,
        "company": company,
        "company_key": f"{source}:{slug}",   # matches companies.key in the database
        "location": location,
        "remote": remote,
        "url": url,
        "posted_at": posted_at,              # timezone-aware datetime (UTC)
        "description": description,          # "" = fetch later (fetch_description)
        "detail_url": detail_url,
        "source": source,
        "employment_type": employment_type(title, raw_type),
        "city_tags": city_tags(location, remote),
    }


def _get(url, **params):
    r = requests.get(url, params=params, headers=HEADERS, timeout=TIMEOUT)
    r.raise_for_status()
    return r.json()


# ---------------------------------------------------------------------------
# One fetch function per job board: (company name, slug) -> list of make_job() dicts
# ---------------------------------------------------------------------------

def fetch_greenhouse(company, slug):
    data = _get(f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs", content="true")
    jobs = []
    for j in data.get("jobs", []):
        location = j.get("location", {}).get("name", "")
        # first_published = when the job went live; updated_at as a fallback
        posted = j.get("first_published") or j.get("updated_at")
        jobs.append(make_job(
            id=j["id"], title=j["title"], company=company, source="greenhouse", slug=slug,
            location=location, remote="remote" in location.lower(),
            url=j["absolute_url"],
            posted_at=datetime.fromisoformat(posted).astimezone(timezone.utc),
            description=html_to_text(j.get("content")),
        ))
    return jobs


def fetch_lever(company, slug):
    data = _get(f"https://api.lever.co/v0/postings/{slug}", mode="json")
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
            id=j["id"], title=j["text"], company=company, source="lever", slug=slug,
            # Lever gives a country code separately; add it so "Remote" -> "Remote, IN"
            location=f"{location}, {j.get('country', '')}".strip(", "),
            remote=j.get("workplaceType") == "remote" or "remote" in location.lower(),
            url=j["hostedUrl"],
            # createdAt is milliseconds since epoch
            posted_at=datetime.fromtimestamp(j["createdAt"] / 1000, tz=timezone.utc),
            description="\n\n".join(p for p in parts if p).strip(),
            raw_type=j.get("categories", {}).get("commitment"),
        ))
    return jobs


def fetch_ashby(company, slug):
    data = _get(f"https://api.ashbyhq.com/posting-api/job-board/{slug}")
    jobs = []
    for j in data.get("jobs", []):
        # A job can be listed in several cities; join them all into one string.
        locations = [j.get("location", "")]
        locations += [loc.get("location", "") for loc in j.get("secondaryLocations", [])]
        jobs.append(make_job(
            id=j["id"], title=j["title"], company=company, source="ashby", slug=slug,
            location=" / ".join(loc for loc in locations if loc),
            remote=bool(j.get("isRemote")),
            url=j["jobUrl"],
            posted_at=datetime.fromisoformat(j["publishedAt"]).astimezone(timezone.utc),
            description=j.get("descriptionPlain") or html_to_text(j.get("descriptionHtml")),
            raw_type=j.get("employmentType"),
        ))
    return jobs


def fetch_smartrecruiters(company, slug):
    """India postings only (country=in), paged. The list has no description:
    fetch_description() gets it later, only for jobs that reach scoring."""
    jobs = []
    for page in range(SMARTRECRUITERS_MAX_PAGES):
        data = _get(f"https://api.smartrecruiters.com/v1/companies/{slug}/postings",
                    country="in", limit=SMARTRECRUITERS_PAGE, offset=page * SMARTRECRUITERS_PAGE)
        for p in data.get("content", []):
            loc = p.get("location") or {}
            location = loc.get("fullLocation") or ", ".join(
                x for x in (loc.get("city"), loc.get("region"), (loc.get("country") or "").upper()) if x)
            jobs.append(make_job(
                id=p["id"], title=p["name"], company=company, source="smartrecruiters", slug=slug,
                location=location, remote=bool(loc.get("remote")),
                url=f"https://jobs.smartrecruiters.com/{slug}/{p['id']}",  # replaced by postingUrl later
                posted_at=datetime.fromisoformat(p["releasedDate"]).astimezone(timezone.utc),
                description="", detail_url=p.get("ref"),
                raw_type=(p.get("typeOfEmployment") or {}).get("label"),
            ))
        if (page + 1) * SMARTRECRUITERS_PAGE >= data.get("totalFound", 0):
            break
    return jobs


def fetch_workable(company, slug):
    data = _get(f"https://apply.workable.com/api/v1/widget/accounts/{slug}", details="true")
    jobs = []
    for j in data.get("jobs", []):
        places = j.get("locations") or [{"city": j.get("city"), "region": j.get("state"),
                                         "country": j.get("country")}]
        location = " / ".join(", ".join(x for x in (p.get("city"), p.get("region"), p.get("country")) if x)
                              for p in places)
        posted = j.get("published_on") or j.get("created_at")
        jobs.append(make_job(
            id=j["shortcode"], title=j["title"], company=company, source="workable", slug=slug,
            location=location, remote=bool(j.get("telecommuting")),
            url=j["url"],
            posted_at=datetime.fromisoformat(posted).replace(tzinfo=timezone.utc),
            description=html_to_text(j.get("description")),
            raw_type=j.get("employment_type"),
        ))
    return jobs


FETCHERS = {
    "greenhouse": fetch_greenhouse,
    "lever": fetch_lever,
    "ashby": fetch_ashby,
    "smartrecruiters": fetch_smartrecruiters,
    "workable": fetch_workable,
}


def fetch_description(job):
    """Fill in the description (and real URL) for jobs whose list API has none.
    Returns the job, updated in place. Called by graph.py's hydrate node."""
    if job["description"] or not job.get("detail_url"):
        return job
    if job["source"] == "smartrecruiters":
        d = _get(job["detail_url"])
        sections = (d.get("jobAd") or {}).get("sections") or {}
        parts = [html_to_text((sections.get(k) or {}).get("text"))
                 for k in ("jobDescription", "qualifications", "additionalInformation")]
        job["description"] = "\n\n".join(p for p in parts if p)
        job["url"] = d.get("postingUrl") or job["url"]
    return job


# ---------------------------------------------------------------------------
# Finding a company's job board from its name
# ---------------------------------------------------------------------------

def _count_jobs(source, slug):
    """How many jobs a board has, or 0 if it doesn't exist. Cheap requests only."""
    try:
        if source == "greenhouse":
            return len(_get(f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs").get("jobs", []))
        if source == "lever":
            data = _get(f"https://api.lever.co/v0/postings/{slug}", mode="json")
            return len(data) if isinstance(data, list) else 0
        if source == "ashby":
            return len(_get(f"https://api.ashbyhq.com/posting-api/job-board/{slug}").get("jobs", []))
        if source == "smartrecruiters":  # unknown companies return totalFound 0, not 404
            return _get(f"https://api.smartrecruiters.com/v1/companies/{slug}/postings",
                        limit=1).get("totalFound", 0)
        if source == "workable":
            return len(_get(f"https://apply.workable.com/api/v1/widget/accounts/{slug}").get("jobs", []))
    except (requests.RequestException, ValueError):
        return 0
    return 0


def slug_guesses(name):
    """Likely board names for a company: "Sarvam AI" -> sarvamai, sarvam-ai, sarvam."""
    words = re.sub(r"[^a-z0-9 ]+", " ", name.lower()).split()
    if not words:
        return []
    guesses = ["".join(words), "-".join(words), words[0]]
    return list(dict.fromkeys(g for g in guesses if len(g) >= 2))[:3]


def detect_company(name):
    """Look for a company's public job board on every supported ATS.
    Returns {"source", "slug", "job_count"} for the board with the most jobs,
    or None. Probes run in parallel (~15 small requests)."""
    probes = [(source, slug) for slug in slug_guesses(name) for source in FETCHERS]
    with ThreadPoolExecutor(max_workers=8) as pool:
        counts = list(pool.map(lambda p: _count_jobs(*p), probes))
    best = max(zip(counts, probes), default=(0, None))
    if best[0] <= 0:
        return None
    count, (source, slug) = best
    return {"source": source, "slug": slug, "job_count": count}


# ---------------------------------------------------------------------------
# Filters
# ---------------------------------------------------------------------------

def is_relevant_location(job):
    # "Remote - USA" fails this (no India keyword), "Remote - India" passes.
    # Lever locations end in a country code, e.g. "Pune, Maharashtra, IN".
    loc = job["location"].lower()
    return has_word(loc, INDIA_KEYWORDS) or bool(re.search(r",\s*in$", loc))


def is_recent(job):
    cutoff = datetime.now(timezone.utc) - timedelta(days=MAX_AGE_DAYS)
    return job["posted_at"] >= cutoff


def reject_reason(job):
    """Rules that are the same for every user. Returns why a job fails, or None.
    (Per-user rules: title_matches, seniority_blocked, city_tags, employment_type.)"""
    if not is_relevant_location(job):
        return "location"
    if not is_recent(job):
        return "too old"
    return None


def title_matches(title, keywords):
    """True if the title contains any keyword as whole words, ignoring case and
    punctuation: "Back-End Engineer" matches "backend engineer" and "back end"."""
    t = normalise(title)
    t_compact = t.replace(" ", "")
    for keyword in keywords:
        k = normalise(keyword)
        if not k:
            continue
        if re.search(rf"\b{re.escape(k)}\b", t):
            return True
        # Spacing variants ("fullstack" vs "full stack"). Only for multi-word
        # keywords long enough that a match inside another word is unlikely.
        compact = k.replace(" ", "")
        if " " in k and len(compact) >= 8 and compact in t_compact:
            return True
    return False


def seniority_blocked(title, years, keywords):
    """True if the title is too senior for `years` of experience. A seniority
    word the user put in their own keywords (e.g. "manager") is allowed."""
    if years >= SENIOR_YEARS:
        return False
    allowed = {word for k in keywords for word in normalise(k).split()}
    t = normalise(title)
    return any(w not in allowed and re.search(rf"\b{w}\b", t) for w in SENIOR_WORDS)


def job_fits(job, keywords, locations, job_types, years):
    """Does this job fit one user's search? The single source of truth, used by
    the pipeline (what to score) and the website (which scores to show).
    Empty keywords -> DEFAULT_KEYWORDS; empty locations -> anywhere in India."""
    keywords = keywords or DEFAULT_KEYWORDS
    return (title_matches(job["title"], keywords)
            and not seniority_blocked(job["title"], years, keywords)
            and (not locations or bool(set(job["city_tags"] or []) & set(locations)))
            and job["employment_type"] in (job_types or ["full_time"]))


def rank_and_cap(jobs, max_jobs=MAX_JOBS):
    """Newest first, then cap."""
    return sorted(jobs, key=lambda j: j["posted_at"], reverse=True)[:max_jobs]


# ---------------------------------------------------------------------------
# Public entry points
# ---------------------------------------------------------------------------

def fetch_all_jobs(companies):
    """Every posting from every given board, normalised but NOT filtered.
    companies: iterable of (name, source, slug). Boards are fetched in
    parallel; one broken board never stops the rest."""
    def fetch_one(company):
        name, source, slug = company
        try:
            jobs = FETCHERS[source](name, slug)
        except Exception as e:
            print(f"  [warn] {name} ({source}/{slug}) failed: {type(e).__name__}: {str(e)[:100]}")
            return []
        print(f"  {name:<14} {len(jobs):>4} postings ({source})")
        return jobs

    with ThreadPoolExecutor(max_workers=6) as pool:
        return [job for jobs in pool.map(fetch_one, list(companies)) for job in jobs]


def seed_companies():
    """COMPANIES as (name, source, slug) tuples."""
    return [(name, source, slug) for name, (source, slug) in COMPANIES.items()]


def fetch_jobs(keywords=DEFAULT_KEYWORDS, years=1.5, max_jobs=MAX_JOBS):
    """Preview what one user with these keywords would get (python scraper.py).
    No database, no Gemini."""
    jobs = [j for j in fetch_all_jobs(seed_companies())
            if reject_reason(j) is None and title_matches(j["title"], keywords)
            and not seniority_blocked(j["title"], years, keywords)]
    return rank_and_cap(jobs, max_jobs)


if __name__ == "__main__":
    print("Fetching jobs...")
    jobs = fetch_jobs()
    print(f"\n{len(jobs)} jobs found:\n")
    for j in jobs:
        print(f"- [{j['posted_at']:%d %b}] {j['title']} @ {j['company']} "
              f"({j['location']}) {j['employment_type']} {j['city_tags']}\n  {j['url']}")

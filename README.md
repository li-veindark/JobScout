# JobScout

An AI job-search assistant: users sign up on a website and upload their resume
(PDF or DOCX). Gemini suggests job titles from the resume; the user edits them and
picks cities, job type and preferred companies. JobScout then finds fresh postings
that fit, scores how well each one matches the user's resume using Gemini, and
suggests specific resume tweaks for the best matches.

> **Human in the loop by design.** JobScout only *suggests* resume edits; users
> make them themselves. It never generates a resume and never auto-applies.

## How it works

JobScout is a [LangGraph](https://langchain-ai.github.io/langgraph/) workflow
(`graph.py`). Each node is a small function that reads a shared state and
returns only what it changes. Fetching and the rules that are the same for
everyone run once; matching and scoring are per user. Gemini only sees jobs
that fit a user's own filters **and** aren't yet scored for them.

```mermaid
graph TD;
    START([start]) --> fetch --> prefilter;
    prefilter -. nothing .-> END([end]);
    prefilter --> load_users;
    load_users -. no users .-> END;
    load_users --> match_users;
    match_users -. nothing new .-> END;
    match_users --> hydrate --> store_jobs --> score --> END;
```

| Node | Does | LLM? |
|---|---|---|
| `fetch` | Pulls every tracked company's board (seed list + companies users added) from five public job-board APIs, in parallel, into one job format | No |
| `prefilter` | Rules for everyone: in India, posted in the last 60 days | No |
| `load_users` | Users with a resume, with their keywords, locations, job types and preferred companies (or one user, for "Score now") | No |
| `match_users` | Per user: title matches a keyword, not too senior for their years, in a chosen city, right job type, not scored before. Preferred companies first (up to 50), then the newest 20 from the rest | No |
| `hydrate` | Fetches descriptions for jobs whose board lists them without one (SmartRecruiters), only for jobs about to be scored | No |
| `store_jobs` | Saves those jobs once, shared by all users | No |
| `score` | Scores each job against that user's resume and saves it at once | Yes |

A typical run: `2812 fetched · 342 in India + recent · 1 users · 13 matched filters · 13 scored`.
Of ~2,800 postings, well under 1% reach the LLM.

1. **Fetch + filter:** `scraper.py` normalises Greenhouse, Lever, Ashby,
   SmartRecruiters and Workable postings into one job shape, tags each job's
   city and job type, and holds the matching rules (`job_fits`), which the
   pipeline and the website share.
2. **Match:** `matcher.py` sends each job plus a user's resume to Gemini and gets back:
   ```jsonc
   {
     "match_score": 82,        // computed in Python (see below)
     "skills_fit": 82,         // from Gemini
     "years_required": 0,      // from Gemini
     "summary": "One sentence on the skills fit",
     "matching_skills": ["Python", "PostgreSQL", "..."],
     "missing_skills": ["Go", "..."],
     "resume_tweaks": ["2-3 specific, honest edits"]
   }
   ```
3. **Show:** the website lists each user's matches, best first, with matching and
   missing skills and the resume tweaks.

## Website and data

`app.py` is a FastAPI backend serving one page (`static/index.html`).

- **Sign-in:** Supabase Auth in the browser; every API call carries the user's
  access token, which the backend checks with Supabase. The backend never sees passwords.
- **Upload:** PDF or DOCX, max 5 MB. Only the extracted text is stored, not the file.
  A new upload deletes the user's old scores, so every job is re-scored against it.
- **Job titles:** on upload, Gemini suggests 10-15 job titles from the resume
  (`suggest_keywords`). They start selected; the user removes wrong ones (×), adds
  their own, or picks from further suggestions.
- **Filters:** locations (Bangalore, Pune, Mumbai, Hyderabad, Gurgaon / Delhi NCR,
  Remote; none = anywhere in India) and job type (Full-time, Internship). Changing
  filters never deletes scores; the matches page shows only those that fit.
- **Preferred companies:** the user types a name; JobScout guesses its board name and
  probes all five job-board APIs. Found = tracked for everyone; its matching jobs
  skip the cap and show first with a "Preferred" badge. Not found = "not supported
  yet", logged in `company_lookups` to decide which sources to add next.
- **Score now:** runs the graph for that user in the background (one run per user
  at a time); results appear on the page as they're saved.
- **Database (Supabase Postgres):** shared `jobs` and `companies`; per user `profiles`
  (resume, years, keywords, filters), `user_companies` and `matches` (one score per
  user per job); `company_lookups` (every company search). Row-level
  security is on with no policies, so the public anon key in the browser can't
  read any table; only the backend can.

## Setup

Requires Python 3.10+.

```powershell
python -m venv venv
.\venv\Scripts\Activate.ps1          # macOS/Linux: source venv/bin/activate
pip install -r requirements.txt
Copy-Item .env.example .env          # then fill in the keys (see comments inside)
python db.py                         # creates the tables in Supabase
```

In Supabase -> Authentication -> URL Configuration, set **Site URL** to
`http://localhost:8000` so sign-up confirmation emails link back to the site.

## Usage

```powershell
python app.py         # the website: http://localhost:8000
python main.py        # scheduled run: score new jobs for every user
python graph.py       # print the workflow as a Mermaid diagram
python scraper.py     # preview which jobs get fetched (no Gemini calls)
python db.py          # row counts per table
```

To change what gets fetched, edit the config at the top of `scraper.py`:
`COMPANIES` (seed list, copied into the `companies` table), `DEFAULT_KEYWORDS`
(for users with no keywords yet), `SENIOR_WORDS` / `SENIOR_YEARS`, `CITIES`,
`MAX_AGE_DAYS`, `MAX_JOBS`. The preferred-company cap is `PREFERRED_CAP` in `graph.py`.

## Design decisions

| Decision | Why |
|---|---|
| **Public ATS APIs instead of scraping LinkedIn** | Greenhouse, Lever, Ashby, SmartRecruiters and Workable publish read-only JSON job boards on purpose. That's legal, stable and already structured. LinkedIn forbids scraping and blocks bots. |
| **One job shape for every source** | Each board has its own fields; `make_job()` normalises them. Adding a source means writing one `fetch_*` function and nothing else changes. |
| **Verified the data source before building** | My original target companies (Zomato, MakeMyTrip, Google, ...) turned out to have no public ATS boards. Rather than hard-code a list, users name the companies they want and JobScout detects their board; misses are logged so the next source to add is chosen from real demand. |
| **Shared jobs, per-user filters** | Boards are fetched once for everyone; keywords, cities, job type and seniority are applied per user by one function (`job_fits`) used by both the pipeline and the website, so changing a filter never needs a re-score. |
| **Schema-enforced LLM output** | Gemini is given a Pydantic model as `response_schema`, so it must return exactly that JSON shape. No regex parsing or broken JSON. |
| **LLM judges, code enforces** | Gemini returns two raw judgements: `skills_fit` (0-100, ignoring experience) and `years_required`. Python's `final_score()` scales the fit by the experience gap (x1.0 / x0.7 / x0.4). When the experience caps were only in the prompt, the small model snapped scores to the caps (7 jobs tied at 60). In code the rule is exact, unit-testable and identical every run. |
| **Model choice + fallback** | I timed the available models: full Flash models were often overloaded (~45 s/call after retries), Flash-Lite answered in ~2 s. So `gemini-3.5-flash-lite` is primary; on 404 (retired model), 429 (quota) or 5xx it falls back to `gemini-3.6-flash`. |
| **One bad job never kills the run** | Each company fetch and each Gemini call is wrapped; failures are logged and skipped. |
| **No hallucinated experience** | The prompt only allows tweaks based on what is already in the resume. |

## Project structure

```
jobscout/
├── app.py            # FastAPI backend: auth, upload, keywords, filters, companies, matches
├── static/index.html # the website: sign in, upload, job titles, filters, companies, matches
├── main.py           # scheduled run for every user + run summary
├── graph.py          # LangGraph workflow: state, nodes, edges
├── resume_parser.py  # PDF/DOCX -> plain text
├── scraper.py        # job boards (5 ATS APIs), company detection, matching rules
├── matcher.py        # Gemini: job-title suggestions + scoring a job against a resume
├── db.py             # Supabase Postgres: jobs, companies, profiles, matches
├── .env.example      # template for the keys
└── requirements.txt
```

## Roadmap

- [x] Fetch jobs from public job-board APIs; Gemini scoring with retries and model fallback
- [x] Memory: each job scored once per user (Supabase Postgres)
- [x] Scoring: skills fit x experience gap, computed in code
- [x] LangGraph workflow
- [x] Multi-user website: sign-in, resume upload (PDF/DOCX)
- [x] Personalised search: suggested job titles, cities, job type, preferred companies (5 job boards)
- [ ] Push alerts for new strong matches (Telegram or email); on the site only for now
- [ ] UI polish
- [ ] Ship: deploy, scheduled runs, demo

## Known limitations

- Many Indian companies (Razorpay, Zomato, Flipkart, PhonePe, ...) have no public board on the five supported ATSs, so they can't be followed yet; `company_lookups` shows which are asked for most.
- The seniority filter is word-based, so some too-senior roles get through (Gemini then scores them low).
- Jobs are scored one at a time; parallel calls would make runs faster.
- Jobs listed only as "India" (no city) get no city tag, so they're hidden once a user picks cities.
- Title matching is keyword-based: a role worded differently from every keyword is missed.
- Any signed-up user can trigger scoring, which spends Gemini quota (capped at 20 general + 50 preferred-company jobs per user per run). Company lookups are limited to 20 per user per hour.

# JobScout

An AI job-search assistant: users sign in with Google and upload their resume
(PDF or DOCX). Gemini picks the job titles to search for from the resume; the user sets
years of experience, cities and job type. JobScout then finds fresh postings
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
| `fetch` | Pulls every tracked company's board (the `companies` table) from five public job-board APIs, in parallel, into one job format | No |
| `prefilter` | Rules for everyone: in India, posted in the last 60 days | No |
| `load_users` | Users with a resume, with their job titles, years, locations and job types (or one user, for "Score now") | No |
| `match_users` | Per user: title matches a keyword, not too senior for their years, in a chosen city, right job type, not scored before; the newest 20 | No |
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

`app.py` is a FastAPI backend serving one page (`static/index.html`), styled with
Tailwind CSS v4 loaded from a CDN (no build step).

- **Sign-in:** Google only, through Supabase Auth in the browser (no passwords, no
  confirmation emails). Every API call carries the user's access token, which the
  backend checks with Supabase.
- **Upload:** PDF or DOCX, max 5 MB. Only the extracted text is stored, not the file.
  A new upload deletes the user's old scores, so every job is re-scored against it.
- **Job titles:** on upload, Gemini picks 10-15 job titles from the resume
  (`suggest_keywords`) and those are what JobScout searches for. The page shows them
  read-only; the search is driven by the resume, not typed in.
- **Your search:** years of experience, locations (Bangalore, Pune, Mumbai, Hyderabad,
  Gurgaon / Delhi NCR, Remote; none = anywhere in India) and job type (Full-time,
  Internship). Changing locations or job type never deletes scores; the matches page
  shows only those that fit. Changing years rescales existing scores in code (no new
  Gemini scoring) and re-picks the job titles for the new level.
- **Score now:** runs the graph for that user in the background (one run per user
  at a time); results appear on the page as they're saved.
- **Database (Supabase Postgres):** shared `jobs` and `companies`; per user `profiles`
  (resume, years, job titles, filters) and `matches` (one score per user per job). Row-level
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

Google sign-in (one-time):

1. **Google Cloud Console** -> APIs & Services -> OAuth consent screen: set it up
   (External, app name, support email). Then Credentials -> Create credentials ->
   OAuth client ID -> *Web application*:
   - Authorized JavaScript origins: `http://localhost:8000`
   - Authorized redirect URIs: `https://<project-ref>.supabase.co/auth/v1/callback`
2. **Supabase** -> Authentication -> Sign In / Providers -> **Google**: enable it and
   paste the Client ID and Client Secret. Turn **Email** off so nobody can sign up
   with a password through the API.
3. **Supabase** -> Authentication -> URL Configuration: set **Site URL** to
   `http://localhost:8000` (and add your live URL to Redirect URLs when you deploy).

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
(for users with no keywords yet), `WORD_FORMS` (e.g. management = manager),
`SENIOR_WORDS` / `SENIOR_YEARS` / `MAX_YEARS_GAP`, `CITIES`,
`MAX_AGE_DAYS`, `MAX_JOBS`.

## Design decisions

| Decision | Why |
|---|---|
| **Public ATS APIs instead of scraping LinkedIn** | Greenhouse, Lever, Ashby, SmartRecruiters and Workable publish read-only JSON job boards on purpose. That's legal, stable and already structured. LinkedIn forbids scraping and blocks bots. |
| **One job shape for every source** | Each board has its own fields; `make_job()` normalises them. Adding a source means writing one `fetch_*` function and nothing else changes. |
| **Verified the data source before building** | My original target companies (Zomato, MakeMyTrip, Google, ...) turned out to have no public ATS boards. JobScout fetches from companies that do (seed list in `scraper.py`). |
| **Shared jobs, per-user filters** | Boards are fetched once for everyone; keywords, cities, job type and seniority are applied per user by one function (`job_fits`) used by both the pipeline and the website, so changing a filter never needs a re-score. |
| **Schema-enforced LLM output** | Gemini is given a Pydantic model as `response_schema`, so it must return exactly that JSON shape. No regex parsing or broken JSON. |
| **LLM judges, code enforces** | Gemini returns two raw judgements: `skills_fit` (0-100, ignoring experience) and `years_required`. Python's `final_score()` scales the fit by the experience gap (x1.0 / x0.7 / x0.4). When the experience caps were only in the prompt, the small model snapped scores to the caps (7 jobs tied at 60). In code the rule is exact, unit-testable and identical every run. |
| **Model choice + fallback** | I timed the available models: full Flash models were often overloaded (~45 s/call after retries), Flash-Lite answered in ~2 s. So `gemini-3.5-flash-lite` is primary; on 404 (retired model), 429 (quota) or 5xx it falls back to `gemini-3.6-flash`. |
| **One bad job never kills the run** | Each company fetch and each Gemini call is wrapped; failures are logged and skipped. |
| **No hallucinated experience** | The prompt only allows tweaks based on what is already in the resume. |

## Project structure

```
jobscout/
├── app.py            # FastAPI backend: auth, upload, search settings, scoring, matches
├── static/index.html # the website: Google sign-in, upload, search settings, matches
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
- [x] Personalised search: job titles from the resume, years, cities, job type (5 job boards)
- [ ] Push alerts for new strong matches (Telegram or email); on the site only for now
- [ ] UI polish
- [ ] Ship: deploy, scheduled runs, demo

## Known limitations

- Many Indian companies (Razorpay, Zomato, Flipkart, PhonePe, ...) have no public board on the five supported ATSs, so their jobs can't be fetched yet.
- The seniority filter is word-based, so some too-senior roles get through (Gemini then scores them low).
- Jobs are scored one at a time; parallel calls would make runs faster.
- Jobs listed only as "India" (no city) get no city tag, so they're hidden once a user picks cities.
- Title matching is keyword-based, with a short list of word forms (`WORD_FORMS`): a role worded differently from every keyword is still missed.
- Tailwind's browser build compiles the CSS on every page load, which Tailwind advises against in production; before deploying, build a static CSS file with the Tailwind CLI.
- Any signed-up user can trigger scoring, which spends Gemini quota (capped at 20 jobs per user per run).

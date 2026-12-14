# JobScout

An AI job-search assistant that finds fresh software-engineering postings,
scores how well each one matches my resume using Gemini, and suggests specific
resume tweaks for the best matches.

> **Human in the loop by design.** JobScout only *suggests* resume edits; I make
> them myself in Overleaf. It never generates a resume and never auto-applies.

## How it works

JobScout is a [LangGraph](https://langchain-ai.github.io/langgraph/) workflow
(`graph.py`). Each node is a small function that reads a shared state and
returns only what it changes. Cheap rule-based steps run first, so Gemini only
sees jobs that are new **and** relevant.

```mermaid
graph TD;
    START([start]) --> fetch --> dedupe --> prefilter;
    prefilter -. no candidates .-> END([end]);
    prefilter -. candidates .-> score --> save --> END;
```

| Node | Does | LLM? |
|---|---|---|
| `fetch` | Pulls every posting from the public job-board APIs of 14 companies, in one job format | No |
| `dedupe` | Drops jobs already scored on an earlier run (Supabase Postgres) | No |
| `prefilter` | Keeps engineering titles in India from the last 60 days; Delhi NCR first, capped at 20 | No |
| `score` | Scores each candidate against my resume (below) | Yes |
| `save` | Writes scores to Supabase + this run's JSON/CSV | No |

A typical run: `2749 fetched · 2732 new · 17 passed filter · 17 scored · 1 at 70+`.
Of ~2,700 postings, under 1% ever reach the LLM.

1. **Fetch + filter:** `scraper.py` normalises Greenhouse, Lever and Ashby
   postings into one job shape and holds the filter rules.
2. **Match:** `matcher.py` sends each job plus my resume to Gemini and gets back:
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
3. **Rank:** `main.py` runs the graph, then prints the ranked list (with skills and
   tweaks for the top 5) and saves `output/results_<timestamp>.json` and `.csv`.

## Setup

Requires Python 3.10+.

```powershell
python -m venv venv
.\venv\Scripts\Activate.ps1          # macOS/Linux: source venv/bin/activate
pip install -r requirements.txt
Copy-Item .env.example .env          # then add your key from https://aistudio.google.com/apikey
```

Paste your resume as plain text into `data/resume.txt`.

## Usage

```powershell
python main.py        # run the agent: fetch -> dedupe -> prefilter -> score -> save
python graph.py       # print the workflow as a Mermaid diagram
python scraper.py     # preview which jobs get fetched (no Gemini calls)
python db.py          # how many jobs are stored + the top 10 by score
python matcher.py     # score just the top 2 jobs (quick test)
```

To change what gets fetched, edit the config at the top of `scraper.py`:
`COMPANIES`, `TITLE_INCLUDE` / `TITLE_EXCLUDE`, `INDIA_KEYWORDS`, `MAX_AGE_DAYS`, `MAX_JOBS`.

## Design decisions

| Decision | Why |
|---|---|
| **Public ATS APIs instead of scraping LinkedIn** | Greenhouse, Lever and Ashby publish read-only JSON job boards on purpose. That's legal, stable and already structured. LinkedIn forbids scraping and blocks bots. |
| **One job shape for every source** | Each board has its own fields; `make_job()` normalises them. Adding a source means writing one `fetch_*` function and nothing else changes. |
| **Verified the data source before building** | My original target companies (Zomato, MakeMyTrip, Google, ...) turned out to have no public ATS boards, so they're kept in a `WATCHLIST` for a browser-based scraper later. The location filter was widened from "NCR only" (2 jobs) to "India, NCR first" (~15 jobs) after measuring real supply. |
| **Schema-enforced LLM output** | Gemini is given a Pydantic model as `response_schema`, so it must return exactly that JSON shape. No regex parsing or broken JSON. |
| **LLM judges, code enforces** | Gemini returns two raw judgements: `skills_fit` (0-100, ignoring experience) and `years_required`. Python's `final_score()` scales the fit by the experience gap (x1.0 / x0.7 / x0.4). When the experience caps were only in the prompt, the small model snapped scores to the caps (7 jobs tied at 60). In code the rule is exact, unit-testable and identical every run. |
| **Model choice + fallback** | I timed the available models: full Flash models were often overloaded (~45 s/call after retries), Flash-Lite answered in ~2 s. So `gemini-3.5-flash-lite` is primary; on 404 (retired model), 429 (quota) or 5xx it falls back to `gemini-3.6-flash`. |
| **One bad job never kills the run** | Each company fetch and each Gemini call is wrapped; failures are logged and skipped. |
| **No hallucinated experience** | The prompt only allows tweaks based on what is already in the resume. |

## Project structure

```
jobscout/
├── main.py           # runs the graph once, prints ranked results + run summary
├── graph.py          # LangGraph workflow: state, nodes, edges
├── report.py         # terminal ranking + JSON/CSV export
├── scraper.py        # fetches + filters job postings (Greenhouse/Lever/Ashby)
├── matcher.py        # scores a job against the resume with Gemini
├── db.py             # Supabase Postgres memory: skips jobs already scored, keeps history
├── data/resume.txt   # resume as plain text (not committed)
├── output/           # results_<timestamp>.json / .csv (not committed)
├── .env.example      # template for GEMINI_API_KEY
└── requirements.txt
```

## Roadmap

- [x] **Day 1:** MVP: scraper, Gemini matcher, ranked CLI output, JSON/CSV export
- [ ] **Days 2-3:** turn the matcher into a LangChain agent with tool calling; FastAPI backend + Postgres to store jobs
- [ ] **Days 4-5:** RAG over my resume; Playwright scrapers for the watchlist companies; real SQL queries
- [ ] **Days 6-7:** Slack alerts with Approve/Skip buttons (human-in-the-loop), retries + logging, Docker, AWS deploy, one step rebuilt in n8n, architecture diagram, demo video

## Known limitations

- Only 14 companies use public ATS boards; Gurgaon-based companies mostly don't (fixed by Playwright scrapers, Days 4-5).
- The title filter is keyword-based, so some too-senior roles get through (Gemini then scores them low).
- Jobs are scored one at a time; parallel calls would make runs faster.

"""
matcher.py - score one job against my resume using Gemini.

How it works:
1. Build a prompt with my resume + the job description.
2. Ask Gemini for STRUCTURED output: we pass a Pydantic model (MatchResult)
   as the response schema, so Gemini is forced to return JSON in exactly
   that shape. No fragile "please reply in JSON" + regex parsing.
3. Return a plain dict, so main.py (and later a LangChain tool / FastAPI
   endpoint) can use it directly.

The model only SUGGESTS resume tweaks. It never writes the resume and the
prompt forbids inventing experience I don't have.

Run it on its own to score the first 2 scraped jobs:
    python matcher.py
"""

import os
import random
import time
from pathlib import Path

import httpx2  # google-genai's HTTP library; used to catch timeouts
from dotenv import load_dotenv
from google import genai
from google.genai import errors, types
from pydantic import BaseModel, Field

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

# Tried in order. Measured on 11 Dec 2026: the full Flash models were often
# overloaded (503) and took ~45s per call after the SDK's silent retries;
# Flash-Lite answered in ~2s. (gemini-2.5-flash is retired for new keys: 404.)
MODELS = ["gemini-3.5-flash-lite", "gemini-3.6-flash"]

# Errors worth trying the next model for:
# 404 = model retired, 429 = quota/rate limit hit, 5xx = Google overloaded.
FALLBACK_CODES = {404, 429, 500, 502, 503, 504}

# Overload handling. The SDK's own silent retries are switched off (see
# get_client) so a busy model fails fast and we move on, instead of hanging
# ~45s. We then make up to ROUNDS passes over MODELS, waiting longer between
# passes (2s, 4s, ... plus jitter) since 503 spikes are usually short.
ROUNDS = 3
BACKOFF_BASE_SECONDS = 2
REQUEST_TIMEOUT_SECONDS = 30    # a hung call counts as "unavailable" too
RESUME_PATH = Path(__file__).parent / "data" / "resume.txt"
MAX_JD_CHARS = 8000             # long JDs are mostly boilerplate; saves tokens
TEMPERATURE = 0.2               # low = more consistent scores between runs

# My real experience. Set here rather than letting the LLM work it out from
# resume dates (it misread them in early runs). Update as time passes.
CANDIDATE_YEARS = 1.5

# Experience-gap penalty, applied in Python (see final_score):
#   gap = years the job requires - CANDIDATE_YEARS
# Each row is (max gap, multiplier). A multiplier (not a hard cap) keeps the
# skills ranking intact inside each band, so scores don't all tie at the cap.
GAP_MULTIPLIERS = [
    (0, 1.0),    # meets the requirement: no penalty
    (2, 0.7),    # up to 2 years short: e.g. skills 90 -> 63
    (99, 0.4),   # more than 2 years short: e.g. skills 90 -> 36
]

# Load GEMINI_API_KEY from .env (explicit path so it works from any folder).
load_dotenv(Path(__file__).parent / ".env")


# ---------------------------------------------------------------------------
# Output schema - this is the contract between Gemini and the rest of the app
# ---------------------------------------------------------------------------

# Gemini only returns raw JUDGEMENTS (how well do the skills fit? how many
# years does the job want?). The business rule that combines them into the
# final match_score lives in Python, where it's exact, testable and identical
# on every run. LLM judges, code enforces.
class MatchResult(BaseModel):
    skills_fit: int = Field(description="0-100: how well skills, stack and domain match, IGNORING years of experience.")
    years_required: int = Field(description="Minimum years of experience the job requires. If not stated, infer from the level in the title.")
    summary: str = Field(description="One sentence on the skills fit.")
    matching_skills: list[str] = Field(description="Skills/experience from the resume that the job asks for.")
    missing_skills: list[str] = Field(description="Important job requirements the resume does not show.")
    resume_tweaks: list[str] = Field(description="2-3 specific, honest edits to the resume for this job.")


# ---------------------------------------------------------------------------
# Prompt
# ---------------------------------------------------------------------------

# System instruction = the model's standing rules. Kept separate from the
# per-job data so it's easy to tweak the rubric without touching code.
SYSTEM_INSTRUCTION = """\
You are a strict, honest technical recruiter. You compare ONE candidate resume
with ONE job description and judge how well the candidate fits.

Rubric for skills_fit (0-100). Judge ONLY skills, tech stack and domain.
Do NOT lower it for years of experience; that is handled separately.
- 85-100: has nearly all must-have skills and relevant domain experience.
- 70-84: has most must-haves; gaps are learnable or minor.
- 50-69: partial fit; some core skills missing.
- 0-49: poor fit (different stack, different domain, e.g. IT admin or GRC).
Use the full range; avoid round numbers when a finer score is more accurate.

For years_required: use the MINIMUM years stated (e.g. "3-6 years" -> 3).
If none is stated, infer from the level: new grad/SDE-1 -> 0, SDE-2 -> 2,
SDE-3/Senior -> 5, Staff/Principal -> 8.

Rules for resume_tweaks:
- Give 2 or 3 concrete edits (e.g. "Reword the X bullet to mention Y",
  "Move skill Z into the summary", "Quantify the impact of project W").
- ONLY use experience, skills and projects that already appear in the resume.
  Never invent experience, tools, numbers or titles the candidate doesn't have.
- Do not write a full resume.

Keep skill names short (e.g. "Python", "REST APIs", "PostgreSQL").
Always refer to the person as "the candidate" (no names, no pronouns).
"""


def load_resume(path=RESUME_PATH):
    text = Path(path).read_text(encoding="utf-8").strip()
    if not text:
        raise ValueError(f"{path} is empty - paste your resume into it first.")
    return text


def build_prompt(job, resume):
    description = job["description"][:MAX_JD_CHARS]
    return f"""\
## RESUME
{resume}

## JOB
Title: {job['title']}
Company: {job['company']}
Location: {job['location']}

{description}
"""


# ---------------------------------------------------------------------------
# Public entry point (main.py calls this)
# ---------------------------------------------------------------------------

# One client for the whole run (reuses the HTTP connection).
_client = None


def get_client():
    global _client
    if _client is None:
        api_key = os.getenv("GEMINI_API_KEY")
        if not api_key:
            raise RuntimeError("GEMINI_API_KEY is missing - add it to .env")
        _client = genai.Client(
            api_key=api_key,
            http_options=types.HttpOptions(
                timeout=REQUEST_TIMEOUT_SECONDS * 1000,  # milliseconds
                retry_options=types.HttpRetryOptions(attempts=1),  # we retry ourselves
            ),
        )
    return _client


def call_gemini(prompt):
    """Send the prompt. If a model is overloaded, try the next one; if all
    are, wait (exponential backoff) and go round again, up to ROUNDS times."""
    config = types.GenerateContentConfig(
        system_instruction=SYSTEM_INSTRUCTION,
        temperature=TEMPERATURE,
        response_mime_type="application/json",
        response_schema=MatchResult,  # forces the JSON shape
    )
    last_error = None
    for round_no in range(ROUNDS):
        if round_no > 0:
            wait = BACKOFF_BASE_SECONDS * 2 ** (round_no - 1) + random.uniform(0, 1)
            print(f"    [warn] all models busy, retrying in {wait:.0f}s "
                  f"(round {round_no + 1}/{ROUNDS})")
            time.sleep(wait)
        for model in MODELS:
            try:
                return get_client().models.generate_content(
                    model=model, contents=prompt, config=config)
            except errors.APIError as e:  # base class of ClientError + ServerError
                if e.code not in FALLBACK_CODES:
                    raise  # a real bug (e.g. 400 bad request): retrying won't help
                reason = str(e.code)
                last_error = e
            except (httpx2.TimeoutException, httpx2.NetworkError) as e:
                reason = type(e).__name__
                last_error = e
            print(f"    [warn] {model} unavailable ({reason})")
    raise last_error


def final_score(skills_fit, years_required, candidate_years=CANDIDATE_YEARS):
    """The business rule: scale the skills fit down by the experience gap.

    Pure Python, no LLM - so it's deterministic and easy to unit-test, e.g.
    final_score(90, 0) == 90, final_score(90, 3) == 63, final_score(90, 5) == 36
    """
    gap = years_required - candidate_years
    for max_gap, multiplier in GAP_MULTIPLIERS:
        if gap <= max_gap:
            return round(skills_fit * multiplier)
    return 0  # unreachable: the last row covers every gap


def match_job(job, resume):
    """Score one job against the resume. Returns a dict for main.py."""
    response = call_gemini(build_prompt(job, resume))
    result = response.parsed  # already a MatchResult object, not raw text
    if result is None:
        raise ValueError(f"Gemini returned no parseable result: {response.text!r}")

    # Defensive clean-up: keep LLM numbers in range and tweaks to max 3.
    result.skills_fit = max(0, min(100, result.skills_fit))
    result.years_required = max(0, result.years_required)
    result.resume_tweaks = result.resume_tweaks[:3]

    # match_score goes first so it's the first score column in the CSV.
    return {"match_score": final_score(result.skills_fit, result.years_required),
            **result.model_dump()}


if __name__ == "__main__":
    from scraper import fetch_jobs

    resume = load_resume()
    jobs = fetch_jobs(max_jobs=2)
    for job in jobs:
        print(f"\n=== {job['title']} @ {job['company']} ({job['location']}) ===")
        r = match_job(job, resume)
        print(f"Score: {r['match_score']} (skills {r['skills_fit']}, "
              f"needs {r['years_required']} yrs)  -  {r['summary']}")
        print("Matching:", ", ".join(r["matching_skills"]))
        print("Missing: ", ", ".join(r["missing_skills"]))
        for t in r["resume_tweaks"]:
            print(" -", t)

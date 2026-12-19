"""
matcher.py - score one job against one user's resume using Gemini.

How it works:
1. Build a prompt with the resume + the job description.
2. Ask Gemini for STRUCTURED output: we pass a Pydantic model (MatchResult)
   as the response schema, so Gemini is forced to return JSON in exactly
   that shape. No fragile "please reply in JSON" + regex parsing.
3. Return a plain dict for graph.py's score node to save.

The model only SUGGESTS resume tweaks. It never writes the resume and the
prompt forbids inventing experience the candidate doesn't have.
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
MAX_JD_CHARS = 8000             # long JDs are mostly boilerplate; saves tokens
TEMPERATURE = 0.2               # low = more consistent scores between runs

# Experience-gap penalty, applied in Python (see final_score):
#   gap = years the job requires - the user's years of experience
# (Users enter their years on upload, profiles.years_experience: asking is
#  more reliable than letting the LLM work it out from resume dates, which
#  it misread in early runs.)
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


class KeywordSuggestions(BaseModel):
    keywords: list[str] = Field(description="10-15 short job titles to search for, best first.")


KEYWORDS_INSTRUCTION = """\
You help a job seeker choose job-title keywords for a job search.
From the resume and the years of experience, list 10-15 job titles the
candidate could realistically apply for now, best fit first.

Rules:
- Job TITLES only, as they appear on job boards ("Backend Engineer",
  "Data Analyst"). No skills, tools or technologies on their own.
- Ground every title in the resume's actual experience, projects and
  education. Do not suggest fields the resume shows nothing about.
- Match the candidate's level: no "Senior", "Lead", "Staff" or "Principal"
  for under 3 years of experience. Leave out level words otherwise
  (say "Software Engineer", not "Software Engineer II").
- Include common variants and abbreviations companies use for the same
  role, e.g. "SDE" and "Software Development Engineer".
- Keep each title under 4 words.
"""

MAX_KEYWORDS = 15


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
# Public entry point (graph.py's score node calls match_job)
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


def call_gemini(prompt, schema=MatchResult, system_instruction=SYSTEM_INSTRUCTION):
    """Send the prompt; the reply is forced into `schema`'s JSON shape.
    If a model is overloaded, try the next one; if all are, wait
    (exponential backoff) and go round again, up to ROUNDS times."""
    config = types.GenerateContentConfig(
        system_instruction=system_instruction,
        temperature=TEMPERATURE,
        response_mime_type="application/json",
        response_schema=schema,  # forces the JSON shape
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


def final_score(skills_fit, years_required, candidate_years):
    """The business rule: scale the skills fit down by the experience gap.

    Pure Python, no LLM - so it's deterministic and easy to unit-test, e.g.
    with 1.5 years: final_score(90, 0, 1.5) == 90, final_score(90, 3, 1.5) == 63,
    final_score(90, 5, 1.5) == 36
    """
    gap = years_required - candidate_years
    for max_gap, multiplier in GAP_MULTIPLIERS:
        if gap <= max_gap:
            return round(skills_fit * multiplier)
    return 0  # unreachable: the last row covers every gap


def match_job(job, resume, candidate_years):
    """Score one job against one user's resume. Returns a plain dict."""
    response = call_gemini(build_prompt(job, resume))
    result = response.parsed  # already a MatchResult object, not raw text
    if result is None:
        raise ValueError(f"Gemini returned no parseable result: {response.text!r}")

    # Defensive clean-up: keep LLM numbers in range and tweaks to max 3.
    result.skills_fit = max(0, min(100, result.skills_fit))
    result.years_required = max(0, result.years_required)
    result.resume_tweaks = result.resume_tweaks[:3]

    return {"match_score": final_score(result.skills_fit, result.years_required, candidate_years),
            **result.model_dump()}


def suggest_keywords(resume, years_experience):
    """Job-title keywords for a resume, for the user to accept or remove."""
    prompt = f"## YEARS OF EXPERIENCE\n{years_experience}\n\n## RESUME\n{resume}"
    response = call_gemini(prompt, KeywordSuggestions, KEYWORDS_INSTRUCTION)
    result = response.parsed
    if result is None:
        raise ValueError(f"Gemini returned no parseable result: {response.text!r}")
    # Clean up: trim, drop empties and long ones, de-duplicate ignoring case.
    seen, keywords = set(), []
    for k in result.keywords:
        k = " ".join(k.split())
        if k and len(k) <= 40 and k.lower() not in seen:
            seen.add(k.lower())
            keywords.append(k)
    return keywords[:MAX_KEYWORDS]

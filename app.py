"""
app.py - the JobScout website: sign in, upload a resume, see your matches.

    python app.py          # then open http://localhost:8000

Who does what:
- Supabase Auth handles sign-up / sign-in in the browser (supabase-js) and
  gives the page an access token (a JWT).
- Every /api call sends that token; current_user() asks Supabase whether it's
  valid and who it belongs to. The backend never sees passwords.
- The browser never touches the database. Only this backend does, via
  DATABASE_URL; the tables have RLS on with no policies, so the public anon
  key can't read them.

API:
    GET    /api/config               public Supabase URL + anon key for the page
    GET    /api/me                   my profile, preferences, companies, filter options
    POST   /api/resume               upload PDF/DOCX + years -> keyword suggestions
    POST   /api/keywords/suggest     fresh suggestions from my stored resume
    PUT    /api/preferences          keywords, locations, job types
    POST   /api/companies            follow a company by name (finds its job board)
    DELETE /api/companies/{key}      unfollow
    POST   /api/score                score new jobs for me now (runs in the background)
    GET    /api/matches              my scored jobs that fit my current filters
"""

import os
import re
import threading
from pathlib import Path

import requests
import uvicorn
from dotenv import load_dotenv
from fastapi import BackgroundTasks, Depends, FastAPI, File, Form, Header, HTTPException, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel

import db
from graph import run
from matcher import suggest_keywords
from resume_parser import ResumeError, extract_text
from scraper import JOB_TYPES, LOCATION_OPTIONS, detect_company, job_fits

MAX_USER_KEYWORDS = 20
MAX_KEYWORD_CHARS = 40
LOOKUPS_PER_HOUR = 20   # each company lookup makes ~15 requests to job boards

load_dotenv(Path(__file__).parent / ".env")


def _supabase_url():
    """SUPABASE_URL from .env, or worked out from the pooler user name
    in DATABASE_URL ("postgres.<project-ref>")."""
    if os.getenv("SUPABASE_URL"):
        return os.getenv("SUPABASE_URL").rstrip("/")
    m = re.match(r"postgres(?:ql)?://postgres\.([a-z0-9]+):", os.getenv("DATABASE_URL", ""))
    if not m:
        raise RuntimeError("Set SUPABASE_URL in .env (Supabase -> Project Settings -> API).")
    return f"https://{m.group(1)}.supabase.co"


SUPABASE_URL = _supabase_url()
SUPABASE_ANON_KEY = os.getenv("SUPABASE_ANON_KEY")
if not SUPABASE_ANON_KEY:
    raise RuntimeError("SUPABASE_ANON_KEY is missing - add the anon / publishable key "
                       "from Supabase -> Project Settings -> API Keys to .env")

STATIC_DIR = Path(__file__).parent / "static"
app = FastAPI(title="JobScout")

# Users with a scoring run in progress. One run per user at a time, so
# repeated clicks can't stack up Gemini calls.
_running = set()
_running_lock = threading.Lock()


# ---------------------------------------------------------------------------
# Auth
# ---------------------------------------------------------------------------

def current_user(authorization: str = Header(default="")):
    """Check the Supabase access token and return {id, email}."""
    token = authorization.removeprefix("Bearer ").strip()
    if not token:
        raise HTTPException(401, "Not signed in")
    r = requests.get(f"{SUPABASE_URL}/auth/v1/user", timeout=10,
                     headers={"apikey": SUPABASE_ANON_KEY, "Authorization": f"Bearer {token}"})
    if r.status_code != 200:
        raise HTTPException(401, "Session expired - please sign in again")
    user = r.json()
    return {"id": user["id"], "email": user.get("email")}


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

@app.get("/")
def index():
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/api/config")
def config():
    # Both are public by design: the anon key only works with Supabase Auth
    # here, because every table has RLS on with no policies.
    return {"supabaseUrl": SUPABASE_URL, "supabaseAnonKey": SUPABASE_ANON_KEY}


def _profile_or_400(conn, user_id):
    profile = db.get_profile(conn, user_id)
    if profile is None:
        conn.close()
        raise HTTPException(400, "Upload your resume first.")
    return profile


def _companies(conn, user_id):
    return [{"key": c["key"], "name": c["name"], "source": c["source"],
             "job_count": c["last_job_count"]} for c in db.followed_companies(conn, user_id)]


@app.get("/api/me")
def me(user=Depends(current_user)):
    conn = db.connect()
    profile = db.get_profile(conn, user["id"])
    companies = _companies(conn, user["id"])
    conn.close()
    p = profile or {}
    return {
        "email": user["email"],
        "has_resume": profile is not None,
        "resume_file_name": p.get("resume_file_name"),
        "resume_chars": p.get("resume_chars"),
        "years_experience": profile and float(profile["years_experience"]),
        "updated_at": p.get("updated_at"),
        "suggested_keywords": p.get("suggested_keywords", []),
        "keywords": p.get("keywords", []),
        "locations": p.get("locations", []),
        "job_types": p.get("job_types", ["full_time"]),
        "companies": companies,
        "scoring": user["id"] in _running,
        # The choices the page offers, so it never hard-codes them.
        "options": {"locations": LOCATION_OPTIONS, "job_types": JOB_TYPES},
    }


def _suggest(conn, user_id, resume_text, years, replace_keywords):
    """Ask Gemini for keyword suggestions and save them. Returns (keywords,
    warning). A Gemini outage must not fail the upload, so errors become a
    warning and the user can retry with "Suggest again"."""
    try:
        suggestions = suggest_keywords(resume_text, years)
    except Exception as e:
        print(f"[warn] keyword suggestions failed: {type(e).__name__}: {e}")
        return [], "Couldn't get keyword suggestions right now (Gemini is busy). Try 'Suggest again'."
    db.save_suggestions(conn, user_id, suggestions, replace_keywords)
    return suggestions, None


@app.post("/api/resume")
async def upload_resume(file: UploadFile = File(...), years_experience: float = Form(...),
                        user=Depends(current_user)):
    if not 0 <= years_experience <= 50:
        raise HTTPException(400, "Years of experience must be between 0 and 50.")
    data = await file.read()
    try:
        text = extract_text(file.filename or "", data)
    except ResumeError as e:
        raise HTTPException(400, str(e))
    conn = db.connect()
    db.save_profile(conn, user["id"], user["email"], text, file.filename, years_experience)
    suggestions, warning = _suggest(conn, user["id"], text, years_experience, replace_keywords=True)
    conn.close()
    return {"resume_chars": len(text), "suggested_keywords": suggestions, "warning": warning}


@app.post("/api/keywords/suggest")
def resuggest(user=Depends(current_user)):
    conn = db.connect()
    profile = _profile_or_400(conn, user["id"])
    # A user with no keywords yet (e.g. from before suggestions existed) gets
    # them as keywords; otherwise only the suggestion list is refreshed.
    suggestions, warning = _suggest(conn, user["id"], profile["resume_text"],
                                    float(profile["years_experience"]),
                                    replace_keywords=not profile["keywords"])
    conn.close()
    if warning:
        raise HTTPException(503, warning)
    return {"suggested_keywords": suggestions}


class Preferences(BaseModel):
    keywords: list[str]
    locations: list[str]
    job_types: list[str]


def _clean_keywords(keywords):
    seen, out = set(), []
    for k in keywords:
        k = " ".join(k.split())
        if not k:
            continue
        if len(k) > MAX_KEYWORD_CHARS:
            raise HTTPException(400, f'"{k[:20]}..." is too long (max {MAX_KEYWORD_CHARS} characters).')
        if k.lower() not in seen:
            seen.add(k.lower())
            out.append(k)
    if not out:
        raise HTTPException(400, "Keep at least one keyword.")
    if len(out) > MAX_USER_KEYWORDS:
        raise HTTPException(400, f"At most {MAX_USER_KEYWORDS} keywords.")
    return out


@app.put("/api/preferences")
def save_preferences(prefs: Preferences, user=Depends(current_user)):
    keywords = _clean_keywords(prefs.keywords)
    bad = set(prefs.locations) - set(LOCATION_OPTIONS)
    if bad:
        raise HTTPException(400, f"Unknown location: {sorted(bad)[0]}")
    job_types = list(dict.fromkeys(prefs.job_types))
    if not job_types or set(job_types) - set(JOB_TYPES):
        raise HTTPException(400, "Pick Full-time, Internship, or both.")
    conn = db.connect()
    _profile_or_400(conn, user["id"])
    db.save_preferences(conn, user["id"], keywords, list(dict.fromkeys(prefs.locations)), job_types)
    conn.close()
    return {"keywords": keywords}


class CompanyName(BaseModel):
    name: str


@app.post("/api/companies", status_code=201)
def follow_company(body: CompanyName, user=Depends(current_user)):
    name = " ".join(body.name.split())
    if not 2 <= len(name) <= 60:
        raise HTTPException(400, "Enter a company name (2-60 characters).")
    conn = db.connect()
    if db.recent_lookup_count(conn, user["id"]) >= LOOKUPS_PER_HOUR:
        conn.close()
        raise HTTPException(429, "Too many company lookups - try again in an hour.")

    company = db.find_company(conn, name)  # already tracked for someone: no lookup needed
    key = company and company["key"]
    if not key:
        found = detect_company(name)       # probes every supported job board (~5-10 s)
        if found:
            key = db.add_company(conn, name, found["source"], found["slug"], user["id"],
                                 found["job_count"])
    db.log_company_lookup(conn, user["id"], name, key)
    if not key:
        conn.close()
        raise HTTPException(404, f"{name} isn't supported yet: we couldn't find a public job "
                                 "board for it. We've noted it so we can add more sources.")
    db.follow_company(conn, user["id"], key)
    companies = _companies(conn, user["id"])
    conn.close()
    return {"companies": companies}


@app.delete("/api/companies/{key}")
def unfollow_company(key: str, user=Depends(current_user)):
    conn = db.connect()
    db.unfollow_company(conn, user["id"], key)
    companies = _companies(conn, user["id"])
    conn.close()
    return {"companies": companies}


def _score_in_background(user_id):
    try:
        run(user_ids=[user_id])
    finally:
        with _running_lock:
            _running.discard(user_id)


@app.post("/api/score", status_code=202)
def score_now(background: BackgroundTasks, user=Depends(current_user)):
    conn = db.connect()
    _profile_or_400(conn, user["id"])
    conn.close()
    with _running_lock:
        if user["id"] in _running:
            raise HTTPException(409, "Already scoring - results appear as they come in.")
        _running.add(user["id"])
    background.add_task(_score_in_background, user["id"])
    return {"status": "started"}


@app.get("/api/matches")
def matches(user=Depends(current_user)):
    """Scored jobs that fit the user's CURRENT filters (the same job_fits the
    pipeline uses). Changing filters never deletes scores; it only hides or
    shows them, so ticking a location back brings its jobs straight back."""
    conn = db.connect()
    profile = db.get_profile(conn, user["id"])
    rows = db.get_matches(conn, user["id"]) if profile else []
    conn.close()
    shown = [r for r in rows if job_fits(r, profile["keywords"], profile["locations"],
                                         profile["job_types"], float(profile["years_experience"]))]
    return {
        "hidden_by_filters": len(rows) - len(shown),
        "matches": [{
            "match_score": r["match_score"],
            "skills_fit": r["skills_fit"],
            "years_required": r["years_required"],
            "title": r["title"], "company": r["company"], "location": r["location"],
            "url": r["url"],
            "posted_at": r["posted_at"] and r["posted_at"].date().isoformat(),
            "employment_type": r["employment_type"],
            "city_tags": r["city_tags"] or [],
            "is_preferred": r["is_preferred"],
            "summary": r["result"].get("summary"),
            "matching_skills": r["result"].get("matching_skills", []),
            "missing_skills": r["result"].get("missing_skills", []),
            "resume_tweaks": r["result"].get("resume_tweaks", []),
        } for r in shown],
    }


if __name__ == "__main__":
    uvicorn.run("app:app", host="127.0.0.1", port=8000, reload=False)

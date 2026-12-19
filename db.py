"""
db.py - JobScout's memory, in Postgres hosted on Supabase.

Tables:
- jobs             shared: every posting some user's filters matched
- companies        shared: job boards we fetch (seeded from scraper.COMPANIES)
- profiles         one per user: resume text, years, search preferences
- matches          one per (user, job): that user's score for that job

Users themselves live in Supabase Auth (auth.users); per-user rows point at
them and are deleted with them (ON DELETE CASCADE).

Dedupe is per user: a job is scored once per user, ever. A failed Gemini call
saves nothing, so that job is retried on the next run.

Connection: DATABASE_URL in .env (Supabase -> Connect -> "Session pooler").
We use plain SQL through psycopg, so the same code works on any Postgres.

    python db.py    # row counts per table
"""

import os
import sys
from pathlib import Path

import psycopg
from dotenv import load_dotenv
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from scraper import city_tags, employment_type, seed_companies

load_dotenv(Path(__file__).parent / ".env")

TABLES = ["jobs", "companies", "profiles", "matches"]

SCHEMA = """
CREATE TABLE IF NOT EXISTS companies (
    key            TEXT PRIMARY KEY,        -- "<source>:<slug>", e.g. "ashby:notion"
    name           TEXT NOT NULL,
    source         TEXT NOT NULL,
    slug           TEXT NOT NULL,
    added_by       UUID REFERENCES auth.users(id) ON DELETE SET NULL,  -- NULL = seed list
    active         BOOLEAN NOT NULL DEFAULT TRUE,
    last_job_count INTEGER,
    created_at     TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS jobs (
    id             TEXT PRIMARY KEY,        -- "<source>:<board id>", e.g. "lever:3f2a..."
    source         TEXT NOT NULL,
    title          TEXT NOT NULL,
    company        TEXT NOT NULL,
    location       TEXT,
    url            TEXT,
    description    TEXT,
    posted_at      TIMESTAMPTZ
);
ALTER TABLE jobs ADD COLUMN IF NOT EXISTS first_seen_at   TIMESTAMPTZ NOT NULL DEFAULT now();
ALTER TABLE jobs ADD COLUMN IF NOT EXISTS company_key     TEXT;
ALTER TABLE jobs ADD COLUMN IF NOT EXISTS employment_type TEXT;   -- full_time | intern
ALTER TABLE jobs ADD COLUMN IF NOT EXISTS city_tags       TEXT[]; -- bangalore, ncr, remote, ...

CREATE TABLE IF NOT EXISTS profiles (
    user_id          UUID PRIMARY KEY REFERENCES auth.users(id) ON DELETE CASCADE,
    email            TEXT,
    resume_text      TEXT NOT NULL,
    resume_file_name TEXT,
    years_experience NUMERIC(4,1) NOT NULL DEFAULT 0,
    updated_at       TIMESTAMPTZ NOT NULL DEFAULT now()
);
ALTER TABLE profiles ADD COLUMN IF NOT EXISTS suggested_keywords TEXT[] NOT NULL DEFAULT '{}';
ALTER TABLE profiles ADD COLUMN IF NOT EXISTS keywords           TEXT[] NOT NULL DEFAULT '{}';
ALTER TABLE profiles ADD COLUMN IF NOT EXISTS locations          TEXT[] NOT NULL DEFAULT '{}';  -- empty = anywhere in India
ALTER TABLE profiles ADD COLUMN IF NOT EXISTS job_types          TEXT[] NOT NULL DEFAULT '{full_time}';

CREATE TABLE IF NOT EXISTS matches (
    user_id        UUID NOT NULL REFERENCES profiles(user_id) ON DELETE CASCADE,
    job_id         TEXT NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
    match_score    INTEGER NOT NULL,
    skills_fit     INTEGER,
    years_required INTEGER,
    result         JSONB,                   -- full matcher output (queryable JSON)
    scored_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    alerted        BOOLEAN NOT NULL DEFAULT FALSE,  -- set by the alert step (later)
    PRIMARY KEY (user_id, job_id)
);
CREATE INDEX IF NOT EXISTS matches_user_score ON matches (user_id, match_score DESC);

-- Supabase exposes tables in "public" through its REST API, using the public
-- anon key the website ships with. RLS on + no policies = that API can't
-- read or write these tables at all. Only our backend (the table owner,
-- connecting with DATABASE_URL) can.
ALTER TABLE jobs            ENABLE ROW LEVEL SECURITY;
ALTER TABLE companies       ENABLE ROW LEVEL SECURITY;
ALTER TABLE profiles        ENABLE ROW LEVEL SECURITY;
ALTER TABLE matches         ENABLE ROW LEVEL SECURITY;
"""

_schema_ready = False  # run the DDL once per process, not on every connection


def connect():
    """Open a connection to Supabase, creating/updating the tables on first use."""
    global _schema_ready
    url = os.getenv("DATABASE_URL")
    if not url:
        raise RuntimeError(
            "DATABASE_URL is missing - add your Supabase connection string to .env "
            "(Supabase dashboard -> Connect -> Session pooler).")
    conn = psycopg.connect(
        url,
        row_factory=dict_row,      # rows behave like dicts: row["title"]
        connect_timeout=10,
        prepare_threshold=None,    # Supabase's pooler can't handle prepared statements
    )
    if not _schema_ready:
        conn.execute(SCHEMA)
        _seed(conn)
        conn.commit()
        _schema_ready = True
    return conn


def _seed(conn):
    """Seed companies from scraper.COMPANIES, and fill the new job columns
    for rows stored before they existed. Both are no-ops once done."""
    with conn.cursor() as cur:
        cur.executemany(
            """INSERT INTO companies (key, name, source, slug) VALUES (%s, %s, %s, %s)
               ON CONFLICT (key) DO NOTHING""",
            [(f"{source}:{slug}", name, source, slug) for name, source, slug in seed_companies()])
    conn.execute(
        """UPDATE jobs SET company_key = c.key FROM companies c
           WHERE jobs.company_key IS NULL AND jobs.company = c.name AND jobs.source = c.source""")
    old = conn.execute("SELECT id, title, location FROM jobs WHERE city_tags IS NULL").fetchall()
    with conn.cursor() as cur:
        cur.executemany(
            "UPDATE jobs SET city_tags = %s, employment_type = %s WHERE id = %s",
            [(city_tags(r["location"] or ""), employment_type(r["title"]), r["id"]) for r in old])


# ---------------------------------------------------------------------------
# Companies (shared)
# ---------------------------------------------------------------------------

def active_companies(conn):
    """Boards the fetch node pulls, as (name, source, slug)."""
    return [(r["name"], r["source"], r["slug"]) for r in conn.execute(
        "SELECT name, source, slug FROM companies WHERE active ORDER BY name")]


def update_company_job_counts(conn, counts):
    """counts: {company_key: number of postings fetched this run}."""
    with conn.cursor() as cur:
        cur.executemany("UPDATE companies SET last_job_count = %s WHERE key = %s",
                        [(n, key) for key, n in counts.items()])
    conn.commit()


# ---------------------------------------------------------------------------
# Jobs (shared)
# ---------------------------------------------------------------------------

def upsert_jobs(conn, jobs):
    """Store matched postings once for everyone; refresh their details."""
    with conn.cursor() as cur:
        cur.executemany(
            """INSERT INTO jobs (id, source, title, company, location, url, description,
                                 posted_at, company_key, employment_type, city_tags)
               VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
               ON CONFLICT (id) DO UPDATE SET
                 title = EXCLUDED.title, location = EXCLUDED.location,
                 url = EXCLUDED.url, description = EXCLUDED.description,
                 company_key = EXCLUDED.company_key,
                 employment_type = EXCLUDED.employment_type, city_tags = EXCLUDED.city_tags""",
            [(j["id"], j["source"], j["title"], j["company"], j["location"], j["url"],
              j["description"], j["posted_at"], j["company_key"], j["employment_type"],
              j["city_tags"]) for j in jobs],
        )
    conn.commit()


# ---------------------------------------------------------------------------
# Profiles (one per user)
# ---------------------------------------------------------------------------

def save_profile(conn, user_id, email, resume_text, file_name, years_experience):
    """Create or replace a user's resume. Their old scores were made against
    the old resume, so they're deleted and every job gets re-scored.
    Locations and job types are kept; the job titles are re-suggested."""
    conn.execute(
        """INSERT INTO profiles (user_id, email, resume_text, resume_file_name, years_experience)
           VALUES (%s, %s, %s, %s, %s)
           ON CONFLICT (user_id) DO UPDATE SET
             email = EXCLUDED.email, resume_text = EXCLUDED.resume_text,
             resume_file_name = EXCLUDED.resume_file_name,
             years_experience = EXCLUDED.years_experience, updated_at = now()""",
        (user_id, email, resume_text, file_name, years_experience),
    )
    conn.execute("DELETE FROM matches WHERE user_id = %s", (user_id,))
    conn.commit()


def save_keywords(conn, user_id, keywords):
    """The job titles searched for: Gemini's suggestions from the resume."""
    conn.execute("UPDATE profiles SET suggested_keywords = %s, keywords = %s WHERE user_id = %s",
                 (keywords, keywords, user_id))
    conn.commit()


def save_preferences(conn, user_id, years_experience, locations, job_types):
    """Changing filters keeps existing scores (same resume); the matches
    page just shows the ones that fit the new filters."""
    conn.execute(
        """UPDATE profiles SET years_experience = %s, locations = %s, job_types = %s
           WHERE user_id = %s""",
        (years_experience, locations, job_types, user_id))
    conn.commit()


def rescale_matches(conn, user_id, score_fn):
    """Recompute every match score after the user's years of experience change.
    Gemini's judgements (skills_fit, years_required) don't depend on the years,
    so only the code-side formula is re-run: no LLM calls."""
    rows = conn.execute("SELECT job_id, skills_fit, years_required FROM matches WHERE user_id = %s",
                        (user_id,)).fetchall()
    for r in rows:
        score = score_fn(r["skills_fit"], r["years_required"])
        conn.execute(
            """UPDATE matches SET match_score = %s,
                      result = jsonb_set(result, '{match_score}', to_jsonb(%s::int))
               WHERE user_id = %s AND job_id = %s""",
            (score, score, user_id, r["job_id"]))
    conn.commit()


def get_profile(conn, user_id):
    return conn.execute(
        """SELECT user_id, email, resume_file_name, years_experience, updated_at,
                  length(resume_text) AS resume_chars, resume_text,
                  suggested_keywords, keywords, locations, job_types
           FROM profiles WHERE user_id = %s""", (user_id,)).fetchone()


def users_to_score(conn, user_ids=None):
    """Profiles with a resume, with their preferences.
    user_ids=None means everyone (the scheduled run)."""
    sql = """SELECT user_id, email, resume_text, years_experience,
                    keywords, locations, job_types
             FROM profiles"""
    rows = (conn.execute(sql + " WHERE user_id = ANY(%s)", (list(user_ids),))
            if user_ids else conn.execute(sql))
    return [{**r, "user_id": str(r["user_id"]), "years_experience": float(r["years_experience"])}
            for r in rows]


# ---------------------------------------------------------------------------
# Matches (one per user per job)
# ---------------------------------------------------------------------------

def scored_job_ids(conn, user_id):
    """Job ids this user already has a score for (their personal dedupe)."""
    return {r["job_id"] for r in
            conn.execute("SELECT job_id FROM matches WHERE user_id = %s", (user_id,))}


def save_match(conn, user_id, job_id, match):
    conn.execute(
        """INSERT INTO matches (user_id, job_id, match_score, skills_fit, years_required, result)
           VALUES (%s, %s, %s, %s, %s, %s)
           ON CONFLICT (user_id, job_id) DO UPDATE SET
             match_score = EXCLUDED.match_score, skills_fit = EXCLUDED.skills_fit,
             years_required = EXCLUDED.years_required, result = EXCLUDED.result,
             scored_at = now()""",
        (user_id, job_id, match["match_score"], match["skills_fit"],
         match["years_required"], Jsonb(match)),
    )
    conn.commit()


def get_matches(conn, user_id):
    """All of a user's scored jobs with job details, best first.
    app.py filters them to the user's current preferences."""
    return conn.execute(
        """SELECT m.match_score, m.skills_fit, m.years_required, m.result, m.scored_at,
                  j.title, j.company, j.location, j.url, j.posted_at,
                  j.employment_type, j.city_tags
           FROM matches m
           JOIN jobs j ON j.id = m.job_id
           WHERE m.user_id = %s
           ORDER BY m.match_score DESC, j.posted_at DESC""",
        (user_id,)).fetchall()


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    conn = connect()
    for table in TABLES:
        n = conn.execute(f"SELECT COUNT(*) AS n FROM {table}").fetchone()["n"]
        rls = conn.execute("SELECT relrowsecurity FROM pg_class WHERE relname = %s",
                           (table,)).fetchone()["relrowsecurity"]
        print(f"  {table:<16} {n:>5} rows   RLS {'on' if rls else 'OFF'}")
    conn.close()

"""
db.py - JobScout's memory, in Postgres hosted on Supabase.

Tables:
- jobs             shared: every posting some user's filters matched
- companies        shared: job boards we fetch (seeded + added by users)
- profiles         one per user: resume text, years, search preferences
- user_companies   which companies each user follows ("preferred")
- matches          one per (user, job): that user's score for that job
- company_lookups  every "add a company" attempt; found_key NULL = not
                   supported yet, which tells us which sources to add next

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

TABLES = ["jobs", "companies", "profiles", "user_companies", "matches", "company_lookups"]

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

CREATE TABLE IF NOT EXISTS user_companies (
    user_id     UUID NOT NULL REFERENCES auth.users(id) ON DELETE CASCADE,
    company_key TEXT NOT NULL REFERENCES companies(key) ON DELETE CASCADE,
    added_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (user_id, company_key)
);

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

CREATE TABLE IF NOT EXISTS company_lookups (
    id          BIGSERIAL PRIMARY KEY,
    user_id     UUID REFERENCES auth.users(id) ON DELETE SET NULL,
    name        TEXT NOT NULL,
    found_key   TEXT,                       -- NULL = not on any supported job board
    looked_up_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Supabase exposes tables in "public" through its REST API, using the public
-- anon key the website ships with. RLS on + no policies = that API can't
-- read or write these tables at all. Only our backend (the table owner,
-- connecting with DATABASE_URL) can.
ALTER TABLE jobs            ENABLE ROW LEVEL SECURITY;
ALTER TABLE companies       ENABLE ROW LEVEL SECURITY;
ALTER TABLE profiles        ENABLE ROW LEVEL SECURITY;
ALTER TABLE user_companies  ENABLE ROW LEVEL SECURITY;
ALTER TABLE matches         ENABLE ROW LEVEL SECURITY;
ALTER TABLE company_lookups ENABLE ROW LEVEL SECURITY;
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


def find_company(conn, name):
    """An already-tracked company with this name (case-insensitive), or None."""
    return conn.execute(
        "SELECT * FROM companies WHERE lower(name) = lower(%s) AND active LIMIT 1",
        (name.strip(),)).fetchone()


def add_company(conn, name, source, slug, user_id, job_count):
    """Start tracking a board for everyone. Returns its key."""
    key = f"{source}:{slug}"
    conn.execute(
        """INSERT INTO companies (key, name, source, slug, added_by, last_job_count)
           VALUES (%s, %s, %s, %s, %s, %s)
           ON CONFLICT (key) DO UPDATE SET active = TRUE""",
        (key, name.strip(), source, slug, user_id, job_count))
    conn.commit()
    return key


def update_company_job_counts(conn, counts):
    """counts: {company_key: number of postings fetched this run}."""
    with conn.cursor() as cur:
        cur.executemany("UPDATE companies SET last_job_count = %s WHERE key = %s",
                        [(n, key) for key, n in counts.items()])
    conn.commit()


def log_company_lookup(conn, user_id, name, found_key):
    conn.execute("INSERT INTO company_lookups (user_id, name, found_key) VALUES (%s, %s, %s)",
                 (user_id, name.strip(), found_key))
    conn.commit()


def recent_lookup_count(conn, user_id, hours=1):
    return conn.execute(
        """SELECT COUNT(*) AS n FROM company_lookups
           WHERE user_id = %s AND looked_up_at > now() - make_interval(hours => %s)""",
        (user_id, hours)).fetchone()["n"]


# ---------------------------------------------------------------------------
# A user's preferred companies
# ---------------------------------------------------------------------------

def follow_company(conn, user_id, company_key):
    conn.execute("INSERT INTO user_companies (user_id, company_key) VALUES (%s, %s) "
                 "ON CONFLICT DO NOTHING", (user_id, company_key))
    conn.commit()


def unfollow_company(conn, user_id, company_key):
    conn.execute("DELETE FROM user_companies WHERE user_id = %s AND company_key = %s",
                 (user_id, company_key))
    conn.commit()


def followed_companies(conn, user_id):
    return conn.execute(
        """SELECT c.key, c.name, c.source, c.last_job_count
           FROM user_companies uc JOIN companies c ON c.key = uc.company_key
           WHERE uc.user_id = %s ORDER BY uc.added_at""", (user_id,)).fetchall()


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
    Search preferences (keywords, locations, job types) are kept."""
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


def save_suggestions(conn, user_id, suggestions, replace_keywords):
    """Store Gemini's keyword suggestions. After a new resume upload
    (replace_keywords=True) they also become the user's keywords, and the user
    removes the ones that don't fit. A refresh only updates the suggestions,
    so the user's own edits are kept."""
    if replace_keywords:
        conn.execute("UPDATE profiles SET suggested_keywords = %s, keywords = %s WHERE user_id = %s",
                     (suggestions, suggestions, user_id))
    else:
        conn.execute("UPDATE profiles SET suggested_keywords = %s WHERE user_id = %s",
                     (suggestions, user_id))
    conn.commit()


def save_preferences(conn, user_id, keywords, locations, job_types):
    """Changing filters keeps existing scores (same resume); the matches
    page just shows the ones that fit the new filters."""
    conn.execute(
        "UPDATE profiles SET keywords = %s, locations = %s, job_types = %s WHERE user_id = %s",
        (keywords, locations, job_types, user_id))
    conn.commit()


def get_profile(conn, user_id):
    return conn.execute(
        """SELECT user_id, email, resume_file_name, years_experience, updated_at,
                  length(resume_text) AS resume_chars, resume_text,
                  suggested_keywords, keywords, locations, job_types
           FROM profiles WHERE user_id = %s""", (user_id,)).fetchone()


def users_to_score(conn, user_ids=None):
    """Profiles with a resume, with their preferences and followed companies.
    user_ids=None means everyone (the scheduled run)."""
    sql = """SELECT p.user_id, p.email, p.resume_text, p.years_experience,
                    p.keywords, p.locations, p.job_types,
                    COALESCE(array_agg(uc.company_key) FILTER (WHERE uc.company_key IS NOT NULL),
                             '{}') AS preferred
             FROM profiles p LEFT JOIN user_companies uc ON uc.user_id = p.user_id
             WHERE_CLAUSE
             GROUP BY p.user_id"""
    # (str.replace, not .format: the SQL itself contains '{}')
    rows = (conn.execute(sql.replace("WHERE_CLAUSE", "WHERE p.user_id = ANY(%s)"), (list(user_ids),))
            if user_ids else conn.execute(sql.replace("WHERE_CLAUSE", "")))
    return [{**r, "user_id": str(r["user_id"]), "years_experience": float(r["years_experience"]),
             "preferred": set(r["preferred"])} for r in rows]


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
    """All of a user's scored jobs with job details, preferred companies first,
    then by score. app.py filters them to the user's current preferences."""
    return conn.execute(
        """SELECT m.match_score, m.skills_fit, m.years_required, m.result, m.scored_at,
                  j.title, j.company, j.location, j.url, j.posted_at,
                  j.employment_type, j.city_tags,
                  (uc.company_key IS NOT NULL) AS is_preferred
           FROM matches m
           JOIN jobs j ON j.id = m.job_id
           LEFT JOIN user_companies uc ON uc.user_id = m.user_id AND uc.company_key = j.company_key
           WHERE m.user_id = %s
           ORDER BY is_preferred DESC, m.match_score DESC, j.posted_at DESC""",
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

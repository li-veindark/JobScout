"""
db.py - JobScout's memory: one Postgres table (hosted on Supabase) of every
job it has scored.

Why it matters:
- Dedupe: a job is scored once, ever. Re-runs only pay Gemini for NEW jobs.
- History: every score is kept, so later we can answer "how many jobs did I
  see this week, and how many were strong matches?" with plain SQL - from
  Python, or from the Supabase dashboard's Table Editor / SQL Editor.

Only jobs that were actually scored are saved. A job whose Gemini call failed
(e.g. a 503) stays "new" and is retried on the next run.

Connection: DATABASE_URL in .env, the Postgres connection string from
Supabase (Project -> Connect -> "Session pooler"). We talk plain SQL through
psycopg rather than the supabase-py REST client, so the same code would work
on any Postgres.

    python db.py                  # row count + top 10 by score
    python db.py --import-sqlite  # one-time copy of data/jobscout.db into Supabase
"""

import json
import os
import sqlite3
import sys
from pathlib import Path

import psycopg
from dotenv import load_dotenv
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

load_dotenv(Path(__file__).parent / ".env")

OLD_SQLITE_PATH = Path(__file__).parent / "data" / "jobscout.db"

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id             TEXT PRIMARY KEY,        -- "<source>:<board id>", e.g. "lever:3f2a..."
    source         TEXT NOT NULL,
    title          TEXT NOT NULL,
    company        TEXT NOT NULL,
    location       TEXT,
    url            TEXT,
    description    TEXT,
    posted_at      TIMESTAMPTZ,
    scored_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    match_score    INTEGER,
    skills_fit     INTEGER,
    years_required INTEGER,
    result         JSONB,                   -- full matcher output (queryable JSON)
    alerted        BOOLEAN NOT NULL DEFAULT FALSE  -- set by the Telegram step (block 5)
);
-- Supabase exposes tables in "public" through its REST API. With RLS on and
-- no policies, that API can't read or write this table at all; our direct
-- connection (as the table owner) is unaffected.
ALTER TABLE jobs ENABLE ROW LEVEL SECURITY;
"""


def connect():
    """Open a connection to Supabase, creating the table on first use."""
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
    conn.execute(SCHEMA)
    conn.commit()
    return conn


def seen_ids(conn):
    """Every job id already scored, as a set (fast `in` checks)."""
    return {row["id"] for row in conn.execute("SELECT id FROM jobs")}


def save_result(conn, job, match):
    """Store one scored job (insert, or update if it was scored before)."""
    conn.execute(
        """INSERT INTO jobs
             (id, source, title, company, location, url, description,
              posted_at, match_score, skills_fit, years_required, result)
           VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
           ON CONFLICT (id) DO UPDATE SET
             match_score = EXCLUDED.match_score,
             skills_fit = EXCLUDED.skills_fit,
             years_required = EXCLUDED.years_required,
             result = EXCLUDED.result,
             scored_at = now()""",
        (job["id"], job["source"], job["title"], job["company"],
         job["location"], job["url"], job["description"], job["posted_at"],
         match["match_score"], match["skills_fit"], match["years_required"],
         Jsonb(match)),
    )
    conn.commit()


def import_from_sqlite(conn, path=OLD_SQLITE_PATH):
    """One-time migration: copy rows from the old local SQLite file.
    Safe to re-run: ids already in Supabase are left alone."""
    if not Path(path).exists():
        print(f"No SQLite file at {path} - nothing to import.")
        return
    old = sqlite3.connect(path)
    old.row_factory = sqlite3.Row
    rows = old.execute("SELECT * FROM jobs").fetchall()
    old.close()
    with conn.cursor() as cur:
        cur.executemany(
            """INSERT INTO jobs
                 (id, source, title, company, location, url, description, posted_at,
                  scored_at, match_score, skills_fit, years_required, result, alerted)
               VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
               ON CONFLICT (id) DO NOTHING""",
            [(r["id"], r["source"], r["title"], r["company"], r["location"],
              r["url"], r["description"], r["posted_at"], r["scored_at"],
              r["match_score"], r["skills_fit"], r["years_required"],
              Jsonb(json.loads(r["result_json"])), bool(r["alerted"]))
             for r in rows],
        )
    conn.commit()
    print(f"Imported {len(rows)} rows from {Path(path).name} (existing ids skipped).")


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    conn = connect()
    if "--import-sqlite" in sys.argv:
        import_from_sqlite(conn)
    total = conn.execute("SELECT COUNT(*) AS n FROM jobs").fetchone()["n"]
    print(f"{total} jobs stored in Supabase ({conn.info.host})\n")
    for r in conn.execute("""SELECT match_score, title, company, scored_at
                             FROM jobs ORDER BY match_score DESC LIMIT 10"""):
        print(f"  [{r['match_score']:>3}] {r['title']} @ {r['company']}  "
              f"(scored {r['scored_at']:%Y-%m-%d})")
    conn.close()

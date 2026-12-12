"""
db.py - JobScout's memory: one SQLite table of every job it has scored.

Why it matters:
- Dedupe: a job is scored once, ever. Re-runs only pay Gemini for NEW jobs.
- History: every score is kept, so later we can answer "how many jobs did I
  see this week, and how many were strong matches?" with plain SQL.

Only jobs that were actually scored are saved. A job whose Gemini call failed
(e.g. a 503) stays "new" and is retried on the next run.

Run it on its own to see what's stored:
    python db.py
"""

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

DB_PATH = Path(__file__).parent / "data" / "jobscout.db"

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id             TEXT PRIMARY KEY,   -- "<source>:<board id>", e.g. "lever:3f2a..."
    source         TEXT,
    title          TEXT,
    company        TEXT,
    location       TEXT,
    url            TEXT,
    description    TEXT,
    posted_at      TEXT,               -- ISO 8601, UTC
    scored_at      TEXT,               -- ISO 8601, UTC
    match_score    INTEGER,
    skills_fit     INTEGER,
    years_required INTEGER,
    result_json    TEXT,               -- full matcher output
    alerted        INTEGER DEFAULT 0   -- set by the Telegram step (block 5)
);
"""


def connect(path=DB_PATH):
    """Open the database, creating the file and table on first use."""
    Path(path).parent.mkdir(exist_ok=True)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row  # rows behave like dicts: row["title"]
    conn.execute(SCHEMA)
    return conn


def seen_ids(conn):
    """Every job id already scored, as a set (fast `in` checks)."""
    return {row["id"] for row in conn.execute("SELECT id FROM jobs")}


def save_result(conn, job, match):
    """Store one scored job. Committed straight away, so Ctrl+C loses nothing."""
    with conn:  # commits on success, rolls back on error
        conn.execute(
            """INSERT OR REPLACE INTO jobs
               (id, source, title, company, location, url, description,
                posted_at, scored_at, match_score, skills_fit, years_required,
                result_json)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (job["id"], job["source"], job["title"], job["company"],
             job["location"], job["url"], job["description"],
             job["posted_at"].isoformat(),
             datetime.now(timezone.utc).isoformat(timespec="seconds"),
             match["match_score"], match["skills_fit"], match["years_required"],
             json.dumps(match, ensure_ascii=False)),
        )


if __name__ == "__main__":
    conn = connect()
    total = conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]
    print(f"{total} jobs stored in {DB_PATH}\n")
    for r in conn.execute("""SELECT match_score, title, company, scored_at
                             FROM jobs ORDER BY match_score DESC LIMIT 10"""):
        print(f"  [{r['match_score']:>3}] {r['title']} @ {r['company']}  "
              f"(scored {r['scored_at'][:10]})")

"""
graph.py - JobScout as a LangGraph agent workflow, for many users.

    START -> fetch -> prefilter --(nothing in India / recent)--> END
                          |
                          v
                     load_users --(no users)--> END
                          |
                          v
                     match_users --(nothing new for anyone)--> END
                          |
                          v
                     hydrate -> store_jobs -> score -> END

Shared work runs ONCE per run: fetching every tracked company's board and
the rules that are the same for everyone (India, recent). Everything else is
per user: their keywords, locations, job types and seniority decide which
jobs they get; their preferred companies' jobs go first and skip the cap.

Each node reads the shared State and returns ONLY the keys it changes.
Scores are saved the moment they arrive, so the website shows results while
a run is still going, and a crash or Ctrl+C loses nothing.

    python graph.py    # print the graph as a Mermaid diagram
"""

import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from operator import or_
from typing import Annotated, TypedDict

from langgraph.graph import END, START, StateGraph

import db
from matcher import match_job
from scraper import (MAX_JOBS, fetch_all_jobs, fetch_description, job_fits,
                     rank_and_cap, reject_reason)

ALERT_THRESHOLD = 70  # match_score at or above this = a top match
PREFERRED_CAP = 50    # preferred-company jobs per user per run (safety limit on Gemini use)
PAUSE_SECONDS = 1     # small gap between Gemini calls, to be gentle on rate limits
RETRY_PASS_DELAY = 20 # wait before giving failed jobs a second chance


# ---------------------------------------------------------------------------
# State - the one object every node reads from and writes to
# ---------------------------------------------------------------------------

class State(TypedDict, total=False):
    user_ids: list[str] | None  # input: score only these users (None = everyone)
    raw_jobs: list[dict]        # fetch: every posting from every tracked board
    candidates: list[dict]      # prefilter: in India and recent (shared by all users)
    users: list[dict]           # load_users: profiles + preferences + followed companies
    per_user: dict              # match_users/hydrate: {user_id: [jobs to score]}
    scored: list[dict]          # score: [{"user_id", "job", "match"}, ...]
    top_matches: list[dict]     # score: the subset with match_score >= ALERT_THRESHOLD
    # Every node adds its own counts. The `or_` reducer MERGES the dicts
    # (a | b) instead of overwriting, so the stats build up across the run.
    stats: Annotated[dict, or_]


# ---------------------------------------------------------------------------
# Nodes
# ---------------------------------------------------------------------------

def fetch_node(state: State):
    conn = db.connect()
    companies = db.active_companies(conn)
    print(f"\n[fetch] pulling postings from {len(companies)} job boards...")
    jobs = fetch_all_jobs(companies)
    db.update_company_job_counts(conn, Counter(j["company_key"] for j in jobs))
    conn.close()
    return {"raw_jobs": jobs, "stats": {"fetched": len(jobs)}}


def prefilter_node(state: State):
    passed, reasons = [], Counter()
    for job in state["raw_jobs"]:
        reason = reject_reason(job)
        if reason:
            reasons[reason] += 1
        else:
            passed.append(job)
    dropped = ", ".join(f"{n} {r}" for r, n in reasons.most_common()) or "none"
    print(f"[prefilter] {len(passed)} in India and recent (dropped: {dropped})")
    return {"candidates": passed, "stats": {"passed_filter": len(passed)}}


def load_users_node(state: State):
    conn = db.connect()
    users = db.users_to_score(conn, state.get("user_ids"))
    conn.close()
    print(f"[load_users] {len(users)} user(s) with a resume")
    return {"users": users, "stats": {"users": len(users)}}


def match_users_node(state: State):
    """Each user's own job list: fits their filters, not scored before,
    preferred companies first (up to PREFERRED_CAP), then the newest
    MAX_JOBS from everywhere else."""
    conn = db.connect()
    per_user = {}
    for user in state["users"]:
        done = db.scored_job_ids(conn, user["user_id"])
        fits = [j for j in state["candidates"] if j["id"] not in done and job_fits(
            j, user["keywords"], user["locations"], user["job_types"], user["years_experience"])]
        preferred = [j for j in fits if j["company_key"] in user["preferred"]]
        general = [j for j in fits if j["company_key"] not in user["preferred"]]
        todo = rank_and_cap(preferred, PREFERRED_CAP) + rank_and_cap(general, MAX_JOBS)
        print(f"[match_users] {user['email']}: {len(fits)} fit, {len(todo)} to score "
              f"({min(len(preferred), PREFERRED_CAP)} from preferred companies)")
        if todo:
            per_user[user["user_id"]] = todo
    conn.close()
    return {"per_user": per_user,
            "stats": {"to_score": sum(len(v) for v in per_user.values())}}


def hydrate_node(state: State):
    """Some boards (SmartRecruiters) list jobs without a description. Fetch
    it now, only for jobs someone will actually score; drop any still empty."""
    unique = {j["id"]: j for jobs in state["per_user"].values() for j in jobs}
    missing = [j for j in unique.values() if not j["description"]]
    if missing:
        print(f"[hydrate] fetching {len(missing)} job description(s)...")

        def fill(job):
            try:
                fetch_description(job)  # updates the job dict in place
            except Exception as e:
                print(f"  [warn] no description for {job['title']}: {type(e).__name__}")

        with ThreadPoolExecutor(max_workers=6) as pool:
            list(pool.map(fill, missing))
    per_user = {uid: [j for j in jobs if j["description"]] for uid, jobs in state["per_user"].items()}
    return {"per_user": {uid: jobs for uid, jobs in per_user.items() if jobs}}


def store_jobs_node(state: State):
    # Matches point at jobs (foreign key), so jobs must exist before scoring.
    unique = {j["id"]: j for jobs in state["per_user"].values() for j in jobs}
    conn = db.connect()
    db.upsert_jobs(conn, list(unique.values()))
    conn.close()
    return {}


def _score_jobs(conn, user, jobs, scored):
    """Score each job for one user, saving as we go. Returns the failures."""
    failed = []
    for i, job in enumerate(jobs, start=1):
        print(f"  [{i}/{len(jobs)}] {job['title']} @ {job['company']}")
        try:
            match = match_job(job, user["resume_text"], user["years_experience"])
        except Exception as e:  # one bad job never kills the run
            print(f"    [warn] skipped - {type(e).__name__}: {str(e)[:120]}")
            failed.append(job)
            continue
        db.save_match(conn, user["user_id"], job["id"], match)
        scored.append({"user_id": user["user_id"], "job": job, "match": match})
        time.sleep(PAUSE_SECONDS)
    return failed


def score_node(state: State):
    scored, failed_total = [], 0
    users = {u["user_id"]: u for u in state["users"]}
    conn = db.connect()
    try:
        for user_id, todo in state["per_user"].items():
            user = users[user_id]
            print(f"\n[score] {user['email']}: {len(todo)} job(s)")
            failed = _score_jobs(conn, user, todo, scored)
            if failed:
                # Overload spikes are usually short; by now it has often passed.
                print(f"  Retrying {len(failed)} failed job(s) in {RETRY_PASS_DELAY}s...")
                time.sleep(RETRY_PASS_DELAY)
                failed = _score_jobs(conn, user, failed, scored)
            failed_total += len(failed)
    except KeyboardInterrupt:
        # Everything scored so far is already saved.
        print(f"\n  Interrupted - {len(scored)} score(s) already saved.")
    finally:
        conn.close()

    top = [s for s in scored if s["match"]["match_score"] >= ALERT_THRESHOLD]
    return {"scored": scored, "top_matches": top,
            "stats": {"scored": len(scored), "failed": failed_total, "top": len(top)}}


# ---------------------------------------------------------------------------
# Edges
# ---------------------------------------------------------------------------

def route_after_prefilter(state: State):
    return "load_users" if state["candidates"] else END


def route_after_load_users(state: State):
    return "match_users" if state["users"] else END


def route_after_match_users(state: State):
    """Nothing new for anyone -> stop before any detail fetches or Gemini calls."""
    return "hydrate" if state["per_user"] else END


def build_graph():
    g = StateGraph(State)
    for name, fn in [("fetch", fetch_node), ("prefilter", prefilter_node),
                     ("load_users", load_users_node), ("match_users", match_users_node),
                     ("hydrate", hydrate_node), ("store_jobs", store_jobs_node),
                     ("score", score_node)]:
        g.add_node(name, fn)

    g.add_edge(START, "fetch")
    g.add_edge("fetch", "prefilter")
    g.add_conditional_edges("prefilter", route_after_prefilter, ["load_users", END])
    g.add_conditional_edges("load_users", route_after_load_users, ["match_users", END])
    g.add_conditional_edges("match_users", route_after_match_users, ["hydrate", END])
    g.add_edge("hydrate", "store_jobs")
    g.add_edge("store_jobs", "score")
    g.add_edge("score", END)
    return g.compile()


def run(user_ids=None):
    """Run the whole graph once. user_ids=None scores every user."""
    return build_graph().invoke({"user_ids": user_ids, "stats": {}})


if __name__ == "__main__":
    print(build_graph().get_graph().draw_mermaid())

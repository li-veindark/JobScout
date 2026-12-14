"""
graph.py - JobScout as a LangGraph agent workflow.

    START -> fetch -> dedupe -> prefilter --(no candidates)--> END
                                    |
                                    v
                                  score -> save -> END

Each node is a small function: it reads the shared State and returns ONLY
the keys it changes. LangGraph merges that into the State and moves to the
next node. Cheap, rule-based steps run first, so Gemini only ever sees jobs
that are new AND relevant.

Blocks 5 and 6 of the build plan add two more nodes after score
(tweak + notify), routed by a conditional edge on top_matches.

Print the graph as a Mermaid diagram (paste into mermaid.live or a README):
    python graph.py
"""

import time
from collections import Counter
from operator import or_
from typing import Annotated, TypedDict

from langgraph.graph import END, START, StateGraph

import db
from matcher import match_job
from report import save_files, to_record
from scraper import MAX_JOBS, fetch_all_jobs, rank_and_cap, reject_reason

ALERT_THRESHOLD = 70  # match_score at or above this = a top match (alerts in block 5)
PAUSE_SECONDS = 1     # small gap between Gemini calls, to be gentle on rate limits
RETRY_PASS_DELAY = 20 # wait before giving failed jobs a second chance


# ---------------------------------------------------------------------------
# State - the one object every node reads from and writes to
# ---------------------------------------------------------------------------

class State(TypedDict, total=False):
    resume: str                # input: my resume text
    raw_jobs: list[dict]       # fetch: every posting from every board
    new_jobs: list[dict]       # dedupe: not scored on an earlier run
    candidates: list[dict]     # prefilter: passed the rules, ranked + capped
    scored: list[dict]         # score: [{"job": ..., "match": ...}, ...]
    top_matches: list[dict]    # score: the subset with match_score >= ALERT_THRESHOLD
    saved_files: list[str]     # save: paths of this run's JSON/CSV exports
    # Every node adds its own counts. The `or_` reducer MERGES the dicts
    # (a | b) instead of overwriting, so the stats build up across the run.
    stats: Annotated[dict, or_]


# ---------------------------------------------------------------------------
# Nodes
# ---------------------------------------------------------------------------

def fetch_node(state: State):
    print("\n[fetch] pulling postings from the job boards...")
    jobs = fetch_all_jobs()
    return {"raw_jobs": jobs, "stats": {"fetched": len(jobs)}}


def dedupe_node(state: State):
    conn = db.connect()
    seen = db.seen_ids(conn)
    conn.close()
    new = [j for j in state["raw_jobs"] if j["id"] not in seen]
    print(f"\n[dedupe] {len(new)} new, {len(state['raw_jobs']) - len(new)} already scored")
    return {"new_jobs": new, "stats": {"new": len(new)}}


def prefilter_node(state: State):
    passed, reasons = [], Counter()
    for job in state["new_jobs"]:
        reason = reject_reason(job)
        if reason:
            reasons[reason] += 1
        else:
            passed.append(job)
    # The cap comes AFTER dedupe, so it's spent on new jobs only. Jobs past
    # the cap aren't saved, so they're picked up on the next run.
    candidates = rank_and_cap(passed, MAX_JOBS)
    dropped = ", ".join(f"{n} {r}" for r, n in reasons.most_common()) or "none"
    print(f"[prefilter] {len(passed)} passed (dropped: {dropped})")
    if len(passed) > len(candidates):
        print(f"[prefilter] capped at {MAX_JOBS}; {len(passed) - len(candidates)} wait for the next run")
    return {"candidates": candidates,
            "stats": {"passed_filter": len(passed), "candidates": len(candidates)}}


def _score_all(jobs, resume, scored):
    """Score each job, appending successes to `scored`. Returns the failures."""
    failed = []
    for i, job in enumerate(jobs, start=1):
        print(f"  [{i}/{len(jobs)}] {job['title']} @ {job['company']}")
        try:
            scored.append({"job": job, "match": match_job(job, resume)})
        except Exception as e:  # one bad job never kills the run
            print(f"    [warn] skipped - {type(e).__name__}: {str(e)[:120]}")
            failed.append(job)
            continue
        time.sleep(PAUSE_SECONDS)
    return failed


def score_node(state: State):
    jobs = state["candidates"]
    print(f"\n[score] scoring {len(jobs)} jobs with Gemini...")
    scored, failed = [], []
    try:
        failed = _score_all(jobs, state["resume"], scored)
        if failed:
            # Overload spikes are usually short; by now it has often passed.
            print(f"\n  Retrying {len(failed)} failed job(s) in {RETRY_PASS_DELAY}s...")
            time.sleep(RETRY_PASS_DELAY)
            failed = _score_all(failed, state["resume"], scored)
    except KeyboardInterrupt:
        # Ctrl+C ends scoring early, but the graph still runs `save`,
        # so every job scored so far is kept.
        print(f"\n  Interrupted - keeping the {len(scored)} job(s) scored so far.")
    if failed:
        print(f"  {len(failed)} job(s) not scored; they'll be retried next run.")

    top = [s for s in scored if s["match"]["match_score"] >= ALERT_THRESHOLD]
    return {"scored": scored, "top_matches": top,
            "stats": {"scored": len(scored), "failed": len(failed), "top": len(top)}}


def save_node(state: State):
    scored = state.get("scored", [])
    if not scored:
        return {"saved_files": []}
    conn = db.connect()
    for s in scored:  # only successes are saved; failures stay "new"
        db.save_result(conn, s["job"], s["match"])
    conn.close()
    records = sorted((to_record(s["job"], s["match"]) for s in scored),
                     key=lambda r: r["match_score"], reverse=True)
    paths = save_files(records)
    print(f"\n[save] {len(scored)} jobs saved to Supabase + output/")
    return {"saved_files": [str(p) for p in paths]}


# ---------------------------------------------------------------------------
# Edges
# ---------------------------------------------------------------------------

def route_after_prefilter(state: State):
    """Conditional edge: no candidates -> stop, without calling Gemini."""
    return "score" if state["candidates"] else END


def build_graph():
    g = StateGraph(State)
    g.add_node("fetch", fetch_node)
    g.add_node("dedupe", dedupe_node)
    g.add_node("prefilter", prefilter_node)
    g.add_node("score", score_node)
    g.add_node("save", save_node)

    g.add_edge(START, "fetch")
    g.add_edge("fetch", "dedupe")
    g.add_edge("dedupe", "prefilter")
    g.add_conditional_edges("prefilter", route_after_prefilter, ["score", END])
    g.add_edge("score", "save")
    g.add_edge("save", END)
    return g.compile()


if __name__ == "__main__":
    print(build_graph().get_graph().draw_mermaid())

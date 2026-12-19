"""
main.py - run the JobScout agent once, for every user (the scheduled job).

The pipeline lives in graph.py as a LangGraph workflow:
    fetch -> prefilter -> load_users -> match_users -> hydrate -> store_jobs -> score

Users sign up and upload resumes on the website (python app.py); scores are
saved to Supabase as they arrive and show up there.

Usage (with the venv active):
    python main.py
"""

import sys
from collections import defaultdict

from graph import ALERT_THRESHOLD, run

# Windows terminals default to cp1252 and print "–" as "�". Force UTF-8.
sys.stdout.reconfigure(encoding="utf-8")


def main():
    final = run()

    # Best 3 new matches per user.
    by_user = defaultdict(list)
    for s in final.get("scored", []):
        by_user[s["user_id"]].append(s)
    emails = {u["user_id"]: u["email"] for u in final.get("users", [])}
    for user_id, items in by_user.items():
        items.sort(key=lambda s: s["match"]["match_score"], reverse=True)
        print(f"\n{emails.get(user_id, user_id)}: {len(items)} new score(s)")
        for s in items[:3]:
            print(f"  [{s['match']['match_score']:>3}] {s['job']['title']} @ {s['job']['company']}")

    # One summary line per run - these numbers go in the README and interviews.
    s = final["stats"]
    print(f"\nRun: {s.get('fetched', 0)} fetched · {s.get('passed_filter', 0)} in India + recent · "
          f"{s.get('users', 0)} users · {s.get('to_score', 0)} matched filters · "
          f"{s.get('scored', 0)} scored · {s.get('top', 0)} at {ALERT_THRESHOLD}+")


if __name__ == "__main__":
    main()

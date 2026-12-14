"""
main.py - run the JobScout agent once.

The pipeline itself lives in graph.py as a LangGraph workflow:
    fetch -> dedupe -> prefilter -> score -> save

Usage (with the venv active):
    python main.py

Every scored job goes into the Supabase database (so it's never scored twice),
and this run's results are also saved to output/results_<timestamp>.json/.csv
"""

import sys

from graph import ALERT_THRESHOLD, build_graph
from matcher import load_resume
from report import print_ranked, to_record

# Windows terminals default to cp1252 and print "–" as "�". Force UTF-8.
sys.stdout.reconfigure(encoding="utf-8")


def main():
    resume = load_resume()  # fail fast if the resume is missing, before any API calls

    app = build_graph()
    final = app.invoke({"resume": resume, "stats": {}})

    scored = final.get("scored", [])
    if scored:
        records = sorted((to_record(s["job"], s["match"]) for s in scored),
                         key=lambda r: r["match_score"], reverse=True)
        print_ranked(records)
        print("\nSaved to:\n  " + "\n  ".join(final["saved_files"]))

    # One summary line per run - these numbers go in the README and interviews.
    s = final["stats"]
    print(f"\nRun: {s.get('fetched', 0)} fetched · {s.get('new', 0)} new · "
          f"{s.get('passed_filter', 0)} passed filter · {s.get('scored', 0)} scored · "
          f"{s.get('top', 0)} at {ALERT_THRESHOLD}+")


if __name__ == "__main__":
    main()

"""
report.py - show and export a run's results (terminal + JSON/CSV files).

Pure presentation: no LLM, no database. The graph's save node calls
save_files(); main.py calls print_ranked() at the end.
"""

import csv
import json
from datetime import datetime
from pathlib import Path

OUTPUT_DIR = Path(__file__).parent / "output"
TOP_N_DETAILS = 5     # show skills + resume tweaks for the best N matches


def to_record(job, match):
    """Flatten a job + its match result into one row for display and export.
    The long description is dropped to keep the output files readable."""
    record = {k: v for k, v in job.items() if k != "description"}
    record["posted_at"] = job["posted_at"].strftime("%Y-%m-%d")
    record.update(match)
    return record


def print_ranked(results):
    print("\n" + "=" * 70)
    print(f" JobScout - {len(results)} new jobs ranked by match score")
    print("=" * 70)
    for rank, r in enumerate(results, start=1):
        print(f"\n#{rank}  [{r['match_score']:>3}]  {r['title']} @ {r['company']}")
        print(f"      {r['location']}  |  posted {r['posted_at']}  |  "
              f"skills fit {r['skills_fit']}, needs {r['years_required']}+ yrs")
        print(f"      {r['url']}")
        print(f"      {r['summary']}")
        if rank <= TOP_N_DETAILS:
            print(f"      Matching: {', '.join(r['matching_skills'])}")
            print(f"      Missing:  {', '.join(r['missing_skills'])}")
            print("      Resume tweaks:")
            for tweak in r["resume_tweaks"]:
                print(f"        - {tweak}")


def save_files(results):
    """Write this run's results to output/results_<timestamp>.json and .csv."""
    OUTPUT_DIR.mkdir(exist_ok=True)
    stamp = datetime.now().strftime("%Y-%m-%d_%H%M")
    json_path = OUTPUT_DIR / f"results_{stamp}.json"
    csv_path = OUTPUT_DIR / f"results_{stamp}.csv"

    # JSON keeps the lists as real lists (good for code / the future API).
    json_path.write_text(json.dumps(results, indent=2, ensure_ascii=False), encoding="utf-8")

    # CSV is for eyeballing in Excel/Sheets, so lists become "a; b; c".
    # utf-8-sig adds a BOM so Excel shows non-English characters correctly.
    with csv_path.open("w", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, fieldnames=list(results[0].keys()))
        writer.writeheader()
        for r in results:
            writer.writerow({k: "; ".join(v) if isinstance(v, list) else v
                             for k, v in r.items()})
    return json_path, csv_path

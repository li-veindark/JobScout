"""
main.py - run the whole JobScout pipeline:

    scraper.fetch_jobs()  ->  matcher.match_job() per job  ->  rank  ->  print + save

Usage (with the venv active):
    python main.py

Results are saved to output/results_<timestamp>.json and .csv
"""

import csv
import json
import sys
import time
from datetime import datetime
from pathlib import Path

import db
from matcher import load_resume, match_job
from scraper import fetch_jobs

OUTPUT_DIR = Path(__file__).parent / "output"
TOP_N_DETAILS = 5     # show skills + resume tweaks for the best N matches
PAUSE_SECONDS = 1     # small gap between Gemini calls, to be gentle on rate limits
RETRY_PASS_DELAY = 20 # wait before giving skipped jobs a second chance

# Windows terminals default to cp1252 and print "–" as "�". Force UTF-8.
sys.stdout.reconfigure(encoding="utf-8")


def score_jobs(jobs, resume, results, conn):
    """Run the matcher on every job, appending to results and saving to the
    DB as it goes (so progress survives Ctrl+C). Returns the jobs that failed."""
    failed = []
    for i, job in enumerate(jobs, start=1):
        print(f"  [{i}/{len(jobs)}] {job['title']} @ {job['company']}")
        try:
            match = match_job(job, resume)
        except Exception as e:
            print(f"    [warn] skipped - {type(e).__name__}: {str(e)[:120]}")
            failed.append(job)
            continue
        db.save_result(conn, job, match)  # failed jobs aren't saved -> retried next run
        # Merge job info + match result into one flat record.
        # The long description is dropped to keep the output files readable.
        record = {k: v for k, v in job.items() if k != "description"}
        record["posted_at"] = job["posted_at"].strftime("%Y-%m-%d")
        record.update(match)
        results.append(record)
        time.sleep(PAUSE_SECONDS)
    return failed


def print_ranked(results):
    print("\n" + "=" * 70)
    print(f" JobScout - {len(results)} jobs ranked by match score")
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


def save_results(results):
    OUTPUT_DIR.mkdir(exist_ok=True)
    stamp = datetime.now().strftime("%Y-%m-%d_%H%M")
    json_path = OUTPUT_DIR / f"results_{stamp}.json"
    csv_path = OUTPUT_DIR / f"results_{stamp}.csv"

    # JSON keeps the lists as real lists (good for code / the future API).
    json_path.write_text(json.dumps(results, indent=2, ensure_ascii=False), encoding="utf-8")

    # CSV is for eyeballing in Excel/Sheets, so lists become "a; b; c".
    if results:
        # utf-8-sig adds a BOM so Excel shows non-English characters correctly.
        with csv_path.open("w", newline="", encoding="utf-8-sig") as f:
            writer = csv.DictWriter(f, fieldnames=list(results[0].keys()))
            writer.writeheader()
            for r in results:
                writer.writerow({k: "; ".join(v) if isinstance(v, list) else v
                                 for k, v in r.items()})
    return json_path, csv_path


def main():
    resume = load_resume()  # fail fast if the resume is missing, before any API calls
    conn = db.connect()

    print("Step 1/3: fetching new jobs...")
    jobs = fetch_jobs(skip_ids=db.seen_ids(conn))
    if not jobs:
        print("\n0 new jobs since the last run - nothing to score.")
        return

    print(f"\nStep 2/3: scoring {len(jobs)} new jobs with Gemini...")
    results = []
    try:
        failed = score_jobs(jobs, resume, results, conn)
        if failed:
            # Overload spikes are usually short; by now it has often passed.
            print(f"\n  Retrying {len(failed)} skipped job(s) in {RETRY_PASS_DELAY}s...")
            time.sleep(RETRY_PASS_DELAY)
            failed = score_jobs(failed, resume, results, conn)
        if failed:
            print(f"\n  {len(failed)} job(s) could not be scored: "
                  + "; ".join(f"{j['title']} @ {j['company']}" for j in failed))
    except KeyboardInterrupt:
        print(f"\n  Interrupted - keeping the {len(results)} job(s) scored so far.")

    if not results:
        print("\nEvery job failed to score - see the warnings above. Nothing saved.")
        return

    print("\nStep 3/3: ranking and saving...")
    results.sort(key=lambda r: r["match_score"], reverse=True)
    print_ranked(results)
    json_path, csv_path = save_results(results)
    print(f"\nSaved {len(results)} results to:\n  {json_path}\n  {csv_path}")
    print(f"  {db.DB_PATH} (all runs)")


if __name__ == "__main__":
    main()

"""Turns dispatcher feedback (Wrong + corrected decision) into candidate rows for data/golden_cases.csv.

  python scripts/export_feedback.py --out feedback_candidates.csv
  make export-feedback        (runs it inside the staging container)

Review the rows, fill expected_policies, then add them to the CSV in a pull request.
"""

import argparse
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--state-dir", default=None)
    p.add_argument("--out", default="feedback_candidates.csv")
    args = p.parse_args()
    if args.state_dir:
        os.environ["STATE_DIR"] = args.state_dir

    from router.agent import get_settings
    from router.store import AuditStore, feedback_to_golden_rows

    rows = feedback_to_golden_rows(AuditStore(get_settings().audit_db).feedback_df())
    if rows.empty:
        print("No wrong decisions with a correction yet.")
        return
    rows.to_csv(args.out, index=False)
    print(f"Wrote {len(rows)} candidate rows to {args.out}.")


if __name__ == "__main__":
    main()

r"""Hidden Evaluation Batch Runner — processes unseen CSV/JSON complaints without changing core source code.

Usage:
    .\.venv\Scripts\python.exe hidden_test_ready/batch_runner.py --input path/to/unseen.csv --out reports/hidden_eval_results.json
"""

from __future__ import annotations

import argparse
import csv
import json
import sys
from pathlib import Path
from typing import Any, Dict, List

BASE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE_DIR))

from database.db import SessionLocal, init_db
from src.services import process_and_store_complaint


def load_records(path: Path) -> List[Dict[str, Any]]:
    if path.suffix.lower() == ".json":
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, list) else data.get("complaints", [])
    with open(path, "r", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def main() -> None:
    parser = argparse.ArgumentParser(description="SupportNova Hidden Evaluation Batch Runner")
    parser.add_argument("--input", required=True, help="Path to unseen complaints CSV or JSON")
    parser.add_argument("--out", default="reports/hidden_eval_results.json", help="Output JSON report path")
    parser.add_argument("--dry-local", action="store_true", help="Force transparent local mode instead of external API")
    args = parser.parse_args()

    init_db()
    rows = load_records(Path(args.input))
    results: List[Dict[str, Any]] = []
    db = SessionLocal()
    try:
        for row in rows:
            res = process_and_store_complaint(
                db,
                payload={
                    "title": row.get("title", "Unseen Complaint"),
                    "description": row.get("description", ""),
                    "customer_name": row.get("customer_name", "Evaluator Customer"),
                    "customer_email": row.get("customer_email", ""),
                    "customer_type": row.get("customer_type", "Standard"),
                    "product_name": row.get("product_name", ""),
                    "order_ref": row.get("order_ref", ""),
                    "channel": row.get("channel", "Upload"),
                    "archetype": row.get("archetype", "hidden_eval"),
                    "dataset_split": "hidden_eval",
                    "suppress_notification": True,
                },
                actor_name="Hidden Evaluator",
                actor_role="admin",
                skip_external_llm=args.dry_local,
            )
            if res["ok"]:
                c = res["complaint"]
                results.append({
                    "complaint_id": c.complaint_id,
                    "category": c.category,
                    "department": c.department,
                    "urgency": c.urgency,
                    "priority": c.priority,
                    "escalation_required": c.escalation_required,
                    "verification_status": c.verification_status,
                    "verification_score": c.verification_score,
                    "is_adversarial": c.is_adversarial,
                    "policy_id": c.policy_id,
                })
            else:
                results.append({"error": res["errors"], "title": row.get("title", "")})
    finally:
        db.close()

    out_path = BASE_DIR / args.out
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps({"processed": len(results), "results": results}, indent=2), encoding="utf-8")
    print(f"Processed {len(results)} unseen complaints -> {out_path}")


if __name__ == "__main__":
    main()

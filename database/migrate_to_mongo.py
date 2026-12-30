"""Idempotent migration script: SQLite (supportnova.db) -> MongoDB Atlas (supportnova).

Copies all 14 tables into MongoDB collections as native JSON documents with indexes,
without modifying or deleting the local SQLite database.

Usage:
    python database/migrate_to_mongo.py
"""

from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path
from typing import Any, Dict, List

from pymongo import UpdateOne

BASE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE_DIR))

from database.mongo import ensure_indexes, get_mongo_db  # noqa: E402

SQLITE_PATH = BASE_DIR / "database" / "supportnova.db"

# Columns stored as JSON strings in SQLite that should be native arrays/objects in MongoDB
JSON_SUFFIXES = ("_json", "_flags", "_issues", "_departments", "_indicators", "_reasons", "_fields", "_steps", "_guidance", "_questions", "_details", "_keywords", "_categories", "_value")
JSON_EXACT = {"injection_details", "secondary_issues", "supporting_departments", "emotion_indicators", "manual_review_reasons", "adversarial_flags", "missing_fields", "resolution_steps", "agent_guidance", "clarification_questions", "schema_errors", "hallucination_flags", "unsupported_promise_flags", "contradiction_flags", "original_value", "new_value", "keywords", "categories"}


def _decode_value(col_name: str, val: Any) -> Any:
    if isinstance(val, str) and (col_name in JSON_EXACT or col_name.endswith(JSON_SUFFIXES)):
        s = val.strip()
        if s.startswith(("[", "{")):
            try:
                return json.loads(s)
            except Exception:
                return val
    return val


def migrate_all() -> Dict[str, Dict[str, int]]:
    if not SQLITE_PATH.exists():
        raise FileNotFoundError(f"SQLite database not found: {SQLITE_PATH}")

    conn = sqlite3.connect(f"file:{SQLITE_PATH.as_posix()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    cur = conn.cursor()

    tables = [
        r[0]
        for r in cur.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
        ).fetchall()
    ]

    mdb = get_mongo_db()
    summary: Dict[str, Dict[str, int]] = {}

    for table in tables:
        rows = cur.execute(f'SELECT * FROM "{table}"').fetchall()
        ops: List[UpdateOne] = []
        for row in rows:
            doc = {k: _decode_value(k, row[k]) for k in row.keys()}
            # Use SQLite integer primary key as stable MongoDB _id for idempotent re-runs
            if "id" in doc and doc["id"] is not None:
                doc["_id"] = int(doc["id"])
                ops.append(UpdateOne({"_id": doc["_id"]}, {"$set": doc}, upsert=True))
            else:
                ops.append(UpdateOne(doc, {"$set": doc}, upsert=True))

        col = mdb[table]
        if ops:
            col.bulk_write(ops, ordered=False)

        mongo_count = col.count_documents({})
        summary[table] = {"sqlite": len(rows), "mongo": mongo_count}
        print(f"  {table:22s} SQLite={len(rows):4d}  ->  MongoDB={mongo_count:4d}")

    conn.close()
    ensure_indexes(mdb)
    print("\nIndexes verified across all collections.")
    return summary


if __name__ == "__main__":
    print(f"Migrating {SQLITE_PATH.name} -> MongoDB Atlas...")
    res = migrate_all()
    mismatches = [t for t, v in res.items() if v["sqlite"] != v["mongo"]]
    if mismatches:
        print(f"WARNING: Count mismatch in {mismatches}")
        sys.exit(1)
    print(f"SUCCESS: All {len(res)} collections migrated with 100% matching counts!")

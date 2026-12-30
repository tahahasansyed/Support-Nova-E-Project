"""MongoDB Atlas / PyMongo connection helper for SupportNova.

Reads `MONGO_URI` (preferred) or `DATABASE_URL` (if it starts with `mongodb://` or `mongodb+srv://`).
Never hardcodes credentials.
"""

from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path
from typing import Any, Dict, Optional

from dotenv import load_dotenv
from pymongo import ASCENDING, MongoClient
from pymongo.database import Database

BASE_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BASE_DIR / ".env")


def get_mongo_uri() -> str:
    mongo_uri = os.getenv("MONGO_URI", "").strip()
    if mongo_uri.startswith(("mongodb://", "mongodb+srv://")):
        return mongo_uri
    db_url = os.getenv("DATABASE_URL", "").strip()
    if db_url.startswith(("mongodb://", "mongodb+srv://")):
        return db_url
    return ""


def get_mongo_db_name(uri: Optional[str] = None) -> str:
    explicit = os.getenv("MONGO_DB_NAME", "").strip()
    if explicit:
        return explicit
    u = uri or get_mongo_uri()
    if u and "://" in u:
        after_scheme = u.split("://", 1)[1].split("?", 1)[0]
        if "/" in after_scheme:
            candidate = after_scheme.split("/", 1)[1].strip("/")
            if candidate:
                return candidate
    return "supportnova"


@lru_cache(maxsize=1)
def get_mongo_client() -> MongoClient:
    uri = get_mongo_uri()
    if not uri:
        raise RuntimeError(
            "MongoDB URI not configured. Set MONGO_URI (or mongodb+srv DATABASE_URL) in .env."
        )
    return MongoClient(uri, serverSelectionTimeoutMS=8000)


def get_mongo_db() -> Database:
    client = get_mongo_client()
    return client[get_mongo_db_name()]


def ping_mongo() -> Dict[str, Any]:
    """Safely check MongoDB Atlas connectivity without exposing credentials."""
    uri = get_mongo_uri()
    if not uri:
        return {"connected": False, "error": "MONGO_URI is not configured in .env."}
    try:
        db = get_mongo_db()
        db.client.admin.command("ping")
        return {
            "connected": True,
            "database": db.name,
            "collections": sorted(db.list_collection_names()),
        }
    except Exception as exc:
        safe = str(exc)
        if "@" in safe:
            safe = safe.split("@")[-1]
        return {"connected": False, "error": f"{type(exc).__name__}: {safe[:180]}"}


def ensure_indexes(db: Optional[Database] = None) -> None:
    """Create unique and query-performance indexes across all 14 SupportNova collections."""
    mdb = db if db is not None else get_mongo_db()
    mdb.users.create_index([("username", ASCENDING)], unique=True)
    mdb.users.create_index([("email", ASCENDING)], unique=True)
    mdb.complaints.create_index([("complaint_id", ASCENDING)], unique=True)
    mdb.complaints.create_index([("dataset_split", ASCENDING), ("category", ASCENDING)])
    mdb.complaints.create_index([("status", ASCENDING), ("priority", ASCENDING)])
    mdb.policy_documents.create_index([("document_id", ASCENDING)], unique=True)
    mdb.policy_chunks.create_index([("chunk_id", ASCENDING)], unique=True)
    mdb.policy_chunks.create_index([("document_id", ASCENDING)])
    mdb.analysis_runs.create_index([("complaint_id", ASCENDING)])
    mdb.analysis_runs.create_index([("execution_mode", ASCENDING)])
    mdb.audit_logs.create_index([("complaint_id", ASCENDING)])
    mdb.sla_events.create_index([("complaint_id", ASCENDING)])
    mdb.follow_ups.create_index([("complaint_id", ASCENDING)])
    mdb.escalations.create_index([("complaint_id", ASCENDING)])
    mdb.complaint_messages.create_index([("complaint_id", ASCENDING)])
    mdb.departments.create_index([("dept_id", ASCENDING)], unique=True)
    mdb.routing_rules.create_index([("rule_id", ASCENDING)], unique=True)
    mdb.escalation_rules.create_index([("rule_id", ASCENDING)], unique=True)

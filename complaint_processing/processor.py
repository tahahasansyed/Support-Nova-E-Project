from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.metrics.pairwise import cosine_similarity
from sqlalchemy.orm import Session

from database.models import Complaint
from schemas.complaint_schema import load_config
from security.sanitizer import sanitize_text

ALLOWED_ATTACH_EXT = {".pdf", ".docx", ".png", ".jpg", ".jpeg", ".txt", ".csv"}


def validate_complaint_intake(
    title: str,
    description: str,
    customer_name: str,
    order_ref: str = "",
    attachment_names: Optional[List[str]] = None,
) -> Tuple[bool, List[str]]:
    """6-point intake validation per SRS Step 10."""
    errors: List[str] = []
    if not sanitize_text(customer_name):
        errors.append("Customer name is required.")
    clean_title = sanitize_text(title)
    clean_desc = sanitize_text(description)
    if not clean_title or len(clean_title) < 4:
        errors.append("Complaint title must be at least 4 characters.")
    if not clean_desc:
        errors.append("Complaint description cannot be empty.")
    elif len(clean_desc) < 12:
        errors.append("Complaint description is too short (minimum 12 characters).")
    if order_ref and len(order_ref.strip()) > 0 and len(order_ref.strip()) < 4:
        errors.append("Order / transaction reference ID appears invalid.")
    for fname in attachment_names or []:
        if "." in fname:
            ext = "." + fname.rsplit(".", 1)[1].lower()
            if ext not in ALLOWED_ATTACH_EXT:
                errors.append(f"Unsupported attachment type '{ext}'.")
    return len(errors) == 0, errors


def detect_duplicate_or_repeat(
    db: Session,
    text: str,
    customer_name: str,
    customer_email: str = "",
    exclude_complaint_id: str = "",
) -> Dict[str, Any]:
    """Exact duplicate, near-duplicate, and paraphrased repeat unresolved detection (SRS Steps 52-54, Challenge #13)."""
    cfg = load_config()
    dup_thresh = float(cfg.get("duplicate_similarity_threshold", 0.88))
    rep_thresh = float(cfg.get("repeat_similarity_threshold", 0.68))

    cleaned = sanitize_text(text)
    candidates = db.query(Complaint).order_by(Complaint.created_at.desc()).limit(350).all()
    candidates = [c for c in candidates if c.complaint_id != exclude_complaint_id]
    if not candidates:
        return {"is_duplicate": False, "is_repeat": False, "related_complaint_id": None, "similarity": 0.0, "repeat_count": 0}

    # Exact match check
    for c in candidates:
        if sanitize_text(c.description).lower() == cleaned.lower():
            return {
                "is_duplicate": True,
                "is_repeat": c.status not in ("Resolved", "Closed"),
                "related_complaint_id": c.complaint_id,
                "similarity": 1.0,
                "repeat_count": 1,
            }

    # TF-IDF cosine similarity for near-duplicates & paraphrased repeats
    corpus = [f"{c.title} {c.description}" for c in candidates]
    try:
        vec = TfidfVectorizer(stop_words="english", ngram_range=(1, 2), max_features=3000)
        mat = vec.fit_transform(corpus + [cleaned])
        sims = cosine_similarity(mat[-1], mat[:-1]).flatten()
    except ValueError:
        return {"is_duplicate": False, "is_repeat": False, "related_complaint_id": None, "similarity": 0.0, "repeat_count": 0}

    best_idx = int(sims.argmax())
    best_sim = float(sims[best_idx])
    best_comp = candidates[best_idx]

    same_customer = (
        (customer_email and (best_comp.customer_email or "").lower() == customer_email.lower())
        or (best_comp.customer_name or "").strip().lower() == (customer_name or "").strip().lower()
    )

    open_repeats = 0
    if same_customer:
        for c in candidates:
            c_same = (
                (customer_email and (c.customer_email or "").lower() == customer_email.lower())
                or (c.customer_name or "").strip().lower() == (customer_name or "").strip().lower()
            )
            if c_same and c.status not in ("Resolved", "Closed"):
                open_repeats += 1

    is_dup = best_sim >= dup_thresh
    is_rep = same_customer and (best_sim >= (rep_thresh - 0.16) or open_repeats >= 1)

    return {
        "is_duplicate": is_dup,
        "is_repeat": is_rep,
        "related_complaint_id": best_comp.complaint_id if (is_dup or is_rep) else None,
        "similarity": round(best_sim, 3),
        "repeat_count": open_repeats,
    }


def compute_sla_deadlines(priority: str, created_at: Optional[datetime] = None) -> Dict[str, Any]:
    cfg = load_config()
    sla_map = cfg.get("sla_hours", {})
    p_cfg = sla_map.get(priority, {"first_response": 6, "resolution": 36})
    base = created_at or datetime.now(timezone.utc)
    if base.tzinfo is None:
        base = base.replace(tzinfo=timezone.utc)
    first_due = base + timedelta(hours=p_cfg["first_response"])
    res_due = base + timedelta(hours=p_cfg["resolution"])
    return {
        "first_response_due_at": first_due,
        "resolution_due_at": res_due,
        "resolution_hours": p_cfg["resolution"],
    }


def format_relative_age(ts: Optional[datetime], now: Optional[datetime] = None) -> str:
    """Real timestamp-based human-readable age like '18m ago', '2h ago', '3d ago'."""
    if not ts:
        return "—"
    ref = now or datetime.now(timezone.utc)
    t = ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)
    diff = max(0, int((ref - t).total_seconds()))
    if diff < 60:
        return "just now"
    if diff < 3600:
        return f"{diff // 60}m ago"
    if diff < 86400:
        return f"{diff // 3600}h ago"
    days = diff // 86400
    if days == 1:
        return "1d ago"
    return f"{days}d ago"


def compute_sla_badge(complaint: Complaint, now: Optional[datetime] = None) -> Dict[str, Any]:
    """Compute real SLA status, elapsed/allowed/remaining hours & progress % from actual DB timestamps."""
    ref = now or datetime.now(timezone.utc)
    cfg = load_config()
    sla_cfg = cfg.get("sla_hours", {}).get(complaint.priority, {"first_response": 6, "resolution": 36})
    allowed_h = float(sla_cfg.get("resolution", 36))

    c_ts = (
        complaint.created_at
        if (complaint.created_at and complaint.created_at.tzinfo)
        else (complaint.created_at.replace(tzinfo=timezone.utc) if complaint.created_at else ref)
    )
    due = complaint.sla_due_at or (c_ts + timedelta(hours=allowed_h))
    d = due if due.tzinfo else due.replace(tzinfo=timezone.utc)
    total_sec = max(1.0, (d - c_ts).total_seconds())
    actual_allowed_h = round(total_sec / 3600.0, 1)

    if complaint.status in ("Resolved", "Closed"):
        res_ts = (
            complaint.resolved_at
            if (complaint.resolved_at and complaint.resolved_at.tzinfo)
            else (complaint.resolved_at.replace(tzinfo=timezone.utc) if complaint.resolved_at else ref)
        )
        elapsed_h = round(max(0.0, (res_ts - c_ts).total_seconds() / 3600.0), 1)
        met = res_ts <= d
        return {
            "label": "",
            "short": "",
            "state": "closed",
            "status_label": "SLA Met" if met else "Resolved Late",
            "at_risk": False,
            "elapsed_hours": elapsed_h,
            "allowed_hours": actual_allowed_h,
            "remaining_hours": 0.0,
            "overdue_hours": 0.0 if met else round((res_ts - d).total_seconds() / 3600.0, 1),
            "pct_elapsed": min(100, int(round((elapsed_h / max(0.1, actual_allowed_h)) * 100))),
            "due_iso": d.strftime("%b %d, %Y %H:%M UTC"),
        }

    age_str = format_relative_age(c_ts, ref)
    elapsed_sec = max(0.0, (ref - c_ts).total_seconds())
    elapsed_h = round(elapsed_sec / 3600.0, 1)
    ratio = elapsed_sec / total_sec
    pct_elapsed = min(100, int(round(ratio * 100)))

    if ref > d:
        overdue_h = round((ref - d).total_seconds() / 3600.0, 1)
        return {
            "label": f"{age_str} · SLA breached ({max(1, int(overdue_h))}h)",
            "short": age_str,
            "state": "breached",
            "status_label": "Breached",
            "at_risk": True,
            "elapsed_hours": elapsed_h,
            "allowed_hours": actual_allowed_h,
            "remaining_hours": 0.0,
            "overdue_hours": overdue_h,
            "pct_elapsed": 100,
            "due_iso": d.strftime("%b %d, %Y %H:%M UTC"),
        }
    rem_h = round(max(0.0, (d - ref).total_seconds() / 3600.0), 1)
    if ratio >= float(cfg.get("sla_risk_threshold_ratio", 0.75)):
        return {
            "label": f"{age_str} · Due in {max(1, int(rem_h))}h",
            "short": age_str,
            "state": "risk",
            "status_label": "Warning",
            "at_risk": True,
            "elapsed_hours": elapsed_h,
            "allowed_hours": actual_allowed_h,
            "remaining_hours": rem_h,
            "overdue_hours": 0.0,
            "pct_elapsed": pct_elapsed,
            "due_iso": d.strftime("%b %d, %Y %H:%M UTC"),
        }
    return {
        "label": age_str,
        "short": age_str,
        "state": "normal",
        "status_label": "On Track",
        "at_risk": False,
        "elapsed_hours": elapsed_h,
        "allowed_hours": actual_allowed_h,
        "remaining_hours": rem_h,
        "overdue_hours": 0.0,
        "pct_elapsed": pct_elapsed,
        "due_iso": d.strftime("%b %d, %Y %H:%M UTC"),
    }

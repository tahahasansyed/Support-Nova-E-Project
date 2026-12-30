"""SupportNova FastAPI Main Application — routes, RBAC, real-time analytics APIs, and SRS workflows."""

from __future__ import annotations

import json
import logging
import os
import re
import uuid
from collections import Counter, defaultdict
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import quote_plus

from dotenv import load_dotenv
from fastapi import Depends, FastAPI, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel
from sqlalchemy import func, or_
from sqlalchemy.orm import Session
from starlette.middleware.sessions import SessionMiddleware

load_dotenv(Path(__file__).resolve().parent.parent / ".env")

logger = logging.getLogger("supportnova.app")

from complaint_processing.processor import compute_sla_badge
from complaint_rules.rule_engine import (
    load_escalation_rules,
    load_routing_rules,
    load_rule_matrix,
    save_escalation_rules,
    save_routing_rules,
    save_rule_matrix,
)
from database.db import SessionLocal, get_db, init_db
from database.models import (
    AnalysisRun,
    AuditLog,
    Complaint,
    ComplaintMessage,
    DepartmentRecord,
    EscalationRecord,
    EscalationRuleRecord,
    FollowUp,
    Notification,
    PolicyChunk,
    PolicyDocument,
    RoutingRuleRecord,
    SLAEvent,
    User,
)
from document_processing.processor import (
    chunk_document,
    compute_sha256,
    parse_document_pages,
    validate_upload_document,
)
from knowledge_base.engine import run_policy_impact_analysis
from genai_pipeline.pipeline import check_gemini_connectivity, get_gemini_status
from schemas.complaint_schema import CONFIG_PATH, load_config
from security.auth import (
    SESSION_MAX_AGE_SECONDS,
    check_login_rate_limit,
    clear_failed_logins,
    get_secret_key,
    get_session_user,
    hash_password,
    record_failed_login,
    start_authenticated_session,
    user_owns_complaint,
    verify_password,
)
from security.csrf import get_or_create_csrf_token, verify_csrf_token
from src.assistant import answer_assistant_query
from src.reports import build_report_rows, export_csv_bytes, export_pdf_bytes, export_xlsx_bytes
from src.services import process_and_store_complaint

BASE_DIR = Path(__file__).resolve().parent.parent
UPLOADS_DIR = BASE_DIR / "sample_complaints" / "uploads"
ALLOWED_REPORT_TYPES = {
    "complaints", "comparison", "security", "department_performance",
    "escalations", "manual_reviews", "agent_performance", "category_summary", "sla_report",
}
ALLOWED_EXPORT_FORMATS = {"csv", "xlsx", "pdf"}
MAGIC_SIGNATURES = {
    ".pdf": b"%PDF-",
    ".png": b"\x89PNG\r\n\x1a\n",
    ".jpg": b"\xff\xd8\xff",
    ".jpeg": b"\xff\xd8\xff",
    ".docx": b"PK\x03\x04",
}

def _initialize_application() -> None:
    init_db()
    db = SessionLocal()
    try:
        if db.query(User).count() == 0:
            from database.seed import run_seed
            run_seed()
        if db.query(FollowUp).count() == 0:
            now = datetime.now(timezone.utc)
            specs = [
                ("CMP-1001", "Sara Mahmood", "Escalation Acknowledgement", now - timedelta(hours=3), "Scheduled", "Verify duplicate charge refund reversal with Finance."),
                ("CMP-1002", "Taha Hasan", "Safety Inspection Update", now - timedelta(hours=1), "Scheduled", "Confirm thermostat replacement and hazard report receipt."),
                ("CMP-1003", "Ali Raza", "Compliance Review Update", now + timedelta(hours=4), "Scheduled", "Send policy-grounded clarification regarding refund eligibility."),
                ("CMP-1000", "Nina Qureshi", "Technical Follow-Up", now + timedelta(hours=18), "Scheduled", "Check if firmware patch resolved app crash on startup."),
                ("CMP-0998", "Nina Qureshi", "Delivery Status Update", now + timedelta(days=1, hours=6), "Scheduled", "Confirm courier tracking update with Logistics."),
                ("CMP-0999", "Nina Qureshi", "Closure Confirmation", now - timedelta(days=1), "Completed", "Customer confirmed satisfaction with resolution."),
            ]
            for cid, agent, ftype, sched, st, note in specs:
                comp = db.query(Complaint).filter(Complaint.complaint_id == cid).first()
                if comp:
                    db.add(FollowUp(
                        complaint_pk=comp.id, complaint_id=comp.complaint_id, customer_name=comp.customer_name,
                        assigned_agent=agent, follow_up_type=ftype, scheduled_for=sched, status=st, notes=note,
                        completed_at=now - timedelta(hours=18) if st == "Completed" else None,
                    ))
            db.commit()
        if db.query(DepartmentRecord).count() == 0:
            for d in load_config().get("departments", []):
                db.add(DepartmentRecord(dept_id=d["id"], name=d["name"], description=d.get("description", ""), is_active=True))
            db.commit()
        if db.query(RoutingRuleRecord).count() == 0:
            for r in load_routing_rules():
                db.add(RoutingRuleRecord(
                    rule_id=r["id"], category=r["category"], primary_department=r["primary_department"],
                    supporting_departments=r.get("supporting_departments", []), urgency_override=r.get("urgency_override", ""),
                    conditions=r.get("conditions", ""),
                ))
            db.commit()
        if db.query(EscalationRuleRecord).count() == 0:
            for er in load_escalation_rules():
                db.add(EscalationRuleRecord(
                    rule_id=er["id"], name=er["name"], trigger_type=er.get("trigger_type", "keyword"),
                    keywords=er.get("keywords", []), threshold=er.get("threshold"),
                    category=er.get("category"), urgency=er.get("urgency", "High"),
                    priority=er.get("priority", "P1"), escalation_level=er.get("escalation_level", "Supervisor Review"),
                    department=er.get("department"),
                ))
            db.commit()
        if db.query(EscalationRecord).count() == 0:
            esc_comps = db.query(Complaint).filter(Complaint.escalation_required.is_(True)).order_by(Complaint.created_at.desc()).limit(45).all()
            for ec in esc_comps:
                db.add(EscalationRecord(
                    complaint_pk=ec.id, complaint_id=ec.complaint_id,
                    reason=ec.escalation_reason or "Mandatory escalation rule triggered.",
                    priority=ec.priority, escalation_level=ec.escalation_level, department=ec.department,
                    responsible_agent="Taha Hasan" if ec.priority == "P0" else "Sara Mahmood",
                    status="Resolved" if ec.status in ("Resolved", "Closed") else ("In Review" if ec.status == "In Progress" else "Open"),
                    created_at=ec.created_at, resolved_at=ec.resolved_at,
                ))
            db.commit()
        # Seed initial conversation history messages if empty
        if db.query(ComplaintMessage).count() == 0:
            c1 = db.query(Complaint).filter(Complaint.complaint_id == "CMP-1001").first()
            if c1:
                db.add(ComplaintMessage(complaint_pk=c1.id, complaint_id=c1.complaint_id, sender_name=c1.customer_name, sender_role="customer", is_internal=False, body=c1.description, created_at=c1.created_at))
                db.add(ComplaintMessage(complaint_pk=c1.id, complaint_id=c1.complaint_id, sender_name="Sara Mahmood", sender_role="manager", is_internal=True, body="Checked payment gateway log — duplicate capture confirmed. Waiting on Finance reversal.", created_at=c1.created_at + timedelta(minutes=25)))
                db.add(ComplaintMessage(complaint_pk=c1.id, complaint_id=c1.complaint_id, sender_name="Sara Mahmood", sender_role="manager", is_internal=False, body="Hi Ahmed, we are verifying the duplicate charge on order #4587 with our Finance team and will update you shortly.", created_at=c1.created_at + timedelta(minutes=40)))
                db.commit()
    finally:
        db.close()


@asynccontextmanager
async def lifespan(_app: FastAPI):
    _initialize_application()
    yield


app = FastAPI(title="SupportNova — ResponseX Intelligence", version="2.0.0", lifespan=lifespan)
app.add_middleware(
    SessionMiddleware,
    secret_key=get_secret_key(),
    max_age=SESSION_MAX_AGE_SECONDS,
    same_site="lax",
    https_only=os.getenv("SESSION_COOKIE_SECURE", "false").lower() == "true",
)


@app.middleware("http")
async def security_headers_middleware(request: Request, call_next):
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
    response.headers["Content-Security-Policy"] = (
        "default-src 'self'; "
        "script-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net; "
        "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
        "font-src 'self' https://fonts.gstatic.com; "
        "img-src 'self' data:; "
        "connect-src 'self'; "
        "frame-ancestors 'none'; "
        "base-uri 'self';"
    )
    if request.url.path.startswith("/api/") or request.url.path in ("/login", "/logout", "/register"):
        response.headers["Cache-Control"] = "no-store"
    if os.getenv("SESSION_COOKIE_SECURE", "false").lower() == "true":
        response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
    return response


@app.exception_handler(Exception)
async def safe_global_exception_handler(request: Request, exc: Exception):
    logger.exception("Unhandled error on %s %s", request.method, request.url.path)
    if request.url.path.startswith("/api/"):
        return JSONResponse(status_code=500, content={"detail": "An internal server error occurred."})
    return HTMLResponse(
        content="<h1>500 — Something went wrong</h1><p>An internal error occurred. Please try again or contact your administrator.</p><a href='/'>Return to Dashboard</a>",
        status_code=500,
    )

app.mount("/static", StaticFiles(directory=str(BASE_DIR / "static")), name="static")
templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))


# Startup is now handled by the FastAPI lifespan context manager above.


def _customer_filter(query, user: Dict[str, Any]):
    """Restrict SQLAlchemy Complaint query to records owned by a customer user."""
    if user.get("role") == "customer":
        uid = int(user.get("id", -1))
        email = (user.get("email") or "").strip()
        if email:
            return query.filter(or_(Complaint.customer_email == email, Complaint.customer_user_id == uid))
        return query.filter(Complaint.customer_user_id == uid)
    return query


def _verify_file_magic(ext: str, content: bytes) -> bool:
    sig = MAGIC_SIGNATURES.get(ext)
    if not sig:
        return True
    return content.startswith(sig)


def _base_ctx(request: Request, db: Session, active_nav: str, user: Dict[str, Any]) -> Dict[str, Any]:
    if user.get("role") == "customer":
        unread_notifs = (
            db.query(Notification)
            .filter(
                Notification.is_read.is_(False),
                Notification.target_role == "customer",
                Notification.target_user_id == int(user["id"]),
            )
            .order_by(Notification.created_at.desc())
            .limit(8)
            .all()
        )
        cust_q = _customer_filter(db.query(Complaint), user)
        open_urgent_count = cust_q.filter(
            Complaint.priority.in_(["P0", "P1"]),
            ~Complaint.status.in_(["Resolved", "Closed"]),
        ).count()
        open_total_badge = cust_q.filter(
            ~Complaint.status.in_(["Resolved", "Closed"]),
        ).count()
    else:
        unread_notifs = (
            db.query(Notification)
            .filter(
                Notification.is_read.is_(False),
                or_(Notification.target_role == "staff", Notification.target_role.is_(None)),
            )
            .order_by(Notification.created_at.desc())
            .limit(8)
            .all()
        )
        open_urgent_count = db.query(Complaint).filter(
            Complaint.priority.in_(["P0", "P1"]),
            ~Complaint.status.in_(["Resolved", "Closed"]),
        ).count()
        open_total_badge = db.query(Complaint).filter(
            ~Complaint.status.in_(["Resolved", "Closed"]),
        ).count()

    return {
        "request": request,
        "user": user,
        "csrf_token": get_or_create_csrf_token(request),
        "active_nav": active_nav,
        "org_name": load_config().get("organization", {}).get("name", "Aurelia SmartHome Inc."),
        "org_tagline": load_config().get("organization", {}).get("tagline", "Smarter Support. Happier Customers."),
        "unread_notifications": unread_notifs,
        "unread_count": len(unread_notifs),
        "sidebar_complaints_badge": min(99, open_urgent_count) if open_urgent_count else open_total_badge,
    }


def _redirect_or_user(request: Request) -> Optional[Dict[str, str]]:
    return get_session_user(request)


def _enforce_role(user: Dict[str, str], allowed: List[str]) -> None:
    if user.get("role") not in allowed and user.get("role") != "admin":
        raise HTTPException(
            status_code=403,
            detail=f"Role '{user.get('role')}' does not have permission for this resource.",
        )


# ------------------------------------------------------------------
# Authentication Routes
# ------------------------------------------------------------------

@app.get("/login", response_class=HTMLResponse)
def login_page(request: Request, error: str = ""):
    if get_session_user(request):
        return RedirectResponse(url="/", status_code=302)
    return templates.TemplateResponse(request, "login.html", {"error": error, "csrf_token": get_or_create_csrf_token(request)})


@app.post("/login")
def login_submit(
    request: Request,
    username: str = Form(...),
    password: str = Form(...),
    csrf_token: str = Form(""),
    db: Session = Depends(get_db),
):
    verify_csrf_token(request, csrf_token)
    client_ip = request.client.host if request.client else "unknown"
    allowed, retry_after = check_login_rate_limit(client_ip, username)
    if not allowed:
        return templates.TemplateResponse(
            request,
            "login.html",
            {"error": f"Too many failed login attempts. Please wait {retry_after} seconds and try again.", "csrf_token": get_or_create_csrf_token(request)},
            status_code=429,
        )

    u = db.query(User).filter(or_(User.username == username.strip(), User.email == username.strip())).first()
    if not u or not u.is_active or not verify_password(password, u.password_hash):
        record_failed_login(client_ip, username)
        return templates.TemplateResponse(
            request,
            "login.html",
            {"error": "Invalid username or password. Try one of the demo accounts below.", "csrf_token": get_or_create_csrf_token(request)},
            status_code=401,
        )

    clear_failed_logins(client_ip, username)
    start_authenticated_session(request, {
        "id": str(u.id),
        "username": u.username,
        "full_name": u.full_name,
        "first_name": u.full_name.split()[0],
        "initials": "".join(p[0] for p in u.full_name.split()[:2]).upper(),
        "role": u.role,
        "department": u.department or "General",
        "email": u.email,
    })
    return RedirectResponse(url="/", status_code=302)


@app.post("/logout")
def logout_post(request: Request, csrf_token: str = Form("")):
    verify_csrf_token(request, csrf_token)
    request.session.clear()
    resp = RedirectResponse(url="/login", status_code=302)
    resp.delete_cookie("session")
    return resp


# ------------------------------------------------------------------
# Primary Dashboard Page (Exact Reference Design)
# ------------------------------------------------------------------

@app.get("/", response_class=HTMLResponse)
def dashboard_page(request: Request, db: Session = Depends(get_db)):
    user = _redirect_or_user(request)
    if not user:
        return RedirectResponse(url="/login", status_code=302)
    cfg = load_config()
    ctx = _base_ctx(request, db, "dashboard", user)
    ctx["categories"] = [c["name"] for c in cfg.get("categories", [])]
    ctx["departments"] = [d["name"] for d in cfg.get("departments", [])]
    return templates.TemplateResponse(request, "dashboard.html", ctx)


# ------------------------------------------------------------------
# Dashboard Live Data APIs (100% Real SQLite Calculations)
# ------------------------------------------------------------------

def _pct_change(curr: int, prev: int) -> float:
    if prev <= 0:
        return 100.0 if curr > 0 else 0.0
    return round(((curr - prev) / prev) * 100, 1)


@app.get("/api/dashboard/metrics")
def api_dashboard_metrics(
    request: Request,
    days: int = Query(30, ge=1, le=3650),
    db: Session = Depends(get_db),
):
    user = get_session_user(request)
    if not user:
        raise HTTPException(status_code=401, detail="Authentication required")

    now = datetime.now(timezone.utc)
    if days >= 3650:
        all_rows = db.query(Complaint).all()
        prev_rows: List[Complaint] = []
        range_start = now - timedelta(days=90)
    else:
        range_start = now - timedelta(days=days)
        prev_start = range_start - timedelta(days=days)
        all_rows = db.query(Complaint).filter(Complaint.created_at >= range_start).all()
        prev_rows = db.query(Complaint).filter(Complaint.created_at >= prev_start, Complaint.created_at < range_start).all()

    # Customer role sees only their own complaints
    if user["role"] == "customer":
        all_rows = [c for c in all_rows if c.customer_email == user.get("email") or c.customer_user_id == int(user["id"])]
        prev_rows = [c for c in prev_rows if c.customer_email == user.get("email") or c.customer_user_id == int(user["id"])]

    def count_buckets(rows: List[Complaint]) -> Dict[str, int]:
        total = len(rows)
        resolved = sum(1 for c in rows if c.status in ("Resolved", "Closed"))
        pending = sum(1 for c in rows if c.status not in ("Resolved", "Closed", "Escalated"))
        urgent = sum(1 for c in rows if c.priority in ("P0", "P1") and c.status not in ("Resolved", "Closed"))
        return {"total": total, "resolved": resolved, "pending": pending, "urgent": urgent}

    curr = count_buckets(all_rows)
    prev = count_buckets(prev_rows)

    # Scoped all-time totals (NEVER leak global counts to customer role!)
    scoped_all_q = _customer_filter(db.query(Complaint), user)
    total_all = scoped_all_q.count()
    resolved_all = scoped_all_q.filter(Complaint.status.in_(["Resolved", "Closed"])).count()
    pending_all = scoped_all_q.filter(~Complaint.status.in_(["Resolved", "Closed", "Escalated"])).count()
    urgent_all = scoped_all_q.filter(Complaint.priority.in_(["P0", "P1"]), ~Complaint.status.in_(["Resolved", "Closed"])).count()

    use_range = days < 3650
    kpi_vals = curr if (use_range and curr["total"] > 0) else {"total": total_all, "resolved": resolved_all, "pending": pending_all, "urgent": urgent_all}

    # Overview daily buckets (smooth line series matching exact date range)
    chart_days = min(days, 90)
    buckets_total: Dict[str, int] = {}
    buckets_resolved: Dict[str, int] = {}
    buckets_pending: Dict[str, int] = {}
    buckets_urgent: Dict[str, int] = {}

    # Choose appropriate stride for readability (7D daily, 30D 3-day buckets, 90D 6-day buckets)
    stride = 1 if chart_days <= 10 else (2 if chart_days <= 30 else 6)
    step_labels: List[str] = []
    step_dates: List[datetime] = []
    cur_dt = now - timedelta(days=chart_days)
    while cur_dt <= now + timedelta(hours=1):
        lbl = cur_dt.strftime("%b %d").replace(" 0", " ")
        step_labels.append(lbl)
        step_dates.append(cur_dt)
        buckets_total[lbl] = 0
        buckets_resolved[lbl] = 0
        buckets_pending[lbl] = 0
        buckets_urgent[lbl] = 0
        cur_dt += timedelta(days=stride)

    for c in all_rows:
        ts = c.created_at if (c.created_at and c.created_at.tzinfo) else (c.created_at.replace(tzinfo=timezone.utc) if c.created_at else now)
        best_lbl = step_labels[0]
        for idx, sdt in enumerate(step_dates):
            if ts >= sdt - timedelta(days=stride / 2):
                best_lbl = step_labels[idx]
        buckets_total[best_lbl] += 1
        if c.status in ("Resolved", "Closed"):
            buckets_resolved[best_lbl] += 1
        elif c.priority in ("P0", "P1"):
            buckets_urgent[best_lbl] += 1
        else:
            buckets_pending[best_lbl] += 1

    # Category distribution (top 3 + Others — exact percentages summing to 100%!)
    cfg = load_config()
    label_map = {c["name"]: c.get("display_label", c["name"]) for c in cfg.get("categories", [])}
    cat_counts = Counter(c.category for c in all_rows)
    top_cats = cat_counts.most_common(3)
    top_sum = sum(v for _, v in top_cats)
    others_count = max(0, len(all_rows) - top_sum)
    cat_items = []
    tot_for_pct = max(1, len(all_rows))
    for k, v in top_cats:
        cat_items.append({"key": k, "label": label_map.get(k, k), "count": v, "pct": round((v / tot_for_pct) * 100, 1)})
    if others_count > 0:
        cat_items.append({"key": "Others", "label": "Others", "count": others_count, "pct": round((others_count / tot_for_pct) * 100, 1)})

    # Ensure rounded percentages sum to exactly 100.0 when rows exist
    if cat_items and len(all_rows) > 0:
        diff = round(100.0 - sum(i["pct"] for i in cat_items), 1)
        cat_items[-1]["pct"] = round(max(0.0, cat_items[-1]["pct"] + diff), 1)

    # Sentiment distribution (Positive, Neutral, Negative [incl. Strongly Negative])
    s_pos = sum(1 for c in all_rows if c.sentiment == "Positive")
    s_neu = sum(1 for c in all_rows if c.sentiment == "Neutral")
    s_neg = sum(1 for c in all_rows if c.sentiment in ("Negative", "Strongly Negative"))
    s_tot = max(1, s_pos + s_neu + s_neg)
    pos_pct = round((s_pos / s_tot) * 100, 1)
    neu_pct = round((s_neu / s_tot) * 100, 1)
    neg_pct = round(max(0.0, 100.0 - pos_pct - neu_pct), 1) if (s_pos + s_neu + s_neg) > 0 else 0.0

    dominant_label, dominant_pct = max(
        [("Positive", pos_pct), ("Neutral", neu_pct), ("Negative", neg_pct)],
        key=lambda x: x[1],
    )

    return {
        "days": days,
        "kpis": {
            "total": {"value": kpi_vals["total"], "trend": _pct_change(curr["total"], prev["total"]), "spark": list(buckets_total.values())[-10:]},
            "resolved": {"value": kpi_vals["resolved"], "trend": _pct_change(curr["resolved"], prev["resolved"]), "spark": list(buckets_resolved.values())[-10:]},
            "pending": {"value": kpi_vals["pending"], "trend": _pct_change(curr["pending"], prev["pending"]), "spark": list(buckets_pending.values())[-10:]},
            "urgent": {"value": kpi_vals["urgent"], "trend": _pct_change(curr["urgent"], prev["urgent"]), "spark": list(buckets_urgent.values())[-10:]},
        },
        "overview": {
            "labels": step_labels,
            "values": list(buckets_total.values()),
        },
        "categories": {
            "total": len(all_rows),
            "items": cat_items,
        },
        "sentiment": {
            "total": s_pos + s_neu + s_neg,
            "dominant_label": dominant_label,
            "dominant_pct": round(dominant_pct),
            "items": [
                {"label": "Positive", "count": s_pos, "pct": pos_pct},
                {"label": "Neutral", "count": s_neu, "pct": neu_pct},
                {"label": "Negative", "count": s_neg, "pct": neg_pct},
            ],
        },
    }


@app.get("/api/complaints/recent")
def api_recent_complaints(
    request: Request,
    quick_filter: str = Query("all"),
    search: str = Query(""),
    department: str = Query(""),
    category: str = Query(""),
    limit: int = Query(8, ge=1, le=50),
    db: Session = Depends(get_db),
):
    user = get_session_user(request)
    if not user:
        raise HTTPException(status_code=401, detail="Authentication required")

    q = db.query(Complaint)
    if user["role"] == "customer":
        q = q.filter(or_(Complaint.customer_email == user.get("email"), Complaint.customer_user_id == int(user["id"])))

    qf = quick_filter.lower()
    if qf == "urgent":
        q = q.filter(Complaint.priority.in_(["P0", "P1"]), ~Complaint.status.in_(["Resolved", "Closed"]))
    elif qf == "pending":
        q = q.filter(~Complaint.status.in_(["Resolved", "Closed", "Escalated"]))
    elif qf == "resolved":
        q = q.filter(Complaint.status.in_(["Resolved", "Closed"]))

    if department:
        q = q.filter(Complaint.department == department)
    if category:
        q = q.filter(Complaint.category == category)
    if search.strip():
        like = f"%{search.strip()}%"
        q = q.filter(or_(
            Complaint.complaint_id.ilike(like),
            Complaint.customer_name.ilike(like),
            Complaint.title.ilike(like),
            Complaint.category.ilike(like),
            Complaint.department.ilike(like),
        ))

    rows = q.order_by(Complaint.created_at.desc()).limit(limit).all()
    now = datetime.now(timezone.utc)
    data = []
    for c in rows:
        sla_info = compute_sla_badge(c, now)
        prio_label = {"P0": "Critical", "P1": "High", "P2": "Medium", "P3": "Low"}.get(c.priority, "Medium")
        data.append({
            "complaint_id": c.complaint_id,
            "customer_name": c.customer_name,
            "title": c.title,
            "category": c.category,
            "priority": c.priority,
            "priority_label": prio_label,
            "status": c.status,
            "department": c.department,
            "date": c.created_at.strftime("%b %d, %Y").replace(" 0", " ") if c.created_at else "",
            "age_label": sla_info.get("short", ""),
            "sla_label": sla_info.get("label", ""),
            "sla_state": sla_info.get("state", "normal"),
            "is_urgent_or_pending": c.status not in ("Resolved", "Closed"),
        })
    return {"items": data, "count": len(data)}


@app.post("/api/assistant/query")
def api_assistant_query(request: Request, body: Dict[str, Any], db: Session = Depends(get_db)):
    user = get_session_user(request)
    if not user:
        raise HTTPException(status_code=401, detail="Authentication required")
    verify_csrf_token(request, body.get("csrf_token") if isinstance(body, dict) else None)
    return answer_assistant_query(db, str(body.get("question", "")), user=user)


@app.post("/api/notifications/mark-read")
def api_mark_notifications_read(request: Request, db: Session = Depends(get_db)):
    user = get_session_user(request)
    if not user:
        raise HTTPException(status_code=401, detail="Authentication required")
    verify_csrf_token(request, None)
    if user.get("role") == "customer":
        db.query(Notification).filter(
            Notification.is_read.is_(False),
            Notification.target_role == "customer",
            Notification.target_user_id == int(user["id"]),
        ).update({"is_read": True})
    else:
        db.query(Notification).filter(
            Notification.is_read.is_(False),
            or_(Notification.target_role == "staff", Notification.target_role.is_(None)),
        ).update({"is_read": True})
    db.commit()
    return {"ok": True}


# ------------------------------------------------------------------
# Complaints Listing, Submission, Detail & Manual Review Actions
# ------------------------------------------------------------------

@app.get("/complaints", response_class=HTMLResponse)
def complaints_list_page(
    request: Request,
    filter: str = Query("all"),
    search: str = Query(""),
    category: str = Query(""),
    department: str = Query(""),
    priority: str = Query(""),
    sentiment: str = Query(""),
    status: str = Query(""),
    escalation: str = Query(""),
    date_from: str = Query(""),
    date_to: str = Query(""),
    sort: str = Query("newest"),
    page: int = Query(1, ge=1),
    db: Session = Depends(get_db),
):
    user = _redirect_or_user(request)
    if not user:
        return RedirectResponse(url="/login", status_code=302)

    q = db.query(Complaint)
    if user["role"] == "customer":
        q = q.filter(or_(Complaint.customer_email == user.get("email"), Complaint.customer_user_id == int(user["id"])))

    qf = filter.lower()
    if qf == "urgent":
        q = q.filter(Complaint.priority.in_(["P0", "P1"]), ~Complaint.status.in_(["Resolved", "Closed"]))
    elif qf == "pending":
        q = q.filter(~Complaint.status.in_(["Resolved", "Closed", "Escalated"]))
    elif qf == "resolved":
        q = q.filter(Complaint.status.in_(["Resolved", "Closed"]))
    elif qf == "escalated":
        q = q.filter(Complaint.escalation_required.is_(True))
    elif qf == "manual_review":
        q = q.filter(Complaint.needs_manual_review.is_(True))

    if search.strip():
        like = f"%{search.strip()}%"
        q = q.filter(or_(
            Complaint.complaint_id.ilike(like),
            Complaint.customer_name.ilike(like),
            Complaint.title.ilike(like),
            Complaint.order_ref.ilike(like),
        ))
    if category:
        q = q.filter(Complaint.category == category)
    if department:
        q = q.filter(Complaint.department == department)
    if priority:
        q = q.filter(Complaint.priority == priority)
    if sentiment:
        q = q.filter(Complaint.sentiment == sentiment)
    if status:
        q = q.filter(Complaint.status == status)
    if escalation == "yes":
        q = q.filter(Complaint.escalation_required.is_(True))
    elif escalation == "no":
        q = q.filter(Complaint.escalation_required.is_(False))
    if date_from:
        try:
            df = datetime.strptime(date_from, "%Y-%m-%d").replace(tzinfo=timezone.utc)
            q = q.filter(Complaint.created_at >= df)
        except ValueError:
            raise HTTPException(status_code=400, detail="Invalid date_from format. Expected YYYY-MM-DD.")
    if date_to:
        try:
            dt = datetime.strptime(date_to, "%Y-%m-%d").replace(tzinfo=timezone.utc) + timedelta(days=1)
            q = q.filter(Complaint.created_at < dt)
        except ValueError:
            raise HTTPException(status_code=400, detail="Invalid date_to format. Expected YYYY-MM-DD.")

    per_page = 18
    total = q.count()
    order_clause = {
        "oldest": Complaint.created_at.asc(),
        "priority": Complaint.priority.asc(),
        "sla": Complaint.sla_due_at.asc(),
    }.get(sort, Complaint.created_at.desc())
    items = q.order_by(order_clause, Complaint.created_at.desc()).offset((page - 1) * per_page).limit(per_page).all()
    now = datetime.now(timezone.utc)
    enriched = [{"c": c, "sla": compute_sla_badge(c, now), "prio_label": {"P0": "Critical", "P1": "High", "P2": "Medium", "P3": "Low"}.get(c.priority, "Medium")} for c in items]

    cfg = load_config()
    ctx = _base_ctx(request, db, "complaints", user)
    ctx.update({
        "items": enriched,
        "total": total,
        "page": page,
        "total_pages": max(1, (total + per_page - 1) // per_page),
        "filters": {"filter": filter, "search": search, "category": category, "department": department, "priority": priority, "sentiment": sentiment, "status": status, "escalation": escalation, "date_from": date_from, "date_to": date_to, "sort": sort},
        "categories": [c["name"] for c in cfg.get("categories", [])],
        "departments": [d["name"] for d in cfg.get("departments", [])],
        "statuses": cfg.get("statuses", []),
    })
    return templates.TemplateResponse(request, "complaints.html", ctx)


@app.get("/complaints/new", response_class=HTMLResponse)
def new_complaint_page(request: Request, db: Session = Depends(get_db)):
    user = _redirect_or_user(request)
    if not user:
        return RedirectResponse(url="/login", status_code=302)
    ctx = _base_ctx(request, db, "complaints", user)
    ctx["tones"] = load_config().get("response_tones", ["Professional", "Empathetic", "Concise", "Formal"])
    ctx["error"] = ""
    return templates.TemplateResponse(request, "complaint_new.html", ctx)


@app.post("/complaints/new")
async def submit_complaint_form(
    request: Request,
    title: str = Form(...),
    description: str = Form(...),
    customer_name: str = Form(...),
    customer_email: str = Form(""),
    customer_type: str = Form("Standard"),
    product_name: str = Form(""),
    order_ref: str = Form(""),
    channel: str = Form("Web Form"),
    preferred_contact: str = Form("Email"),
    previous_complaint_ref: str = Form(""),
    requested_resolution: str = Form(""),
    response_tone: str = Form("Professional"),
    csrf_token: str = Form(""),
    attachment: Optional[UploadFile] = File(None),
    db: Session = Depends(get_db),
):
    user = _redirect_or_user(request)
    if not user:
        return RedirectResponse(url="/login", status_code=302)
    verify_csrf_token(request, csrf_token)

    attachments_meta: List[Dict[str, Any]] = []
    if attachment and attachment.filename:
        raw_bytes = await attachment.read()
        ext = Path(attachment.filename).suffix.lower()
        if ext not in {".pdf", ".docx", ".png", ".jpg", ".jpeg", ".txt", ".csv"}:
            ctx = _base_ctx(request, db, "complaints", user)
            ctx["tones"] = load_config().get("response_tones", ["Professional", "Empathetic", "Concise", "Formal"])
            ctx["error"] = f"Unsupported attachment file type '{ext}'."
            return templates.TemplateResponse(request, "complaint_new.html", ctx, status_code=400)
        if not _verify_file_magic(ext, raw_bytes):
            ctx = _base_ctx(request, db, "complaints", user)
            ctx["tones"] = load_config().get("response_tones", ["Professional", "Empathetic", "Concise", "Formal"])
            ctx["error"] = f"File content does not match the '{ext}' extension."
            return templates.TemplateResponse(request, "complaint_new.html", ctx, status_code=400)
        if len(raw_bytes) > 10 * 1024 * 1024:
            ctx = _base_ctx(request, db, "complaints", user)
            ctx["tones"] = load_config().get("response_tones", ["Professional", "Empathetic", "Concise", "Formal"])
            ctx["error"] = "Attachment exceeds 10 MB limit."
            return templates.TemplateResponse(request, "complaint_new.html", ctx, status_code=400)
        UPLOADS_DIR.mkdir(parents=True, exist_ok=True)
        orig_name = Path(attachment.filename).name
        safe_fname = f"{uuid.uuid4().hex}_{re.sub(r'[^A-Za-z0-9._-]', '_', orig_name)}"
        (UPLOADS_DIR / safe_fname).write_bytes(raw_bytes)
        attachments_meta.append({"name": orig_name, "stored_as": safe_fname, "size_bytes": len(raw_bytes)})

    res = process_and_store_complaint(
        db,
        payload={
            "title": title,
            "description": description,
            "customer_name": customer_name,
            "customer_email": customer_email,
            "customer_type": customer_type,
            "product_name": product_name,
            "order_ref": order_ref,
            "channel": channel,
            "preferred_contact": preferred_contact,
            "previous_complaint_ref": previous_complaint_ref,
            "requested_resolution": requested_resolution,
            "attachments_meta": attachments_meta,
            "customer_user_id": int(user["id"]) if user["role"] == "customer" else None,
        },
        actor_name=user["full_name"],
        actor_role=user["role"],
        response_tone=response_tone,
    )
    if not res["ok"]:
        ctx = _base_ctx(request, db, "complaints", user)
        ctx["tones"] = load_config().get("response_tones", ["Professional", "Empathetic", "Concise", "Formal"])
        ctx["error"] = " ".join(res["errors"])
        return templates.TemplateResponse(request, "complaint_new.html", ctx, status_code=400)
    return RedirectResponse(url=f"/complaints/{res['complaint'].complaint_id}", status_code=302)


@app.get("/complaints/{complaint_id}", response_class=HTMLResponse)
def complaint_detail_page(request: Request, complaint_id: str, msg: str = "", db: Session = Depends(get_db)):
    user = _redirect_or_user(request)
    if not user:
        return RedirectResponse(url="/login", status_code=302)
    c = db.query(Complaint).filter(Complaint.complaint_id == complaint_id).first()
    if not c:
        raise HTTPException(status_code=404, detail="Complaint not found")
    if not user_owns_complaint(user, c):
        raise HTTPException(status_code=403, detail="You are not authorized to view this complaint.")
    is_customer = user.get("role") == "customer"
    latest_run = None if is_customer else db.query(AnalysisRun).filter(AnalysisRun.complaint_pk == c.id).order_by(AnalysisRun.created_at.desc()).first()
    audits = [] if is_customer else db.query(AuditLog).filter(AuditLog.complaint_pk == c.id).order_by(AuditLog.created_at.desc()).all()
    follow_ups = [] if is_customer else db.query(FollowUp).filter(FollowUp.complaint_pk == c.id).order_by(FollowUp.scheduled_for.asc()).all()
    msg_q = db.query(ComplaintMessage).filter(ComplaintMessage.complaint_pk == c.id)
    if is_customer:
        msg_q = msg_q.filter(ComplaintMessage.is_internal.is_(False))
    messages = msg_q.order_by(ComplaintMessage.created_at.asc()).all()
    staff_users = [] if is_customer else db.query(User).filter(User.role != "customer", User.is_active.is_(True)).order_by(User.full_name).all()
    policy_chunk = None
    if c.chunk_id:
        policy_chunk = db.query(PolicyChunk).filter(PolicyChunk.chunk_id == c.chunk_id).first()
    elif c.policy_id and c.policy_id != "UNAVAILABLE":
        policy_chunk = db.query(PolicyChunk).filter(PolicyChunk.document_id == c.policy_id).first()
    progress_step = 3 if c.status in ("Resolved", "Closed") else (2 if c.status in ("Assigned", "In Progress", "Escalated", "Awaiting Customer", "Reopened") else 1)
    cfg = load_config()
    ctx = _base_ctx(request, db, "complaints", user)
    ctx.update({
        "c": c,
        "sla": compute_sla_badge(c),
        "run": latest_run,
        "audits": audits,
        "follow_ups": follow_ups,
        "messages": messages,
        "staff_users": staff_users,
        "progress_step": progress_step,
        "policy_chunk": policy_chunk,
        "is_customer": is_customer,
        "msg": msg,
        "categories": [x["name"] for x in cfg.get("categories", [])],
        "departments": [x["name"] for x in cfg.get("departments", [])],
        "statuses": cfg.get("statuses", []),
    })
    return templates.TemplateResponse(request, "complaint_detail.html", ctx)


@app.get("/complaints/{complaint_id}/attachments/{stored_as}")
def download_complaint_attachment(request: Request, complaint_id: str, stored_as: str, db: Session = Depends(get_db)):
    user = _redirect_or_user(request)
    if not user:
        raise HTTPException(status_code=401, detail="Authentication required")
    c = db.query(Complaint).filter(Complaint.complaint_id == complaint_id).first()
    if not c:
        raise HTTPException(status_code=404, detail="Complaint not found")
    if not user_owns_complaint(user, c):
        raise HTTPException(status_code=403, detail="Not authorized to access this attachment")
    safe_name = Path(stored_as).name
    allowed_names = {a.get("stored_as") for a in (c.attachments_meta or [])}
    if safe_name not in allowed_names:
        raise HTTPException(status_code=404, detail="Attachment not found")
    target = (UPLOADS_DIR / safe_name).resolve()
    if not str(target).startswith(str(UPLOADS_DIR.resolve())) or not target.is_file():
        raise HTTPException(status_code=404, detail="Attachment file missing")
    return FileResponse(path=str(target), filename=safe_name)


@app.post("/complaints/{complaint_id}/action")
def complaint_reviewer_action(
    request: Request,
    complaint_id: str,
    action: str = Form(...),
    new_category: str = Form(""),
    new_department: str = Form(""),
    new_status: str = Form(""),
    response_tone: str = Form("Professional"),
    edited_response: str = Form(""),
    comment: str = Form(""),
    csrf_token: str = Form(""),
    db: Session = Depends(get_db),
):
    user = _redirect_or_user(request)
    if not user:
        return RedirectResponse(url="/login", status_code=302)
    verify_csrf_token(request, csrf_token)
    if user["role"] == "customer":
        raise HTTPException(status_code=403, detail="Customers cannot perform reviewer actions")
    if action in ("approve", "reject", "modify", "reclassify", "reassign", "escalate", "regenerate", "edit_response", "close", "reopen"):
        _enforce_role(user, ["reviewer", "manager", "admin"])

    c = db.query(Complaint).filter(Complaint.complaint_id == complaint_id).first()
    if not c:
        raise HTTPException(status_code=404, detail="Complaint not found")

    orig = {"status": c.status, "category": c.category, "department": c.department, "verification_status": c.verification_status}
    if action == "approve":
        c.verification_status = "Verified"
        c.needs_manual_review = False
        c.needs_revalidation = False
        if c.status in ("New", "Analyzed"):
            c.status = "Assigned"
    elif action == "resolve":
        c.status = "Resolved"
        c.resolved_at = datetime.now(timezone.utc)
        c.needs_manual_review = False
        c.sla_at_risk = False
        db.add(SLAEvent(complaint_pk=c.id, complaint_id=c.complaint_id, event_type="resolved", due_at=c.sla_due_at, note=f"Resolved by {user['full_name']}."))
        if c.customer_user_id:
            db.add(Notification(title=f"Complaint Resolved: {c.complaint_id}", message="Your complaint has been marked resolved. Open it to review the outcome.", severity="info", link_url=f"/complaints/{c.complaint_id}", target_role="customer", target_user_id=c.customer_user_id))
    elif action == "close":
        c.status = "Closed"
        if not c.resolved_at:
            c.resolved_at = datetime.now(timezone.utc)
        c.needs_manual_review = False
        c.sla_at_risk = False
        db.add(SLAEvent(complaint_pk=c.id, complaint_id=c.complaint_id, event_type="resolved", due_at=c.sla_due_at, note=f"Closed by {user['full_name']}."))
    elif action == "reopen":
        c.status = "Reopened"
        c.resolved_at = None
        c.needs_manual_review = True
        db.add(SLAEvent(complaint_pk=c.id, complaint_id=c.complaint_id, event_type="risk_warning", due_at=c.sla_due_at, note=f"Reopened by {user['full_name']}."))
    elif action == "reject":
        c.verification_status = "Overridden"
        c.status = "In Progress"
        c.needs_manual_review = True
    elif action == "escalate":
        c.escalation_required = True
        c.escalation_level = "Critical Management Escalation"
        c.priority = "P0"
        c.urgency = "Critical"
        c.status = "Escalated"
        db.add(SLAEvent(complaint_pk=c.id, complaint_id=c.complaint_id, event_type="risk_warning", due_at=c.sla_due_at, note="Escalated to P0."))
        db.add(EscalationRecord(
            complaint_pk=c.id, complaint_id=c.complaint_id, reason=comment or "Manual escalation to P0 by reviewer.",
            priority="P0", escalation_level="Critical Management Escalation", department=c.department,
            responsible_agent=user["full_name"], status="Open",
        ))
    elif action == "reclassify" and new_category:
        c.category = new_category
        c.verification_status = "Overridden"
    elif action == "reassign" and new_department:
        c.department = new_department
        c.verification_status = "Overridden"
    elif action == "edit_response" and edited_response.strip():
        old_resp = c.customer_response
        c.customer_response = edited_response.strip()[:4000]
        orig["customer_response_len"] = len(old_resp or "")
        comment = comment or "Agent edited draft customer response."
    elif action == "regenerate":
        from comparison_engine.comparator import compare_pipelines
        from genai_pipeline.pipeline import run_genai_pipeline
        from knowledge_base.engine import detect_policy_conflicts, retrieve_relevant_chunks
        from python_validation.validator import classify_deterministic, run_python_validation
        full_text = f"{c.title} {c.description}"
        hint_cat = classify_deterministic(full_text, load_config())["primary_category"]
        retrieved = retrieve_relevant_chunks(db, full_text, category=hint_cat, top_k=4, include_inactive=False, enforce_min_relevance=True)
        retrieved_all = retrieve_relevant_chunks(db, full_text, category=hint_cat, top_k=5, include_inactive=True, enforce_min_relevance=True)
        conflict = detect_policy_conflicts(retrieved_all)
        active_ids = [d.document_id for d in db.query(PolicyDocument.document_id).filter(PolicyDocument.status == "Active").all()]
        p_in = {"complaint_id": c.complaint_id, "title": c.title, "description": c.description, "customer_name": c.customer_name, "customer_type": c.customer_type, "order_ref": c.order_ref or "", "product_name": c.product_name or "", "channel": c.channel}
        p1 = run_genai_pipeline(p_in, retrieved_chunks=retrieved, conflict_info=conflict, valid_policy_ids=active_ids, repeat_info={"repeat_count": 1 if c.is_repeat else 0}, response_tone=response_tone)
        p2 = run_python_validation(p_in, p1["output"], retrieved_all, conflict, active_ids, {"repeat_count": 1 if c.is_repeat else 0})
        cmp_r = compare_pipelines(p1, p2)
        c.customer_response = p1["output"].get("customer_response", c.customer_response)
        c.verification_score = cmp_r["verification_score"]
        c.verification_status = cmp_r["verification_status"]
        c.needs_manual_review = cmp_r["needs_manual_review"]
        c.manual_review_reasons = cmp_r["manual_review_reasons"]
        db.add(AnalysisRun(
            complaint_pk=c.id, complaint_id=c.complaint_id, prompt_version=p1["prompt_version"],
            genai_provider=p1["genai_provider"], model_name=p1["model_name"], execution_mode=p1["execution_mode"],
            policy_version=c.policy_version, retry_count=p1["retry_count"], latency_ms=p1["latency_ms"],
            schema_valid=p1["schema_valid"], schema_errors=p1["schema_errors"], genai_output_json=p1["output"],
            python_validation_json=p2, comparison_json=cmp_r, hallucination_flags=p2["hallucination_flags"],
            unsupported_promise_flags=p2["unsupported_promise_flags"], contradiction_flags=p2["contradiction_flags"],
            verification_score=cmp_r["verification_score"], verification_status=cmp_r["verification_status"],
        ))
        comment = comment or f"Regenerated response ({response_tone}) via {p1['execution_mode']} & re-validated ({cmp_r['overall_validation_label']})."
    elif action == "modify":
        if new_category:
            c.category = new_category
        if new_department:
            c.department = new_department
        if new_status:
            c.status = new_status
            if new_status in ("Resolved", "Closed") and not c.resolved_at:
                c.resolved_at = datetime.now(timezone.utc)
        c.verification_status = "Overridden"
        c.needs_manual_review = False
    elif action == "comment":
        comment = comment or "Reviewer added an internal note."

    c.updated_at = datetime.now(timezone.utc)
    db.add(AuditLog(
        complaint_pk=c.id,
        complaint_id=c.complaint_id,
        actor_name=user["full_name"],
        actor_role=user["role"],
        action=f"reviewer_{action}",
        original_value=orig,
        new_value={"status": c.status, "category": c.category, "department": c.department, "verification_status": c.verification_status},
        comment=comment or f"Action '{action}' applied by {user['full_name']}.",
    ))
    db.commit()
    return RedirectResponse(url=f"/complaints/{complaint_id}?msg=Action+'{action}'+saved+and+logged+to+audit+trail.", status_code=302)


# ------------------------------------------------------------------
# AI Analysis, Resolution Center, Reports & Settings Pages
# ------------------------------------------------------------------

@app.get("/ai-analysis", response_class=HTMLResponse)
def ai_analysis_page(request: Request, db: Session = Depends(get_db)):
    user = _redirect_or_user(request)
    if not user:
        return RedirectResponse(url="/login", status_code=302)
    _enforce_role(user, ["reviewer", "manager", "admin"])
    runs = (
        db.query(AnalysisRun, Complaint)
        .join(Complaint, AnalysisRun.complaint_pk == Complaint.id)
        .order_by(AnalysisRun.created_at.desc())
        .limit(40)
        .all()
    )
    total_runs = db.query(AnalysisRun).count()
    verified_runs = db.query(AnalysisRun).filter(AnalysisRun.verification_status == "Verified").count()
    manual_runs = db.query(AnalysisRun).filter(AnalysisRun.verification_status == "Manual Review").count()
    avg_score = db.query(func.avg(AnalysisRun.verification_score)).scalar() or 0.0
    adv_count = db.query(Complaint).filter(Complaint.is_adversarial.is_(True)).count()

    reg_path = BASE_DIR / "prompt_templates" / "registry.json"
    registry = json.loads(reg_path.read_text(encoding="utf-8")) if reg_path.exists() else {"templates": []}

    ctx = _base_ctx(request, db, "ai_analysis", user)
    ctx.update({
        "runs": runs,
        "stats": {
            "total": total_runs,
            "verified": verified_runs,
            "manual": manual_runs,
            "avg_score": round(float(avg_score), 1),
            "agreement_pct": round((verified_runs / max(1, total_runs)) * 100, 1),
            "adversarial_blocked": adv_count,
        },
        "registry": registry,
        "gemini_status": get_gemini_status(),
        "gemini_configured": get_gemini_status()["configured"],
    })
    return templates.TemplateResponse(request, "ai_analysis.html", ctx)


@app.post("/api/admin/gemini/check")
def api_gemini_check(request: Request):
    user = get_session_user(request)
    if not user:
        raise HTTPException(status_code=401, detail="Authentication required")
    _enforce_role(user, ["admin", "manager", "reviewer"])
    verify_csrf_token(request, None)
    return check_gemini_connectivity()


@app.get("/api/policies/{doc_id}/chunks")
def api_policy_chunks(request: Request, doc_id: str, db: Session = Depends(get_db)):
    user = get_session_user(request)
    if not user:
        raise HTTPException(status_code=401, detail="Authentication required")
    _enforce_role(user, ["reviewer", "manager", "admin"])
    doc = db.query(PolicyDocument).filter(PolicyDocument.document_id == doc_id).first()
    if not doc:
        raise HTTPException(status_code=404, detail="Policy document not found")
    chunks = db.query(PolicyChunk).filter(PolicyChunk.policy_doc_id == doc.id).order_by(PolicyChunk.page_number, PolicyChunk.id).all()
    return {
        "document_id": doc.document_id,
        "title": doc.title,
        "version": doc.version,
        "status": doc.status,
        "chunks": [{"chunk_id": ch.chunk_id, "section": ch.section, "heading": ch.heading, "page": ch.page_number, "text": ch.text} for ch in chunks],
    }


@app.get("/api/policies/{doc_id}/download")
def api_policy_download(request: Request, doc_id: str, db: Session = Depends(get_db)):
    user = get_session_user(request)
    if not user:
        raise HTTPException(status_code=401, detail="Authentication required")
    _enforce_role(user, ["reviewer", "manager", "admin"])
    doc = db.query(PolicyDocument).filter(PolicyDocument.document_id == doc_id).first()
    if not doc:
        raise HTTPException(status_code=404, detail="Policy document not found")
    docs_dir = (BASE_DIR / "sample_documents").resolve()
    target = (docs_dir / Path(doc.file_name).name).resolve()
    if not str(target).startswith(str(docs_dir)) or not target.is_file():
        raise HTTPException(status_code=404, detail="Policy file missing on disk")
    return FileResponse(path=str(target), filename=Path(doc.file_name).name)


@app.get("/resolution-center", response_class=HTMLResponse)
def resolution_center_page(
    request: Request,
    msg: str = "",
    kb_search: str = "",
    kb_status: str = "",
    kb_type: str = "",
    db: Session = Depends(get_db),
):
    user = _redirect_or_user(request)
    if not user:
        return RedirectResponse(url="/login", status_code=302)
    _enforce_role(user, ["reviewer", "manager", "admin"])
    queue = (
        db.query(Complaint)
        .filter(or_(Complaint.needs_manual_review.is_(True), Complaint.escalation_required.is_(True)), ~Complaint.status.in_(["Resolved", "Closed"]))
        .order_by(Complaint.priority.asc(), Complaint.created_at.desc())
        .limit(35)
        .all()
    )
    pq = db.query(PolicyDocument)
    if kb_search.strip():
        like = f"%{kb_search.strip()}%"
        pq = pq.filter(or_(PolicyDocument.document_id.ilike(like), PolicyDocument.title.ilike(like), PolicyDocument.category.ilike(like)))
    if kb_status:
        pq = pq.filter(PolicyDocument.status == kb_status)
    if kb_type:
        pq = pq.filter(PolicyDocument.doc_type == kb_type)
    policies = pq.order_by(PolicyDocument.status.asc(), PolicyDocument.precedence_rank.asc()).all()
    rules = load_rule_matrix()[:40]
    ctx = _base_ctx(request, db, "resolution", user)
    ctx.update({
        "queue": queue,
        "policies": policies,
        "kb_filters": {"search": kb_search, "status": kb_status, "doc_type": kb_type},
        "rules": rules,
        "total_rules": len(load_rule_matrix()),
        "total_escalation_rules": len(load_escalation_rules()),
        "total_routing_rules": len(load_routing_rules()),
        "categories": [c["name"] for c in load_config().get("categories", [])],
        "msg": msg,
    })
    return templates.TemplateResponse(request, "resolution_center.html", ctx)


@app.post("/api/policies/upload")
async def upload_policy_document(
    request: Request,
    document_id: str = Form(...),
    title: str = Form(...),
    category: str = Form(...),
    doc_type: str = Form("Active Policy"),
    version: str = Form("1.0"),
    status: str = Form("Active"),
    effective_date: str = Form(...),
    supersedes_document_id: str = Form(""),
    csrf_token: str = Form(""),
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
):
    user = _redirect_or_user(request)
    if not user:
        return RedirectResponse(url="/login", status_code=302)
    _enforce_role(user, ["admin"])
    verify_csrf_token(request, csrf_token)
    content = await file.read()
    ext = Path(file.filename or "").suffix.lower()
    if not _verify_file_magic(ext, content):
        return RedirectResponse(url="/resolution-center?msg=Error:+File+content+does+not+match+extension.", status_code=302)
    existing_hashes = {d.content_hash for d in db.query(PolicyDocument.content_hash).all()}
    ok, errs = validate_upload_document(
        file_name=file.filename or "",
        content=content,
        document_id=document_id,
        version=version,
        effective_date=effective_date,
        category=category,
        existing_hashes=existing_hashes,
    )
    if not ok:
        return RedirectResponse(url=f"/resolution-center?msg={quote_plus('Error: ' + ' '.join(errs)[:160])}", status_code=302)

    save_dir = BASE_DIR / "sample_documents"
    save_dir.mkdir(parents=True, exist_ok=True)
    raw_doc_name = re.sub(r"[^A-Za-z0-9._-]", "_", Path(file.filename or "doc.pdf").name)
    safe_name = f"{document_id.strip().upper()}_v{version}_{raw_doc_name}"
    (save_dir / safe_name).write_bytes(content)

    pages = parse_document_pages(safe_name, content)
    chunks, inj = chunk_document(document_id.strip().upper(), title.strip(), version.strip(), pages)
    rank = load_config().get("policy_precedence", {}).get(doc_type, 1)

    pdoc = PolicyDocument(
        document_id=document_id.strip().upper(),
        title=title.strip(),
        category=category.strip(),
        doc_type=doc_type,
        version=version.strip(),
        status=status,
        precedence_rank=rank,
        effective_date=effective_date.strip(),
        file_name=safe_name,
        file_format=Path(safe_name).suffix.lower().lstrip("."),
        file_size_bytes=len(content),
        content_hash=compute_sha256(content),
        has_injection_warning=inj["has_injection_warning"],
        injection_details=inj["matches"],
        supersedes_document_id=supersedes_document_id.strip().upper() or None,
    )
    db.add(pdoc)
    db.flush()
    for ch in chunks:
        db.add(PolicyChunk(
            chunk_id=ch["chunk_id"],
            policy_doc_id=pdoc.id,
            document_id=ch["document_id"],
            section=ch["section"],
            heading=ch["heading"],
            page_number=ch["page_number"],
            version=ch["version"],
            text=ch["text"],
        ))
    db.commit()

    impact_note = ""
    if status == "Active":
        impact = run_policy_impact_analysis(db, pdoc, supersedes_document_id.strip().upper() or None)
        impact_note = f" | Impact: {impact['affected_open_complaints_count']} open complaint(s) flagged for revalidation."

    return RedirectResponse(url=f"/resolution-center?msg=Uploaded+{pdoc.document_id}+({len(chunks)}+chunks){impact_note}", status_code=302)


@app.get("/reports", response_class=HTMLResponse)
def reports_page(request: Request, db: Session = Depends(get_db)):
    user = _redirect_or_user(request)
    if not user:
        return RedirectResponse(url="/login", status_code=302)
    _enforce_role(user, ["manager", "admin"])
    comps = db.query(Complaint).all()
    now = datetime.now(timezone.utc)
    recent_14 = [c for c in comps if c.created_at and (c.created_at if c.created_at.tzinfo else c.created_at.replace(tzinfo=timezone.utc)) >= now - timedelta(days=14)]
    prior_14 = [c for c in comps if c.created_at and (now - timedelta(days=28)) <= (c.created_at if c.created_at.tzinfo else c.created_at.replace(tzinfo=timezone.utc)) < (now - timedelta(days=14))]

    trends = []
    for cat_key, label in [("Delivery", "Delivery Complaints"), ("Billing", "Billing Complaints"), ("Technical", "Technical Issues")]:
        r_cnt = sum(1 for c in recent_14 if c.category == cat_key)
        p_cnt = sum(1 for c in prior_14 if c.category == cat_key)
        pct = round(((r_cnt - p_cnt) / max(1, p_cnt)) * 100, 1) if (r_cnt or p_cnt) else 0.0
        trends.append({"label": label, "recent": r_cnt, "prior": p_cnt, "pct": pct})
    r_esc = sum(1 for c in recent_14 if c.escalation_required)
    p_esc = sum(1 for c in prior_14 if c.escalation_required)
    trends.append({"label": "Escalation Volume", "recent": r_esc, "prior": p_esc, "pct": round(((r_esc - p_esc) / max(1, p_esc)) * 100, 1)})
    top_prod = Counter(c.product_name for c in comps if c.product_name).most_common(1)
    recurring_product = f"{top_prod[0][0]} ({top_prod[0][1]} cases)" if top_prod else "None"

    dept_counts = Counter(c.department for c in comps).most_common()
    prio_counts = Counter(c.priority for c in comps)
    cat_counts = Counter(c.category for c in comps).most_common()
    unseen_total = sum(1 for c in comps if c.dataset_split == "unseen_eval")
    ctx = _base_ctx(request, db, "reports", user)
    ctx.update({
        "dept_labels": [d for d, _ in dept_counts],
        "dept_values": [v for _, v in dept_counts],
        "prio_labels": ["P0", "P1", "P2", "P3"],
        "prio_values": [prio_counts.get(p, 0) for p in ["P0", "P1", "P2", "P3"]],
        "cat_labels": [k for k, _ in cat_counts],
        "cat_values": [v for _, v in cat_counts],
        "total_complaints": len(comps),
        "unseen_total": unseen_total,
        "escalated_total": sum(1 for c in comps if c.escalation_required),
        "manual_total": sum(1 for c in comps if c.needs_manual_review),
        "adv_total": sum(1 for c in comps if c.is_adversarial),
        "trends": trends,
        "recurring_product": recurring_product,
    })
    return templates.TemplateResponse(request, "reports.html", ctx)


@app.get("/api/reports/export/{report_type}")
def export_report(
    request: Request,
    report_type: str,
    fmt: str = Query("csv"),
    department: str = Query(""),
    date_from: str = Query(""),
    date_to: str = Query(""),
    db: Session = Depends(get_db),
):
    user = get_session_user(request)
    if not user:
        raise HTTPException(status_code=401, detail="Authentication required")
    _enforce_role(user, ["manager", "admin"])
    if report_type not in ALLOWED_REPORT_TYPES:
        raise HTTPException(status_code=404, detail=f"Unknown report type '{report_type}'.")
    if fmt not in ALLOWED_EXPORT_FORMATS:
        raise HTTPException(status_code=400, detail=f"Unsupported export format '{fmt}'. Allowed: csv, xlsx, pdf.")
    title, headers, rows = build_report_rows(db, report_type, department=department, date_from=date_from, date_to=date_to)
    if fmt == "xlsx":
        data = export_xlsx_bytes(title, headers, rows)
        return Response(content=data, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", headers={"Content-Disposition": f'attachment; filename="supportnova_{report_type}.xlsx"'})
    if fmt == "pdf":
        data = export_pdf_bytes(title, headers, rows, db=db)
        return Response(content=data, media_type="application/pdf", headers={"Content-Disposition": f'attachment; filename="supportnova_{report_type}.pdf"'})
    data = export_csv_bytes(headers, rows)
    return Response(content=data, media_type="text/csv", headers={"Content-Disposition": f'attachment; filename="supportnova_{report_type}.csv"'})


@app.get("/settings", response_class=HTMLResponse)
def settings_page(request: Request, msg: str = "", db: Session = Depends(get_db)):
    user = _redirect_or_user(request)
    if not user:
        return RedirectResponse(url="/login", status_code=302)
    _enforce_role(user, ["admin"])
    cfg = load_config()
    ctx = _base_ctx(request, db, "settings", user)
    llm_status = get_gemini_status()
    ctx.update({
        "cfg": cfg,
        "departments_db": db.query(DepartmentRecord).order_by(DepartmentRecord.name).all(),
        "routing_db": db.query(RoutingRuleRecord).order_by(RoutingRuleRecord.rule_id).all(),
        "escalations_db": db.query(EscalationRuleRecord).order_by(EscalationRuleRecord.rule_id).all(),
        "gemini_configured": llm_status["configured"],
        "gemini_model": llm_status["model"],
        "llm_status": llm_status,
        "msg": msg,
    })
    return templates.TemplateResponse(request, "settings.html", ctx)


@app.post("/settings/category")
def add_category_live(
    request: Request,
    name: str = Form(...),
    display_label: str = Form(...),
    default_department: str = Form(...),
    subcategories: str = Form(...),
    keywords: str = Form(...),
    csrf_token: str = Form(""),
):
    user = _redirect_or_user(request)
    if not user:
        return RedirectResponse(url="/login", status_code=302)
    _enforce_role(user, ["admin"])
    verify_csrf_token(request, csrf_token)
    clean_name = name.strip()
    if not clean_name or len(clean_name) < 2:
        raise HTTPException(status_code=400, detail="Category name must be at least 2 characters.")
    cfg = load_config()
    if any(c["name"].lower() == clean_name.lower() for c in cfg.get("categories", [])):
        raise HTTPException(status_code=400, detail=f"Category '{clean_name}' already exists.")
    cid = f"CAT-{re.sub(r'[^A-Z0-9]', '', clean_name[:4].upper())}-{uuid.uuid4().hex[:3].upper()}"
    cfg["categories"].append({
        "id": cid,
        "name": clean_name,
        "display_label": display_label.strip(),
        "subcategories": [s.strip() for s in subcategories.split(",") if s.strip()],
        "required_fields": [],
        "default_department": default_department.strip(),
        "keywords": [k.strip().lower() for k in keywords.split(",") if k.strip()],
    })
    CONFIG_PATH.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
    return RedirectResponse(url=f"/settings?msg=Category+'{clean_name}'+added+live+(no+code+change+required).", status_code=302)


@app.post("/settings/sla")
def update_sla_live(
    request: Request,
    p0_res: int = Form(...),
    p1_res: int = Form(...),
    p2_res: int = Form(...),
    p3_res: int = Form(...),
    csrf_token: str = Form(""),
):
    user = _redirect_or_user(request)
    if not user:
        return RedirectResponse(url="/login", status_code=302)
    _enforce_role(user, ["admin"])
    verify_csrf_token(request, csrf_token)
    for lbl, val in [("P0", p0_res), ("P1", p1_res), ("P2", p2_res), ("P3", p3_res)]:
        if val < 1 or val > 720:
            raise HTTPException(status_code=400, detail=f"{lbl} SLA hours must be between 1 and 720.")
    cfg = load_config()
    cfg["sla_hours"]["P0"]["resolution"] = p0_res
    cfg["sla_hours"]["P1"]["resolution"] = p1_res
    cfg["sla_hours"]["P2"]["resolution"] = p2_res
    cfg["sla_hours"]["P3"]["resolution"] = p3_res
    CONFIG_PATH.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
    return RedirectResponse(url="/settings?msg=SLA+thresholds+updated+live.", status_code=302)


# ------------------------------------------------------------------
# Admin User Management (/users) — Admin Only, Zero Self-Demotion
# ------------------------------------------------------------------

@app.get("/users", response_class=HTMLResponse)
def users_management_page(
    request: Request,
    search: str = "",
    role: str = "",
    status: str = "",
    msg: str = "",
    db: Session = Depends(get_db),
):
    user = _redirect_or_user(request)
    if not user:
        return RedirectResponse(url="/login", status_code=302)
    _enforce_role(user, ["admin"])

    q = db.query(User)
    if search.strip():
        like = f"%{search.strip()}%"
        q = q.filter(or_(User.username.ilike(like), User.full_name.ilike(like), User.email.ilike(like)))
    if role:
        q = q.filter(User.role == role)
    if status == "active":
        q = q.filter(User.is_active.is_(True))
    elif status == "inactive":
        q = q.filter(User.is_active.is_(False))

    users_list = q.order_by(User.id.asc()).all()
    workload_map: Dict[str, int] = {}
    for row_name, cnt in db.query(Complaint.assigned_to, func.count(Complaint.id)).filter(Complaint.assigned_to.isnot(None), ~Complaint.status.in_(["Resolved", "Closed"])).group_by(Complaint.assigned_to).all():
        workload_map[row_name] = cnt
    from security.auth import ROLE_PERMISSIONS
    ctx = _base_ctx(request, db, "users", user)
    ctx.update({
        "users_list": users_list,
        "workload_map": workload_map,
        "role_permissions": ROLE_PERMISSIONS,
        "filters": {"search": search, "role": role, "status": status},
        "departments": [d["name"] for d in load_config().get("departments", [])],
        "roles": ["customer", "agent", "reviewer", "manager", "admin"],
        "msg": msg,
    })
    return templates.TemplateResponse(request, "users.html", ctx)


@app.post("/users/create")
def create_user_admin(
    request: Request,
    username: str = Form(...),
    full_name: str = Form(...),
    email: str = Form(...),
    password: str = Form(...),
    role: str = Form("agent"),
    department: str = Form("Support"),
    customer_tier: str = Form("Standard"),
    csrf_token: str = Form(""),
    db: Session = Depends(get_db),
):
    user = _redirect_or_user(request)
    if not user:
        return RedirectResponse(url="/login", status_code=302)
    _enforce_role(user, ["admin"])
    verify_csrf_token(request, csrf_token)

    allowed_roles = {"customer", "agent", "reviewer", "manager", "admin"}
    uname = username.strip().lower()
    clean_email = email.strip().lower()
    if role not in allowed_roles:
        raise HTTPException(status_code=400, detail="Invalid role specified.")
    if len(uname) < 3 or len(password) < 8:
        return RedirectResponse(url="/users?msg=Error:+Username+(min+3)+and+password+(min+8)+required.", status_code=302)
    if db.query(User).filter(or_(User.username == uname, User.email == clean_email)).first():
        return RedirectResponse(url="/users?msg=Error:+Username+or+email+already+exists.", status_code=302)

    new_u = User(
        username=uname,
        full_name=full_name.strip(),
        email=clean_email,
        password_hash=hash_password(password),
        role=role,
        department=department.strip() or None,
        customer_tier=customer_tier.strip() or "Standard",
        is_active=True,
    )
    db.add(new_u)
    db.add(AuditLog(
        actor_name=user["full_name"], actor_role=user["role"], action="user_created",
        new_value={"username": uname, "role": role, "department": department},
        comment=f"Created user account '{uname}' ({role}).",
    ))
    db.commit()
    return RedirectResponse(url=f"/users?msg=User+'{uname}'+created+successfully.", status_code=302)


@app.post("/users/{uid}/update")
def update_user_admin(
    request: Request,
    uid: int,
    full_name: str = Form(...),
    role: str = Form(...),
    department: str = Form(""),
    customer_tier: str = Form("Standard"),
    csrf_token: str = Form(""),
    db: Session = Depends(get_db),
):
    user = _redirect_or_user(request)
    if not user:
        return RedirectResponse(url="/login", status_code=302)
    _enforce_role(user, ["admin"])
    verify_csrf_token(request, csrf_token)

    target = db.query(User).filter(User.id == uid).first()
    if not target:
        raise HTTPException(status_code=404, detail="User not found")
    if role not in {"customer", "agent", "reviewer", "manager", "admin"}:
        raise HTTPException(status_code=400, detail="Invalid role")
    if int(user["id"]) == target.id and role != "admin":
        return RedirectResponse(url="/users?msg=Error:+Administrators+cannot+demote+their+own+account.", status_code=302)

    orig = {"full_name": target.full_name, "role": target.role, "department": target.department}
    target.full_name = full_name.strip() or target.full_name
    target.role = role
    target.department = department.strip() or None
    target.customer_tier = customer_tier.strip() or "Standard"
    db.add(AuditLog(
        actor_name=user["full_name"], actor_role=user["role"], action="user_updated",
        original_value=orig, new_value={"full_name": target.full_name, "role": target.role, "department": target.department},
        comment=f"Updated account '{target.username}'.",
    ))
    db.commit()
    return RedirectResponse(url=f"/users?msg=Updated+'{target.username}'.", status_code=302)


@app.post("/users/{uid}/toggle")
def toggle_user_active_admin(
    request: Request,
    uid: int,
    csrf_token: str = Form(""),
    db: Session = Depends(get_db),
):
    user = _redirect_or_user(request)
    if not user:
        return RedirectResponse(url="/login", status_code=302)
    _enforce_role(user, ["admin"])
    verify_csrf_token(request, csrf_token)

    target = db.query(User).filter(User.id == uid).first()
    if not target:
        raise HTTPException(status_code=404, detail="User not found")
    if int(user["id"]) == target.id:
        return RedirectResponse(url="/users?msg=Error:+You+cannot+deactivate+your+own+account.", status_code=302)
    target.is_active = not bool(target.is_active)
    db.add(AuditLog(
        actor_name=user["full_name"], actor_role=user["role"], action="user_status_toggled",
        new_value={"username": target.username, "is_active": target.is_active},
        comment=f"{'Activated' if target.is_active else 'Deactivated'} user '{target.username}'.",
    ))
    db.commit()
    return RedirectResponse(url=f"/users?msg=Account+'{target.username}'+{'activated' if target.is_active else 'deactivated'}.", status_code=302)


# ------------------------------------------------------------------
# Follow-Up Queue (/follow-ups) — Staff Only
# ------------------------------------------------------------------

@app.get("/follow-ups", response_class=HTMLResponse)
def follow_ups_page(
    request: Request,
    tab: str = "all",
    msg: str = "",
    db: Session = Depends(get_db),
):
    user = _redirect_or_user(request)
    if not user:
        return RedirectResponse(url="/login", status_code=302)
    _enforce_role(user, ["agent", "reviewer", "manager", "admin"])

    now = datetime.now(timezone.utc)
    all_items = db.query(FollowUp).order_by(FollowUp.scheduled_for.asc()).all()
    enriched = []
    overdue_count = 0
    upcoming_count = 0
    completed_count = 0
    for f in all_items:
        sf = f.scheduled_for if f.scheduled_for.tzinfo else f.scheduled_for.replace(tzinfo=timezone.utc)
        is_overdue = (f.status == "Scheduled" and sf < now)
        if f.status == "Completed":
            completed_count += 1
        elif is_overdue:
            overdue_count += 1
        elif f.status == "Scheduled":
            upcoming_count += 1
        include = (
            tab == "all"
            or (tab == "overdue" and is_overdue)
            or (tab == "upcoming" and f.status == "Scheduled" and not is_overdue)
            or (tab == "completed" and f.status == "Completed")
        )
        if include:
            enriched.append({"f": f, "is_overdue": is_overdue, "due_label": sf.strftime("%b %d, %Y %H:%M UTC")})

    staff_users = db.query(User).filter(User.role != "customer", User.is_active.is_(True)).order_by(User.full_name).all()
    ctx = _base_ctx(request, db, "follow_ups", user)
    ctx.update({
        "items": enriched,
        "tab": tab,
        "counts": {"all": len(all_items), "overdue": overdue_count, "upcoming": upcoming_count, "completed": completed_count},
        "staff_users": staff_users,
        "msg": msg,
    })
    return templates.TemplateResponse(request, "follow_ups.html", ctx)


@app.post("/follow-ups/create")
def create_follow_up(
    request: Request,
    complaint_id: str = Form(...),
    assigned_agent: str = Form(...),
    follow_up_type: str = Form("Resolution Confirmation"),
    scheduled_for: str = Form(...),
    notes: str = Form(""),
    next_url: str = Form("/follow-ups"),
    csrf_token: str = Form(""),
    db: Session = Depends(get_db),
):
    user = _redirect_or_user(request)
    if not user:
        return RedirectResponse(url="/login", status_code=302)
    _enforce_role(user, ["agent", "reviewer", "manager", "admin"])
    verify_csrf_token(request, csrf_token)

    comp = db.query(Complaint).filter(Complaint.complaint_id == complaint_id.strip().upper()).first()
    if not comp:
        return RedirectResponse(url="/follow-ups?msg=Error:+Complaint+ID+not+found.", status_code=302)
    try:
        dt = datetime.strptime(scheduled_for.strip(), "%Y-%m-%dT%H:%M").replace(tzinfo=timezone.utc)
    except ValueError:
        try:
            dt = datetime.strptime(scheduled_for.strip(), "%Y-%m-%d").replace(tzinfo=timezone.utc)
        except ValueError:
            raise HTTPException(status_code=400, detail="Invalid scheduled_for date/time.")

    fu = FollowUp(
        complaint_pk=comp.id,
        complaint_id=comp.complaint_id,
        customer_name=comp.customer_name,
        assigned_agent=assigned_agent.strip() or user["full_name"],
        follow_up_type=follow_up_type.strip(),
        scheduled_for=dt,
        status="Scheduled",
        notes=notes.strip(),
    )
    comp.follow_up_required = True
    comp.follow_up_due_at = dt
    db.add(fu)
    db.add(AuditLog(
        complaint_pk=comp.id, complaint_id=comp.complaint_id,
        actor_name=user["full_name"], actor_role=user["role"], action="follow_up_scheduled",
        new_value={"scheduled_for": dt.isoformat(), "assigned_agent": fu.assigned_agent},
        comment=notes.strip() or f"Follow-up scheduled for {dt.strftime('%b %d, %Y %H:%M UTC')}.",
    ))
    db.commit()
    safe_next = next_url if next_url.startswith("/") and not next_url.startswith("//") else "/follow-ups"
    sep = "&" if "?" in safe_next else "?"
    return RedirectResponse(url=f"{safe_next}{sep}msg=Follow-up+scheduled+for+{comp.complaint_id}.", status_code=302)


@app.post("/follow-ups/{fid}/update")
def update_follow_up(
    request: Request,
    fid: int,
    status: str = Form(...),
    scheduled_for: str = Form(""),
    notes: str = Form(""),
    csrf_token: str = Form(""),
    db: Session = Depends(get_db),
):
    user = _redirect_or_user(request)
    if not user:
        return RedirectResponse(url="/login", status_code=302)
    _enforce_role(user, ["agent", "reviewer", "manager", "admin"])
    verify_csrf_token(request, csrf_token)

    fu = db.query(FollowUp).filter(FollowUp.id == fid).first()
    if not fu:
        raise HTTPException(status_code=404, detail="Follow-up not found")
    if status not in {"Scheduled", "Completed", "Cancelled"}:
        raise HTTPException(status_code=400, detail="Invalid follow-up status")

    fu.status = status
    if status == "Completed":
        fu.completed_at = datetime.now(timezone.utc)
    if scheduled_for.strip():
        try:
            fu.scheduled_for = datetime.strptime(scheduled_for.strip(), "%Y-%m-%dT%H:%M").replace(tzinfo=timezone.utc)
        except ValueError:
            pass
    if notes.strip():
        fu.notes = notes.strip()
    db.add(AuditLog(
        complaint_pk=fu.complaint_pk, complaint_id=fu.complaint_id,
        actor_name=user["full_name"], actor_role=user["role"], action=f"follow_up_{status.lower()}",
        new_value={"status": status, "notes": fu.notes},
        comment=fu.notes or f"Follow-up marked {status}.",
    ))
    db.commit()
    return RedirectResponse(url=f"/follow-ups?msg=Follow-up+{fu.complaint_id}+marked+{status}.", status_code=302)


# ------------------------------------------------------------------
# DB-Backed Settings Sync Helpers (Departments, Routing & Escalation Rules)
# ------------------------------------------------------------------

def _sync_departments_to_json(db: Session) -> None:
    cfg = load_config()
    depts = db.query(DepartmentRecord).filter(DepartmentRecord.is_active.is_(True)).order_by(DepartmentRecord.dept_id).all()
    cfg["departments"] = [{"id": d.dept_id, "name": d.name, "description": d.description} for d in depts]
    CONFIG_PATH.write_text(json.dumps(cfg, indent=2), encoding="utf-8")


def _sync_routing_to_json(db: Session) -> None:
    rows = db.query(RoutingRuleRecord).order_by(RoutingRuleRecord.rule_id).all()
    save_routing_rules([
        {
            "id": r.rule_id, "category": r.category, "primary_department": r.primary_department,
            "supporting_departments": r.supporting_departments or [], "urgency_override": r.urgency_override or "",
            "conditions": r.conditions or "",
        }
        for r in rows
    ])


def _sync_escalations_to_json(db: Session) -> None:
    rows = db.query(EscalationRuleRecord).order_by(EscalationRuleRecord.rule_id).all()
    save_escalation_rules([
        {
            "id": er.rule_id, "name": er.name, "trigger_type": er.trigger_type,
            "keywords": er.keywords or [], "threshold": er.threshold,
            "category": er.category, "urgency": er.urgency, "priority": er.priority,
            "escalation_level": er.escalation_level, "department": er.department,
        }
        for er in rows
    ])


@app.post("/settings/department/add")
def add_department_db(
    request: Request, name: str = Form(...), description: str = Form(""), csrf_token: str = Form(""), db: Session = Depends(get_db),
):
    user = _redirect_or_user(request)
    if not user:
        return RedirectResponse(url="/login", status_code=302)
    _enforce_role(user, ["admin"])
    verify_csrf_token(request, csrf_token)
    clean = name.strip()
    if len(clean) < 2:
        raise HTTPException(status_code=400, detail="Department name must be at least 2 characters.")
    if db.query(DepartmentRecord).filter(func.lower(DepartmentRecord.name) == clean.lower()).first():
        raise HTTPException(status_code=400, detail=f"Department '{clean}' already exists.")
    did = f"DEPT-{re.sub(r'[^A-Z0-9]', '', clean[:4].upper())}-{uuid.uuid4().hex[:3].upper()}"
    db.add(DepartmentRecord(dept_id=did, name=clean, description=description.strip(), is_active=True))
    db.add(AuditLog(actor_name=user["full_name"], actor_role=user["role"], action="department_added", new_value={"dept_id": did, "name": clean}, comment=f"Added department '{clean}'."))
    db.commit()
    _sync_departments_to_json(db)
    return RedirectResponse(url=f"/settings?msg=Department+'{clean}'+added+to+database.", status_code=302)


@app.post("/settings/department/{dept_id}/edit")
def edit_department_db(
    request: Request, dept_id: str, name: str = Form(...), description: str = Form(""), csrf_token: str = Form(""), db: Session = Depends(get_db),
):
    user = _redirect_or_user(request)
    if not user:
        return RedirectResponse(url="/login", status_code=302)
    _enforce_role(user, ["admin"])
    verify_csrf_token(request, csrf_token)
    d = db.query(DepartmentRecord).filter(DepartmentRecord.dept_id == dept_id).first()
    if not d:
        raise HTTPException(status_code=404, detail="Department not found.")
    d.name = name.strip() or d.name
    d.description = description.strip()
    db.add(AuditLog(actor_name=user["full_name"], actor_role=user["role"], action="department_edited", new_value={"dept_id": dept_id, "name": d.name}, comment=f"Updated department '{d.name}'."))
    db.commit()
    _sync_departments_to_json(db)
    return RedirectResponse(url=f"/settings?msg=Department+'{d.name}'+updated.", status_code=302)


@app.post("/settings/routing/add")
def add_routing_rule_db(
    request: Request,
    category: str = Form(...),
    primary_department: str = Form(...),
    supporting_departments: str = Form(""),
    urgency_override: str = Form(""),
    conditions: str = Form(""),
    csrf_token: str = Form(""),
    db: Session = Depends(get_db),
):
    user = _redirect_or_user(request)
    if not user:
        return RedirectResponse(url="/login", status_code=302)
    _enforce_role(user, ["admin"])
    verify_csrf_token(request, csrf_token)
    cat = category.strip()
    if db.query(RoutingRuleRecord).filter(func.lower(RoutingRuleRecord.category) == cat.lower()).first():
        raise HTTPException(status_code=400, detail=f"Conflicting routing rule: category '{cat}' already has a rule. Edit the existing rule instead.")
    rid = f"ROUTE-{db.query(RoutingRuleRecord).count() + 1:03d}"
    while db.query(RoutingRuleRecord).filter(RoutingRuleRecord.rule_id == rid).first():
        rid = f"ROUTE-{uuid.uuid4().hex[:4].upper()}"
    supp = [s.strip() for s in supporting_departments.split(",") if s.strip() and s.strip() != primary_department.strip()]
    db.add(RoutingRuleRecord(rule_id=rid, category=cat, primary_department=primary_department.strip(), supporting_departments=supp, urgency_override=urgency_override.strip(), conditions=conditions.strip()))
    db.add(AuditLog(actor_name=user["full_name"], actor_role=user["role"], action="routing_rule_added", new_value={"rule_id": rid, "category": cat, "dept": primary_department}, comment=f"Added routing rule {rid}."))
    db.commit()
    _sync_routing_to_json(db)
    return RedirectResponse(url=f"/settings?msg=Routing+rule+{rid}+added.", status_code=302)


@app.post("/settings/routing/{rule_id}/edit")
def edit_routing_rule_db(
    request: Request,
    rule_id: str,
    primary_department: str = Form(...),
    supporting_departments: str = Form(""),
    urgency_override: str = Form(""),
    conditions: str = Form(""),
    csrf_token: str = Form(""),
    db: Session = Depends(get_db),
):
    user = _redirect_or_user(request)
    if not user:
        return RedirectResponse(url="/login", status_code=302)
    _enforce_role(user, ["admin"])
    verify_csrf_token(request, csrf_token)
    r = db.query(RoutingRuleRecord).filter(RoutingRuleRecord.rule_id == rule_id).first()
    if not r:
        raise HTTPException(status_code=404, detail="Routing rule not found.")
    r.primary_department = primary_department.strip()
    r.supporting_departments = [s.strip() for s in supporting_departments.split(",") if s.strip() and s.strip() != r.primary_department]
    r.urgency_override = urgency_override.strip()
    r.conditions = conditions.strip()
    db.add(AuditLog(actor_name=user["full_name"], actor_role=user["role"], action="routing_rule_edited", new_value={"rule_id": rule_id, "dept": r.primary_department}, comment=f"Updated routing rule {rule_id}."))
    db.commit()
    _sync_routing_to_json(db)
    return RedirectResponse(url=f"/settings?msg=Routing+rule+{rule_id}+updated.", status_code=302)


@app.post("/settings/escalation/add")
def add_escalation_rule_db(
    request: Request,
    name: str = Form(...),
    trigger_type: str = Form("keyword"),
    keywords: str = Form(""),
    threshold: str = Form(""),
    urgency: str = Form("High"),
    priority: str = Form("P1"),
    escalation_level: str = Form("Supervisor Review"),
    department: str = Form(""),
    csrf_token: str = Form(""),
    db: Session = Depends(get_db),
):
    user = _redirect_or_user(request)
    if not user:
        return RedirectResponse(url="/login", status_code=302)
    _enforce_role(user, ["admin"])
    verify_csrf_token(request, csrf_token)
    if len(name.strip()) < 3:
        raise HTTPException(status_code=400, detail="Escalation rule name must be at least 3 characters.")
    if urgency not in {"Low", "Medium", "High", "Critical"} or priority not in {"P0", "P1", "P2", "P3"}:
        raise HTTPException(status_code=400, detail="Invalid urgency or priority level.")
    eid = f"ESC-{db.query(EscalationRuleRecord).count() + 1:03d}"
    while db.query(EscalationRuleRecord).filter(EscalationRuleRecord.rule_id == eid).first():
        eid = f"ESC-{uuid.uuid4().hex[:4].upper()}"
    thresh_val = float(threshold) if threshold.strip() else None
    db.add(EscalationRuleRecord(
        rule_id=eid, name=name.strip(), trigger_type=trigger_type,
        keywords=[k.strip().lower() for k in keywords.split(",") if k.strip()],
        threshold=thresh_val, urgency=urgency, priority=priority,
        escalation_level=escalation_level, department=department.strip() or None,
    ))
    db.add(AuditLog(actor_name=user["full_name"], actor_role=user["role"], action="escalation_rule_added", new_value={"rule_id": eid, "name": name.strip()}, comment=f"Added escalation rule {eid}."))
    db.commit()
    _sync_escalations_to_json(db)
    return RedirectResponse(url=f"/settings?msg=Escalation+rule+{eid}+added.", status_code=302)


@app.post("/settings/escalation/{rule_id}/edit")
def edit_escalation_rule_db(
    request: Request,
    rule_id: str,
    name: str = Form(...),
    keywords: str = Form(""),
    urgency: str = Form("High"),
    priority: str = Form("P1"),
    escalation_level: str = Form("Supervisor Review"),
    department: str = Form(""),
    csrf_token: str = Form(""),
    db: Session = Depends(get_db),
):
    user = _redirect_or_user(request)
    if not user:
        return RedirectResponse(url="/login", status_code=302)
    _enforce_role(user, ["admin"])
    verify_csrf_token(request, csrf_token)
    er = db.query(EscalationRuleRecord).filter(EscalationRuleRecord.rule_id == rule_id).first()
    if not er:
        raise HTTPException(status_code=404, detail="Escalation rule not found.")
    er.name = name.strip() or er.name
    er.keywords = [k.strip().lower() for k in keywords.split(",") if k.strip()]
    er.urgency = urgency
    er.priority = priority
    er.escalation_level = escalation_level
    er.department = department.strip() or None
    db.add(AuditLog(actor_name=user["full_name"], actor_role=user["role"], action="escalation_rule_edited", new_value={"rule_id": rule_id, "priority": priority}, comment=f"Updated escalation rule {rule_id}."))
    db.commit()
    _sync_escalations_to_json(db)
    return RedirectResponse(url=f"/settings?msg=Escalation+rule+{rule_id}+updated.", status_code=302)


# ------------------------------------------------------------------
# Escalation Management Workflow (/escalations)
# ------------------------------------------------------------------

@app.get("/escalations", response_class=HTMLResponse)
def escalations_page(request: Request, status: str = "all", msg: str = "", db: Session = Depends(get_db)):
    user = _redirect_or_user(request)
    if not user:
        return RedirectResponse(url="/login", status_code=302)
    _enforce_role(user, ["agent", "reviewer", "manager", "admin"])

    all_e = db.query(EscalationRecord).order_by(EscalationRecord.priority.asc(), EscalationRecord.created_at.desc()).all()
    filtered = all_e if status == "all" else [e for e in all_e if e.status.lower() == status.lower()]
    staff_users = db.query(User).filter(User.role != "customer", User.is_active.is_(True)).order_by(User.full_name).all()
    ctx = _base_ctx(request, db, "escalations", user)
    ctx.update({
        "items": filtered,
        "status_filter": status,
        "counts": {
            "all": len(all_e),
            "open": sum(1 for e in all_e if e.status == "Open"),
            "in_review": sum(1 for e in all_e if e.status == "In Review"),
            "resolved": sum(1 for e in all_e if e.status == "Resolved"),
        },
        "staff_users": staff_users,
        "msg": msg,
    })
    return templates.TemplateResponse(request, "escalations.html", ctx)


@app.post("/escalations/{eid}/update")
def update_escalation_record(
    request: Request,
    eid: int,
    status: str = Form(...),
    responsible_agent: str = Form(...),
    comment: str = Form(""),
    csrf_token: str = Form(""),
    db: Session = Depends(get_db),
):
    user = _redirect_or_user(request)
    if not user:
        return RedirectResponse(url="/login", status_code=302)
    _enforce_role(user, ["reviewer", "manager", "admin"])
    verify_csrf_token(request, csrf_token)

    rec = db.query(EscalationRecord).filter(EscalationRecord.id == eid).first()
    if not rec:
        raise HTTPException(status_code=404, detail="Escalation record not found.")
    if status not in {"Open", "In Review", "Resolved"}:
        raise HTTPException(status_code=400, detail="Invalid escalation status.")
    orig = {"status": rec.status, "responsible_agent": rec.responsible_agent}
    rec.status = status
    rec.responsible_agent = responsible_agent.strip() or rec.responsible_agent
    if status == "Resolved":
        rec.resolved_at = datetime.now(timezone.utc)
    db.add(AuditLog(
        complaint_pk=rec.complaint_pk, complaint_id=rec.complaint_id,
        actor_name=user["full_name"], actor_role=user["role"], action="escalation_updated",
        original_value=orig, new_value={"status": rec.status, "responsible_agent": rec.responsible_agent},
        comment=comment or f"Escalation marked {status} (assigned: {rec.responsible_agent}).",
    ))
    db.commit()
    return RedirectResponse(url=f"/escalations?msg=Escalation+for+{rec.complaint_id}+updated+to+{status}.", status_code=302)


# ------------------------------------------------------------------
# Customer Self-Service: /register & /profile
# ------------------------------------------------------------------

@app.get("/register", response_class=HTMLResponse)
def register_page(request: Request, error: str = ""):
    if get_session_user(request):
        return RedirectResponse(url="/", status_code=302)
    return templates.TemplateResponse(request, "register.html", {"error": error, "csrf_token": get_or_create_csrf_token(request)})


@app.post("/register")
def register_submit(
    request: Request,
    full_name: str = Form(...),
    username: str = Form(...),
    email: str = Form(...),
    password: str = Form(...),
    confirm_password: str = Form(...),
    csrf_token: str = Form(""),
    db: Session = Depends(get_db),
):
    verify_csrf_token(request, csrf_token)
    uname = username.strip().lower()
    clean_email = email.strip().lower()
    clean_name = full_name.strip()

    if len(clean_name) < 2 or not re.match(r"^[a-z0-9._-]{3,40}$", uname):
        return templates.TemplateResponse(request, "register.html", {"error": "Invalid name or username (3–40 letters, numbers, dots, dashes).", "csrf_token": get_or_create_csrf_token(request)}, status_code=400)
    if "@" not in clean_email or "." not in clean_email:
        return templates.TemplateResponse(request, "register.html", {"error": "Please enter a valid email address.", "csrf_token": get_or_create_csrf_token(request)}, status_code=400)
    if len(password) < 8 or password != confirm_password:
        return templates.TemplateResponse(request, "register.html", {"error": "Password must be at least 8 characters and match confirmation.", "csrf_token": get_or_create_csrf_token(request)}, status_code=400)
    if db.query(User).filter(or_(User.username == uname, User.email == clean_email)).first():
        return templates.TemplateResponse(request, "register.html", {"error": "An account with that username or email already exists.", "csrf_token": get_or_create_csrf_token(request)}, status_code=409)

    # Role is strictly forced to 'customer' — NEVER trust role from public signup!
    new_u = User(
        username=uname, full_name=clean_name, email=clean_email,
        password_hash=hash_password(password), role="customer",
        department=None, customer_tier="Standard", is_active=True,
    )
    db.add(new_u)
    db.flush()
    db.add(AuditLog(actor_name=clean_name, actor_role="customer", action="customer_registered", new_value={"username": uname}, comment="Public customer self-registration."))
    db.commit()

    start_authenticated_session(request, {
        "id": str(new_u.id), "username": new_u.username, "full_name": new_u.full_name,
        "first_name": new_u.full_name.split()[0], "initials": "".join(p[0] for p in new_u.full_name.split()[:2]).upper(),
        "role": "customer", "department": "Customer", "email": new_u.email,
    })
    return RedirectResponse(url="/", status_code=302)


@app.get("/profile", response_class=HTMLResponse)
def profile_page(request: Request, msg: str = "", error: str = "", db: Session = Depends(get_db)):
    user = _redirect_or_user(request)
    if not user:
        return RedirectResponse(url="/login", status_code=302)
    u = db.query(User).filter(User.id == int(user["id"])).first()
    if not u:
        request.session.clear()
        return RedirectResponse(url="/login", status_code=302)
    own_count = _customer_filter(db.query(Complaint), user).count() if u.role == "customer" else db.query(Complaint).count()
    ctx = _base_ctx(request, db, "profile", user)
    ctx.update({"u": u, "own_count": own_count, "msg": msg, "error": error})
    return templates.TemplateResponse(request, "profile.html", ctx)


@app.post("/profile/update")
def profile_update(
    request: Request,
    full_name: str = Form(...),
    email: str = Form(...),
    csrf_token: str = Form(""),
    db: Session = Depends(get_db),
):
    user = _redirect_or_user(request)
    if not user:
        return RedirectResponse(url="/login", status_code=302)
    verify_csrf_token(request, csrf_token)
    u = db.query(User).filter(User.id == int(user["id"])).first()
    if not u:
        request.session.clear()
        return RedirectResponse(url="/login", status_code=302)
    clean_email = email.strip().lower()
    clean_name = full_name.strip()
    if len(clean_name) < 2 or "@" not in clean_email:
        return RedirectResponse(url="/profile?error=Please+provide+a+valid+name+and+email.", status_code=302)
    conflict = db.query(User).filter(User.email == clean_email, User.id != u.id).first()
    if conflict:
        return RedirectResponse(url="/profile?error=That+email+is+already+in+use.", status_code=302)
    u.full_name = clean_name
    u.email = clean_email
    db.commit()
    request.session["user"]["full_name"] = clean_name
    request.session["user"]["first_name"] = clean_name.split()[0]
    request.session["user"]["initials"] = "".join(p[0] for p in clean_name.split()[:2]).upper()
    request.session["user"]["email"] = clean_email
    return RedirectResponse(url="/profile?msg=Profile+updated+successfully.", status_code=302)


@app.post("/profile/password")
def profile_change_password(
    request: Request,
    current_password: str = Form(...),
    new_password: str = Form(...),
    confirm_password: str = Form(...),
    csrf_token: str = Form(""),
    db: Session = Depends(get_db),
):
    user = _redirect_or_user(request)
    if not user:
        return RedirectResponse(url="/login", status_code=302)
    verify_csrf_token(request, csrf_token)
    u = db.query(User).filter(User.id == int(user["id"])).first()
    if not u or not verify_password(current_password, u.password_hash):
        return RedirectResponse(url="/profile?error=Current+password+is+incorrect.", status_code=302)
    if len(new_password) < 8 or new_password != confirm_password:
        return RedirectResponse(url="/profile?error=New+password+must+be+8%2B+characters+and+match.", status_code=302)
    u.password_hash = hash_password(new_password)
    db.add(AuditLog(actor_name=u.full_name, actor_role=u.role, action="password_changed", comment="User changed account password."))
    db.commit()
    return RedirectResponse(url="/profile?msg=Password+changed+successfully.", status_code=302)


# ------------------------------------------------------------------
# SupportNova 2.0: Assign Agent, Public/Internal Messages, Extra Upload,
# Agent Workspace, Audit Log Viewer, Policy Status Toggle & DB Backup
# ------------------------------------------------------------------

@app.post("/complaints/{complaint_id}/assign")
def assign_complaint_agent(
    request: Request,
    complaint_id: str,
    assigned_to: str = Form(...),
    csrf_token: str = Form(""),
    db: Session = Depends(get_db),
):
    user = _redirect_or_user(request)
    if not user:
        return RedirectResponse(url="/login", status_code=302)
    _enforce_role(user, ["agent", "reviewer", "manager", "admin"])
    verify_csrf_token(request, csrf_token)
    c = db.query(Complaint).filter(Complaint.complaint_id == complaint_id).first()
    if not c:
        raise HTTPException(status_code=404, detail="Complaint not found")
    orig_assignee = c.assigned_to or "Unassigned"
    c.assigned_to = assigned_to.strip() or None
    if c.status in ("New", "Analyzed") and c.assigned_to:
        c.status = "Assigned"
    c.updated_at = datetime.now(timezone.utc)
    db.add(AuditLog(
        complaint_pk=c.id, complaint_id=c.complaint_id,
        actor_name=user["full_name"], actor_role=user["role"], action="agent_assigned",
        original_value={"assigned_to": orig_assignee}, new_value={"assigned_to": c.assigned_to},
        comment=f"Assigned from {orig_assignee} to {c.assigned_to or 'Unassigned'}.",
    ))
    db.commit()
    return RedirectResponse(url=f"/complaints/{complaint_id}?msg={quote_plus('Assigned to ' + (c.assigned_to or 'Unassigned') + '.')}", status_code=302)


@app.post("/complaints/{complaint_id}/message")
def post_complaint_message(
    request: Request,
    complaint_id: str,
    body: str = Form(...),
    visibility: str = Form("public"),  # public | internal
    csrf_token: str = Form(""),
    db: Session = Depends(get_db),
):
    user = _redirect_or_user(request)
    if not user:
        return RedirectResponse(url="/login", status_code=302)
    verify_csrf_token(request, csrf_token)
    c = db.query(Complaint).filter(Complaint.complaint_id == complaint_id).first()
    if not c:
        raise HTTPException(status_code=404, detail="Complaint not found")
    if not user_owns_complaint(user, c):
        raise HTTPException(status_code=403, detail="Not authorized to message on this complaint.")
    clean_body = body.strip()[:3000]
    if len(clean_body) < 2:
        return RedirectResponse(url=f"/complaints/{complaint_id}?msg=Error:+Message+cannot+be+empty.", status_code=302)

    is_customer = user.get("role") == "customer"
    # Customers can NEVER post internal staff notes!
    is_internal = (False if is_customer else (visibility == "internal"))
    db.add(ComplaintMessage(
        complaint_pk=c.id, complaint_id=c.complaint_id,
        sender_user_id=int(user["id"]), sender_name=user["full_name"],
        sender_role=user["role"], is_internal=is_internal, body=clean_body,
    ))
    if is_customer and c.status == "Awaiting Customer":
        c.status = "In Progress"
    if is_customer:
        db.add(Notification(title=f"Customer Reply: {c.complaint_id}", message=f"{user['full_name']} replied: {clean_body[:80]}", severity="info", link_url=f"/complaints/{c.complaint_id}", target_role="staff"))
    elif not is_internal and c.customer_user_id:
        db.add(Notification(title=f"Support Update: {c.complaint_id}", message=clean_body[:90], severity="info", link_url=f"/complaints/{c.complaint_id}", target_role="customer", target_user_id=c.customer_user_id))
    c.updated_at = datetime.now(timezone.utc)
    db.add(AuditLog(
        complaint_pk=c.id, complaint_id=c.complaint_id,
        actor_name=user["full_name"], actor_role=user["role"],
        action="internal_note_added" if is_internal else "public_message_sent",
        comment=clean_body[:140],
    ))
    db.commit()
    note_lbl = "Internal+note+saved." if is_internal else "Reply+posted."
    return RedirectResponse(url=f"/complaints/{complaint_id}?msg={note_lbl}", status_code=302)


@app.post("/complaints/{complaint_id}/upload")
async def upload_complaint_extra_attachment(
    request: Request,
    complaint_id: str,
    csrf_token: str = Form(""),
    attachment: UploadFile = File(...),
    db: Session = Depends(get_db),
):
    user = _redirect_or_user(request)
    if not user:
        return RedirectResponse(url="/login", status_code=302)
    verify_csrf_token(request, csrf_token)
    c = db.query(Complaint).filter(Complaint.complaint_id == complaint_id).first()
    if not c:
        raise HTTPException(status_code=404, detail="Complaint not found")
    if not user_owns_complaint(user, c):
        raise HTTPException(status_code=403, detail="Not authorized to upload to this complaint.")
    raw_bytes = await attachment.read()
    ext = Path(attachment.filename or "").suffix.lower()
    if ext not in {".pdf", ".docx", ".png", ".jpg", ".jpeg", ".txt", ".csv"} or not _verify_file_magic(ext, raw_bytes):
        return RedirectResponse(url=f"/complaints/{complaint_id}?msg=Error:+Invalid+or+spoofed+attachment+file.", status_code=302)
    if len(raw_bytes) > 10 * 1024 * 1024 or len(raw_bytes) == 0:
        return RedirectResponse(url=f"/complaints/{complaint_id}?msg=Error:+File+must+be+between+1+byte+and+10MB.", status_code=302)
    UPLOADS_DIR.mkdir(parents=True, exist_ok=True)
    orig_name = Path(attachment.filename or "file").name
    safe_fname = f"{uuid.uuid4().hex}_{re.sub(r'[^A-Za-z0-9._-]', '_', orig_name)}"
    (UPLOADS_DIR / safe_fname).write_bytes(raw_bytes)
    metas = list(c.attachments_meta or [])
    metas.append({"name": orig_name, "stored_as": safe_fname, "size_bytes": len(raw_bytes)})
    c.attachments_meta = metas
    db.add(AuditLog(complaint_pk=c.id, complaint_id=c.complaint_id, actor_name=user["full_name"], actor_role=user["role"], action="attachment_uploaded", new_value={"file": orig_name}, comment=f"Uploaded supporting file '{orig_name}'."))
    db.commit()
    return RedirectResponse(url=f"/complaints/{complaint_id}?msg={quote_plus(f'Attachment {orig_name!r} uploaded.')}", status_code=302)


@app.get("/workspace", response_class=HTMLResponse)
def agent_workspace_page(request: Request, db: Session = Depends(get_db)):
    user = _redirect_or_user(request)
    if not user:
        return RedirectResponse(url="/login", status_code=302)
    _enforce_role(user, ["agent", "reviewer", "manager", "admin"])
    now = datetime.now(timezone.utc)
    open_all = db.query(Complaint).filter(~Complaint.status.in_(["Resolved", "Closed"])).order_by(Complaint.priority.asc(), Complaint.created_at.desc()).all()
    my_assigned = [c for c in open_all if c.assigned_to == user["full_name"]]
    urgent_queue = [c for c in open_all if c.priority in ("P0", "P1")][:15]
    sla_warnings = []
    for c in open_all:
        s = compute_sla_badge(c, now)
        if s["state"] in ("risk", "breached"):
            sla_warnings.append({"c": c, "sla": s})
    sla_warnings = sla_warnings[:12]
    my_fus = db.query(FollowUp).filter(FollowUp.status == "Scheduled").order_by(FollowUp.scheduled_for.asc()).limit(10).all()
    workload_rows = (
        db.query(Complaint.department, func.count(Complaint.id))
        .filter(~Complaint.status.in_(["Resolved", "Closed"]))
        .group_by(Complaint.department)
        .order_by(func.count(Complaint.id).desc())
        .all()
    )
    ctx = _base_ctx(request, db, "workspace", user)
    ctx.update({
        "my_assigned": my_assigned,
        "urgent_queue": urgent_queue,
        "sla_warnings": sla_warnings,
        "my_fus": my_fus,
        "workload": workload_rows,
        "open_total": len(open_all),
        "unassigned_count": sum(1 for c in open_all if not c.assigned_to),
    })
    return templates.TemplateResponse(request, "workspace.html", ctx)


@app.get("/audit-logs", response_class=HTMLResponse)
def audit_logs_page(request: Request, search: str = "", action: str = "", db: Session = Depends(get_db)):
    user = _redirect_or_user(request)
    if not user:
        return RedirectResponse(url="/login", status_code=302)
    _enforce_role(user, ["manager", "admin"])
    q = db.query(AuditLog)
    if search.strip():
        like = f"%{search.strip()}%"
        q = q.filter(or_(AuditLog.complaint_id.ilike(like), AuditLog.actor_name.ilike(like), AuditLog.comment.ilike(like)))
    if action.strip():
        q = q.filter(AuditLog.action == action.strip())
    logs = q.order_by(AuditLog.created_at.desc()).limit(120).all()
    distinct_actions = [r[0] for r in db.query(AuditLog.action).distinct().order_by(AuditLog.action).all()]
    ctx = _base_ctx(request, db, "audit_logs", user)
    ctx.update({"logs": logs, "distinct_actions": distinct_actions, "filters": {"search": search, "action": action}})
    return templates.TemplateResponse(request, "audit_logs.html", ctx)


@app.post("/api/policies/{doc_id}/status")
def toggle_policy_status(
    request: Request,
    doc_id: str,
    new_status: str = Form(...),
    csrf_token: str = Form(""),
    db: Session = Depends(get_db),
):
    user = _redirect_or_user(request)
    if not user:
        return RedirectResponse(url="/login", status_code=302)
    _enforce_role(user, ["admin"])
    verify_csrf_token(request, csrf_token)
    if new_status not in {"Active", "Previous", "Superseded", "Draft"}:
        raise HTTPException(status_code=400, detail="Invalid policy status.")
    doc = db.query(PolicyDocument).filter(PolicyDocument.document_id == doc_id).first()
    if not doc:
        raise HTTPException(status_code=404, detail="Policy document not found.")
    old_st = doc.status
    doc.status = new_status
    db.add(AuditLog(
        actor_name=user["full_name"], actor_role=user["role"], action="policy_status_changed",
        original_value={"document_id": doc_id, "status": old_st},
        new_value={"document_id": doc_id, "status": new_status},
        comment=f"Changed {doc_id} status from {old_st} to {new_status}.",
    ))
    db.commit()
    extra = ""
    if new_status == "Active" and old_st != "Active":
        impact = run_policy_impact_analysis(db, doc, doc.supersedes_document_id)
        extra = f"+(impact:+{impact['affected_open_complaints_count']}+open+tickets+flagged)"
    return RedirectResponse(url=f"/resolution-center?msg=Policy+{doc_id}+set+to+{new_status}{extra}.", status_code=302)


@app.post("/api/admin/backup")
def download_db_backup(request: Request, csrf_token: str = Form("")):
    user = _redirect_or_user(request)
    if not user:
        return RedirectResponse(url="/login", status_code=302)
    _enforce_role(user, ["admin"])
    verify_csrf_token(request, csrf_token)
    from database.backup import create_sqlite_backup
    bak_path = create_sqlite_backup("admin_download")
    return FileResponse(path=str(bak_path), filename=bak_path.name, media_type="application/octet-stream")

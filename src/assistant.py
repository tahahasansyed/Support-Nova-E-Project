"""SupportNova 2.0 AI Assistant — natural-language, role-scoped, live DB analytics tools
with optional Google Gemini API enrichment when GEMINI_API_KEY is configured.
Never invents statistics or claims unperformed actions."""

from __future__ import annotations

import os
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from sqlalchemy import func, or_
from sqlalchemy.orm import Session

from complaint_processing.processor import compute_sla_badge
from complaint_rules.rule_engine import lookup_rule
from database.models import AnalysisRun, Complaint
from schemas.complaint_schema import load_config


def _scoped_complaint_query(db: Session, user: Optional[Dict[str, str]]):
    q = db.query(Complaint)
    if user and user.get("role") == "customer":
        uid = int(user.get("id", -1))
        email = (user.get("email") or "").strip()
        if email:
            q = q.filter(or_(Complaint.customer_email == email, Complaint.customer_user_id == uid))
        else:
            q = q.filter(Complaint.customer_user_id == uid)
    return q


def _gather_live_stats(db: Session, user: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
    now = datetime.now(timezone.utc)
    last_24h = now - timedelta(hours=24)
    is_customer = bool(user and user.get("role") == "customer")

    base_q = _scoped_complaint_query(db, user)
    total = base_q.count()
    resolved = base_q.filter(Complaint.status.in_(["Resolved", "Closed"])).count()
    pending = base_q.filter(Complaint.status.in_(["New", "Analyzed", "Assigned", "In Progress", "Awaiting Customer", "Reopened"])).count()
    escalated = base_q.filter(Complaint.status == "Escalated").count()
    urgent_open = base_q.filter(Complaint.priority.in_(["P0", "P1"]), ~Complaint.status.in_(["Resolved", "Closed"])).count()
    manual_review = 0 if is_customer else base_q.filter(Complaint.needs_manual_review.is_(True), ~Complaint.status.in_(["Resolved", "Closed"])).count()

    today_urgent = (
        base_q.filter(
            Complaint.created_at >= last_24h,
            (Complaint.priority.in_(["P0", "P1"]) | Complaint.escalation_required.is_(True)),
        )
        .order_by(Complaint.created_at.desc())
        .limit(5)
        .all()
    )
    if not today_urgent:
        today_urgent = (
            base_q.filter(Complaint.priority.in_(["P0", "P1"]), ~Complaint.status.in_(["Resolved", "Closed"]))
            .order_by(Complaint.created_at.desc())
            .limit(5)
            .all()
        )

    cat_rows = base_q.with_entities(Complaint.category, func.count(Complaint.id).label("cnt")).group_by(Complaint.category).order_by(func.count(Complaint.id).desc()).all()
    dept_open_rows = (
        base_q.filter(~Complaint.status.in_(["Resolved", "Closed"]))
        .with_entities(Complaint.department, func.count(Complaint.id).label("cnt"))
        .group_by(Complaint.department)
        .order_by(func.count(Complaint.id).desc())
        .all()
    )
    dept_rows = base_q.with_entities(Complaint.department, func.count(Complaint.id).label("cnt")).group_by(Complaint.department).order_by(func.count(Complaint.id).desc()).all()
    sent_rows = base_q.with_entities(Complaint.sentiment, func.count(Complaint.id).label("cnt")).group_by(Complaint.sentiment).all()
    mismatches = 0 if is_customer else db.query(AnalysisRun).filter(AnalysisRun.verification_status == "Manual Review").count()

    return {
        "is_customer": is_customer,
        "total": total,
        "resolved": resolved,
        "pending": pending,
        "escalated": escalated,
        "urgent_open": urgent_open,
        "manual_review": manual_review,
        "resolution_rate": round((resolved / total) * 100, 1) if total else 0.0,
        "top_categories": [{"category": r[0], "count": r[1]} for r in cat_rows[:5]],
        "top_departments": [{"department": r[0], "count": r[1]} for r in dept_rows[:5]],
        "pending_by_department": [{"department": r[0], "count": r[1]} for r in dept_open_rows[:5]],
        "sentiment_counts": {r[0]: r[1] for r in sent_rows},
        "mismatches": mismatches,
        "today_urgent": [{"id": c.complaint_id, "title": c.title, "priority": c.priority, "category": c.category, "department": c.department} for c in today_urgent],
    }


def answer_assistant_query(db: Session, question: str, user: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
    """Read-only, permission-scoped natural-language query handler backed by real SQLite data."""
    q = (question or "").strip()
    if len(q) > 500:
        return {"answer": "Please keep your question under 500 characters.", "mode": "validation", "links": []}
    if not q:
        return {"answer": "Please ask a question about complaints, SLA deadlines, categories, or resolutions.", "mode": "local", "links": []}

    stats = _gather_live_stats(db, user=user)
    is_customer = stats["is_customer"]
    scope_q = _scoped_complaint_query(db, user)
    low = q.lower()
    now = datetime.now(timezone.utc)

    # 1. Suggest suitable resolutions for a selected complaint ID
    id_match = re.search(r"\b(CMP-\d{3,6})\b", q, flags=re.I)
    if id_match:
        cid = id_match.group(1).upper()
        c = scope_q.filter(Complaint.complaint_id == cid).first()
        if not c:
            return {"answer": f"No accessible complaint found with ID {cid}.", "mode": "live_db", "links": []}
        if any(k in low for k in ["resolution", "suggest", "resolve", "steps", "fix", "how"]):
            if is_customer:
                return {
                    "answer": f"For {c.complaint_id} ({c.status}): {c.customer_response[:240]}",
                    "mode": "live_db",
                    "links": [{"label": f"Open {c.complaint_id}", "url": f"/complaints/{c.complaint_id}"}],
                }
            rule = lookup_rule(c.category, c.subcategory or "") or {}
            steps = c.resolution_steps or rule.get("required_actions") or ["Verify order/account records and follow active policy."]
            step_lines = "\n".join(f"• {s}" for s in steps[:3])
            pol_note = c.policy_id if c.policy_id and c.policy_id != "UNAVAILABLE" else "No matching active policy (escalate)"
            return {
                "answer": f"Recommended steps for {c.complaint_id} ({c.category} · {c.priority} · Policy: {pol_note}):\n{step_lines}\n(Human approval required before sending to customer.)",
                "mode": "live_db",
                "links": [{"label": f"Review {c.complaint_id}", "url": f"/complaints/{c.complaint_id}"}],
            }
        if is_customer:
            return {
                "answer": f"{c.complaint_id}: {c.title}. Category: {c.category} | Priority: {c.priority} | Status: {c.status}.",
                "mode": "live_db",
                "links": [{"label": f"Open {c.complaint_id}", "url": f"/complaints/{c.complaint_id}"}],
            }
        return {
            "answer": f"{c.complaint_id} ({c.customer_name}): {c.title}. Category: {c.category} | Priority: {c.priority} | Dept: {c.department} | Status: {c.status} | Verification: {c.verification_status} ({c.verification_score}%).",
            "mode": "live_db",
            "links": [{"label": f"Open {c.complaint_id}", "url": f"/complaints/{c.complaint_id}"}],
        }

    # 2. SLA approaching / breached deadline query
    if any(k in low for k in ["sla", "deadline", "overdue", "breach", "at risk", "approaching"]):
        open_rows = scope_q.filter(~Complaint.status.in_(["Resolved", "Closed"])).order_by(Complaint.sla_due_at.asc()).limit(150).all()
        at_risk = []
        breached = []
        for c in open_rows:
            s = compute_sla_badge(c, now)
            if s["state"] == "breached":
                breached.append((c, s))
            elif s["state"] == "risk":
                at_risk.append((c, s))
        if not at_risk and not breached:
            return {"answer": "No open complaints are currently approaching or breaching their SLA deadline.", "mode": "live_db", "links": [{"label": "Complaints", "url": "/complaints?sort=sla"}]}
        top_hits = (breached[:2] + at_risk[:2])[:4]
        lines = [f"• {c.complaint_id} ({c.priority} · {s['status_label']}): {c.title[:50]}" for c, s in top_hits]
        return {
            "answer": f"SLA status across open cases: {len(breached)} breached, {len(at_risk)} approaching deadline (Warning).\n" + "\n".join(lines),
            "mode": "live_db",
            "links": [{"label": "Sort by SLA", "url": "/complaints?sort=sla"}],
        }

    # 3. Increasing / trending categories
    if any(k in low for k in ["increasing", "rising", "trend", "growing", "spike"]):
        if is_customer:
            return {"answer": "Trend analytics are available for internal support staff only.", "mode": "rbac", "links": []}
        d14 = now - timedelta(days=14)
        d28 = now - timedelta(days=28)
        recent = scope_q.filter(Complaint.created_at >= d14).all()
        prior = scope_q.filter(Complaint.created_at >= d28, Complaint.created_at < d14).all()
        r_map: Dict[str, int] = {}
        p_map: Dict[str, int] = {}
        for c in recent:
            r_map[c.category] = r_map.get(c.category, 0) + 1
        for c in prior:
            p_map[c.category] = p_map.get(c.category, 0) + 1
        deltas = []
        for cat, rc in r_map.items():
            pc = p_map.get(cat, 0)
            diff = rc - pc
            if diff > 0:
                deltas.append((diff, cat, rc, pc))
        deltas.sort(reverse=True)
        if not deltas:
            return {"answer": "No complaint categories show an increase over the last 14 days compared to the prior 14 days.", "mode": "live_db", "links": [{"label": "Reports", "url": "/reports"}]}
        lines = [f"• {cat}: {rc} vs {pc} prior (+{d})" for d, cat, rc, pc in deltas[:4]]
        return {
            "answer": "Categories increasing over the last 14 days:\n" + "\n".join(lines),
            "mode": "live_db",
            "links": [{"label": "Open Reports", "url": "/reports"}],
        }

    # 4. Highest pending workload by department
    if not is_customer and any(k in low for k in ["workload", "busiest", "pending", "backlog"]) and "department" in low:
        top_p = stats["pending_by_department"]
        if not top_p:
            return {"answer": "No departments currently have pending open complaints.", "mode": "live_db", "links": []}
        w = top_p[0]
        others = ", ".join(f"{x['department']} ({x['count']})" for x in top_p[1:4])
        return {
            "answer": f"'{w['department']}' has the highest pending workload with {w['count']} open complaints. Next: {others}.",
            "mode": "live_db",
            "links": [{"label": f"View {w['department']}", "url": f"/complaints?department={w['department']}&filter=pending"}],
        }

    # 5. Unresolved complaints by specific category (e.g., "Show unresolved billing complaints.")
    if any(k in low for k in ["unresolved", "open"]):
        cfg = load_config()
        for cat_obj in cfg.get("categories", []):
            cname = cat_obj["name"]
            if cname.lower() in low:
                rows = scope_q.filter(Complaint.category == cname, ~Complaint.status.in_(["Resolved", "Closed"])).order_by(Complaint.priority.asc(), Complaint.created_at.desc()).limit(5).all()
                total_match = scope_q.filter(Complaint.category == cname, ~Complaint.status.in_(["Resolved", "Closed"])).count()
                if not rows:
                    return {"answer": f"There are 0 unresolved {cname} complaints.", "mode": "live_db", "links": []}
                lines = [f"• {c.complaint_id} ({c.priority}): {c.title[:55]}" for c in rows[:4]]
                return {
                    "answer": f"I found {total_match} unresolved {cname} complaint{'s' if total_match != 1 else ''}:\n" + "\n".join(lines),
                    "mode": "live_db",
                    "links": [{"label": f"View All {cname}", "url": f"/complaints?category={cname}&filter=pending"}],
                }

    # 6. Summarize latest customer complaints
    if any(k in low for k in ["summarize", "summary", "latest", "recent"]):
        rows = scope_q.order_by(Complaint.created_at.desc()).limit(4).all()
        if not rows:
            return {"answer": "No complaints found in your scope.", "mode": "live_db", "links": []}
        lines = [f"• {c.complaint_id} ({c.category} · {c.priority} · {c.status}): {c.title[:55]}" for c in rows]
        return {
            "answer": f"Latest {len(rows)} {'submitted' if is_customer else 'customer'} complaints:\n" + "\n".join(lines),
            "mode": "live_db",
            "links": [{"label": "Complaints Directory", "url": "/complaints"}],
        }

    # 7. Urgent issues today
    if any(k in low for k in ["urgent", "critical", "p0", "p1", "aaj", "today", "emergency"]):
        items = stats["today_urgent"]
        if not items:
            ans = f"You currently have 0 urgent open cases out of {stats['total']} submitted complaints." if is_customer else f"There are currently 0 urgent open complaints out of {stats['total']} total cases."
            return {"answer": ans, "mode": "live_db", "links": []}
        lines = [f"• {x['id']} ({x['priority']} · {x['category']}): {x['title'][:58]}" for x in items[:4]]
        header = f"I found {stats['urgent_open']} urgent open {'case' if stats['urgent_open'] == 1 else 'cases'} for you:" if is_customer else f"I found {stats['urgent_open']} urgent open cases ({len(items)} most recent):"
        return {
            "answer": header + "\n" + "\n".join(lines),
            "mode": "live_db",
            "links": [{"label": f"View {items[0]['id']}", "url": f"/complaints/{items[0]['id']}"}, {"label": "All Urgent", "url": "/complaints?filter=urgent"}],
        }

    # 8. Top category
    if any(k in low for k in ["category", "categories", "most", "zyada", "top"]):
        top = stats["top_categories"]
        if not top:
            return {"answer": "No complaint categories recorded yet.", "mode": "live_db", "links": []}
        winner = top[0]
        pct = round((winner["count"] / max(1, stats["total"])) * 100, 1)
        runners = ", ".join(f"{x['category']} ({x['count']})" for x in top[1:4])
        extra = f" Next highest: {runners}." if runners else ""
        return {
            "answer": f"'{winner['category']}' has the most {'of your ' if is_customer else ''}complaints: {winner['count']} cases ({pct}% of {stats['total']}).{extra}",
            "mode": "live_db",
            "links": [{"label": f"View {winner['category']}", "url": f"/complaints?category={winner['category']}"}],
        }

    # 9. Resolution rate
    if any(k in low for k in ["resolution", "resolved", "rate", "closed", "solved"]):
        prefix = "Your " if is_customer else "Current "
        return {
            "answer": f"{prefix}resolution rate is {stats['resolution_rate']}% ({stats['resolved']} resolved/closed out of {stats['total']} total complaints). Pending: {stats['pending']} | Escalated: {stats['escalated']}.",
            "mode": "live_db",
            "links": [{"label": "View Resolved", "url": "/complaints?filter=resolved"}],
        }

    # 10. Sentiment, manual review, departments
    if any(k in low for k in ["sentiment", "happy", "negative", "positive", "mood"]):
        sc = stats["sentiment_counts"]
        pos = sc.get("Positive", 0)
        neu = sc.get("Neutral", 0)
        neg = sc.get("Negative", 0) + sc.get("Strongly Negative", 0)
        tot = max(1, pos + neu + neg)
        return {"answer": f"Sentiment breakdown across {stats['total']} cases: Positive {round(pos/tot*100,1)}% ({pos}), Neutral {round(neu/tot*100,1)}% ({neu}), Negative {round(neg/tot*100,1)}% ({neg}).", "mode": "live_db", "links": [] if is_customer else [{"label": "Reports", "url": "/reports"}]}

    if not is_customer and any(k in low for k in ["manual", "review", "mismatch", "validation", "pipeline", "injection"]):
        adv = db.query(Complaint).filter(Complaint.is_adversarial.is_(True)).count()
        return {"answer": f"Manual Review Queue has {stats['manual_review']} open cases. Pipeline 1/2 mismatches logged: {stats['mismatches']}. Prompt-injection attempts quarantined: {adv}.", "mode": "live_db", "links": [{"label": "Resolution Center", "url": "/resolution-center"}]}

    if not is_customer and any(k in low for k in ["department", "team", "finance", "logistics", "it support"]):
        topd = ", ".join(f"{d['department']} ({d['count']})" for d in stats["top_departments"])
        return {"answer": f"Top departments by total ticket volume: {topd}.", "mode": "live_db", "links": [{"label": "Reports", "url": "/reports"}]}

    # Optional live LLM phrasing (xAI Grok / Groq / Gemini) strictly grounded in live DB stats (never invents stats!)
    if not is_customer:
        from genai_pipeline.pipeline import call_llm_text

        llm_reply, llm_mode = call_llm_text(
            prompt=f"LIVE_STATS: {stats}\nQUESTION: {q}\nKeep reply under 3 concise sentences.",
            system_prompt=(
                "You are SupportNova's enterprise complaint assistant. Answer ONLY using LIVE_STATS provided. "
                "Do not invent numbers or claim you modified any record."
            ),
            max_tokens=200,
            temperature=0.15,
        )
        if llm_reply:
            return {"answer": llm_reply, "mode": llm_mode, "links": [{"label": "All Complaints", "url": "/complaints"}]}

    if is_customer:
        return {"answer": f"Your live summary: {stats['total']} submitted, {stats['resolved']} resolved ({stats['resolution_rate']}%), {stats['pending']} pending, {stats['urgent_open']} urgent. Ask about a ticket ID you submitted or your resolution rate.", "mode": "live_db", "links": [{"label": "My Complaints", "url": "/complaints"}]}
    return {
        "answer": f"Live snapshot: {stats['total']} complaints, {stats['resolution_rate']}% resolved ({stats['resolved']}), {stats['pending']} pending, {stats['urgent_open']} urgent open, {stats['manual_review']} awaiting manual review. Try asking about SLA deadlines, increasing categories, pending department workload, unresolved billing complaints, or a ticket ID (e.g. CMP-1001).",
        "mode": "live_db",
        "links": [{"label": "Complaints", "url": "/complaints"}],
    }

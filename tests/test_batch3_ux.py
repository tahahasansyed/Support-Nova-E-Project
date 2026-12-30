"""Batch 3 UX, SLA, User Management, Follow-Up Queue & KB Verification Suite."""

from __future__ import annotations

import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi.testclient import TestClient

BASE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE_DIR))

from complaint_processing.processor import compute_sla_badge
from database.db import SessionLocal, init_db
from database.models import Complaint, FollowUp, User
from src.app import app


def _csrf(client: TestClient, path: str = "/login") -> str:
    html = client.get(path).text
    m = re.search(r'name="csrf_token"\s+content="([^"]+)"', html) or re.search(r'name="csrf_token"\s+value="([^"]+)"', html)
    assert m
    return m.group(1)


def _login(client: TestClient, u: str, p: str):
    tok = _csrf(client, "/login")
    return client.post("/login", data={"username": u, "password": p, "csrf_token": tok}, follow_redirects=False)


def test_b3_01_sla_real_timestamp_math():
    now = datetime.now(timezone.utc)
    c_ok = Complaint(complaint_id="SLA-1", priority="P2", status="In Progress", created_at=now - timedelta(hours=2), sla_due_at=now + timedelta(hours=34))
    res_ok = compute_sla_badge(c_ok, now)
    assert res_ok["status_label"] == "On Track" and res_ok["pct_elapsed"] < 20 and res_ok["remaining_hours"] == 34.0

    c_warn = Complaint(complaint_id="SLA-2", priority="P1", status="In Progress", created_at=now - timedelta(hours=10), sla_due_at=now + timedelta(hours=2))
    res_warn = compute_sla_badge(c_warn, now)
    assert res_warn["status_label"] == "Warning" and res_warn["pct_elapsed"] >= 75

    c_br = Complaint(complaint_id="SLA-3", priority="P0", status="Escalated", created_at=now - timedelta(hours=8), sla_due_at=now - timedelta(hours=4))
    res_br = compute_sla_badge(c_br, now)
    assert res_br["status_label"] == "Breached" and res_br["overdue_hours"] == 4.0 and res_br["pct_elapsed"] == 100


def test_b3_02_complaint_detail_and_directory_sorting():
    c = TestClient(app)
    assert _login(c, "taha", "admin123").status_code == 302
    det = c.get("/complaints/CMP-1001")
    assert det.status_code == 200
    assert "SLA Progress" in det.text
    assert "Schedule Follow-Up" in det.text

    for s in ("newest", "oldest", "priority", "sla"):
        r = c.get(f"/complaints?sort={s}")
        assert r.status_code == 200
    assert c.get("/complaints?date_to=not-a-date").status_code == 400


def test_b3_03_admin_user_management_rbac_and_crud():
    init_db()
    # Non-admin blocked
    agent = TestClient(app)
    assert _login(agent, "nina.agent", "agent123").status_code == 302
    assert agent.get("/users").status_code == 403

    admin = TestClient(app)
    assert _login(admin, "taha", "admin123").status_code == 302
    assert admin.get("/users").status_code == 200
    tok = _csrf(admin, "/users")

    uname = "b3_test_user"
    db = SessionLocal()
    try:
        old = db.query(User).filter(User.username == uname).first()
        if old:
            db.delete(old)
            db.commit()
    finally:
        db.close()

    try:
        # Create
        cr = admin.post("/users/create", data={
            "username": uname, "full_name": "B3 Tester", "email": "b3tester@example.com",
            "password": "StrongPassword123", "role": "agent", "department": "Support", "csrf_token": tok,
        }, follow_redirects=False)
        assert cr.status_code == 302

        db = SessionLocal()
        try:
            u = db.query(User).filter(User.username == uname).first()
            assert u is not None and u.password_hash.startswith("$2")
            uid = u.id
        finally:
            db.close()

        # Update role -> reviewer
        up = admin.post(f"/users/{uid}/update", data={"full_name": "B3 Reviewer", "role": "reviewer", "department": "Compliance", "customer_tier": "Standard", "csrf_token": tok}, follow_redirects=False)
        assert up.status_code == 302

        # Deactivate -> cannot login!
        tg = admin.post(f"/users/{uid}/toggle", data={"csrf_token": tok}, follow_redirects=False)
        assert tg.status_code == 302
        deact = TestClient(app)
        assert _login(deact, uname, "StrongPassword123").status_code == 401

        # Admin cannot demote/deactivate self
        admin_db = SessionLocal()
        try:
            taha = admin_db.query(User).filter(User.username == "taha").first()
            taha_id = taha.id
        finally:
            admin_db.close()
        self_dem = admin.post(f"/users/{taha_id}/update", data={"full_name": "Taha Hasan", "role": "agent", "department": "Support", "csrf_token": tok}, follow_redirects=False)
        assert "cannot+demote" in self_dem.headers["location"].lower()
    finally:
        db = SessionLocal()
        try:
            u = db.query(User).filter(User.username == uname).first()
            if u:
                db.delete(u)
                db.commit()
        finally:
            db.close()


def test_b3_04_follow_up_queue_crud_and_rbac():
    cust = TestClient(app)
    assert _login(cust, "ahmed.cust", "customer123").status_code == 302
    assert cust.get("/follow-ups").status_code == 403

    admin = TestClient(app)
    assert _login(admin, "taha", "admin123").status_code == 302
    assert admin.get("/follow-ups").status_code == 200
    tok = _csrf(admin, "/follow-ups")

    cr = admin.post("/follow-ups/create", data={
        "complaint_id": "CMP-1001", "assigned_agent": "Nina Qureshi",
        "follow_up_type": "Refund-Status Update", "scheduled_for": "2026-12-28T11:30",
        "notes": "Batch 3 test follow-up", "csrf_token": tok,
    }, follow_redirects=False)
    assert cr.status_code == 302

    db = SessionLocal()
    try:
        fu = db.query(FollowUp).filter(FollowUp.notes == "Batch 3 test follow-up").first()
        assert fu is not None
        fid = fu.id
    finally:
        db.close()

    try:
        upd = admin.post(f"/follow-ups/{fid}/update", data={"status": "Completed", "notes": "Completed in test", "csrf_token": tok}, follow_redirects=False)
        assert upd.status_code == 302
        db = SessionLocal()
        try:
            fu2 = db.query(FollowUp).filter(FollowUp.id == fid).first()
            assert fu2.status == "Completed" and fu2.completed_at is not None
        finally:
            db.close()
    finally:
        db = SessionLocal()
        try:
            fu3 = db.query(FollowUp).filter(FollowUp.id == fid).first()
            if fu3:
                db.delete(fu3)
                db.commit()
        finally:
            db.close()


def test_b3_05_assistant_grammar_and_kb_search():
    cust = TestClient(app)
    assert _login(cust, "ahmed.cust", "customer123").status_code == 302
    tok = _csrf(cust, "/")
    ans = cust.post("/api/assistant/query", json={"question": "Show today's urgent issues."}, headers={"X-CSRF-Token": tok}).json()["answer"]
    assert "Found 2 your" not in ans
    assert "for you" in ans.lower() or "0 urgent" in ans.lower()

    admin = TestClient(app)
    assert _login(admin, "taha", "admin123").status_code == 302
    kb = admin.get("/resolution-center?kb_search=Safety&kb_status=Active")
    assert kb.status_code == 200 and "POL-SAF-01" in kb.text

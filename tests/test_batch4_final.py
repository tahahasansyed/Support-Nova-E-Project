"""Batch 4 Final QA Suite — DB-Backed Settings, Routing/Escalation Rules, /escalations, /register, /profile & Multi-Page PDF."""

from __future__ import annotations

import re
import sys
from pathlib import Path

from fastapi.testclient import TestClient

BASE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE_DIR))

from database.db import SessionLocal, init_db
from database.models import (
    Complaint,
    DepartmentRecord,
    EscalationRecord,
    EscalationRuleRecord,
    RoutingRuleRecord,
    User,
)
from src.app import app


def _csrf(client: TestClient, path: str = "/login") -> str:
    html = client.get(path).text
    m = re.search(r'name="csrf_token"\s+content="([^"]+)"', html) or re.search(r'name="csrf_token"\s+value="([^"]+)"', html)
    assert m
    return m.group(1)


def _login(client: TestClient, u: str, p: str):
    tok = _csrf(client, "/login")
    return client.post("/login", data={"username": u, "password": p, "csrf_token": tok}, follow_redirects=False)


def test_b4_01_settings_db_departments_routing_escalation_crud():
    init_db()
    cfg_path = BASE_DIR / "config" / "settings.json"
    rte_path = BASE_DIR / "routing_rules" / "routing_rules.json"
    esc_path = BASE_DIR / "escalation_rules" / "escalation_rules.json"
    bak_cfg = cfg_path.read_text(encoding="utf-8")
    bak_rte = rte_path.read_text(encoding="utf-8")
    bak_esc = esc_path.read_text(encoding="utf-8")

    admin = TestClient(app)
    assert _login(admin, "taha", "admin123").status_code == 302
    assert admin.get("/settings").status_code == 200
    tok = _csrf(admin, "/settings")

    try:
        # Department add + duplicate reject
        r1 = admin.post("/settings/department/add", data={"name": "FieldOpsAudit", "description": "Temp dept", "csrf_token": tok}, follow_redirects=False)
        assert r1.status_code == 302
        r_dup = admin.post("/settings/department/add", data={"name": "FieldOpsAudit", "description": "Dup", "csrf_token": tok}, follow_redirects=False)
        assert r_dup.status_code == 400

        # Routing rule add + conflict reject
        rr = admin.post("/settings/routing/add", data={"category": "AuditCatB4", "primary_department": "FieldOpsAudit", "supporting_departments": "Support", "conditions": "test", "csrf_token": tok}, follow_redirects=False)
        assert rr.status_code == 302
        rr_dup = admin.post("/settings/routing/add", data={"category": "AuditCatB4", "primary_department": "Support", "csrf_token": tok}, follow_redirects=False)
        assert rr_dup.status_code == 400

        # Escalation rule add
        er = admin.post("/settings/escalation/add", data={"name": "B4 Temp Escalation", "trigger_type": "keyword", "keywords": "b4trigger", "urgency": "Critical", "priority": "P0", "escalation_level": "Critical Management Escalation", "department": "Safety", "csrf_token": tok}, follow_redirects=False)
        assert er.status_code == 302

        # Verify synced to JSON files read by Pipeline 2
        assert "FieldOpsAudit" in cfg_path.read_text(encoding="utf-8")
        assert "AuditCatB4" in rte_path.read_text(encoding="utf-8")
        assert "b4trigger" in esc_path.read_text(encoding="utf-8")
    finally:
        db = SessionLocal()
        try:
            db.query(DepartmentRecord).filter(DepartmentRecord.name == "FieldOpsAudit").delete()
            db.query(RoutingRuleRecord).filter(RoutingRuleRecord.category == "AuditCatB4").delete()
            db.query(EscalationRuleRecord).filter(EscalationRuleRecord.name == "B4 Temp Escalation").delete()
            db.commit()
        finally:
            db.close()
        cfg_path.write_text(bak_cfg, encoding="utf-8")
        rte_path.write_text(bak_rte, encoding="utf-8")
        esc_path.write_text(bak_esc, encoding="utf-8")


def test_b4_02_escalations_workflow_and_rbac():
    from src.app import _initialize_application
    _initialize_application()
    cust = TestClient(app)
    assert _login(cust, "ahmed.cust", "customer123").status_code == 302
    assert cust.get("/escalations").status_code == 403

    admin = TestClient(app)
    assert _login(admin, "taha", "admin123").status_code == 302
    r = admin.get("/escalations")
    assert r.status_code == 200 and "Escalation Management" in r.text

    db = SessionLocal()
    try:
        rec = db.query(EscalationRecord).first()
        assert rec is not None
        eid, orig_status, orig_agent = rec.id, rec.status, rec.responsible_agent
    finally:
        db.close()

    try:
        tok = _csrf(admin, "/escalations")
        u = admin.post(f"/escalations/{eid}/update", data={"status": "In Review", "responsible_agent": "Sara Mahmood", "comment": "B4 check", "csrf_token": tok}, follow_redirects=False)
        assert u.status_code == 302
        db = SessionLocal()
        try:
            rec2 = db.query(EscalationRecord).filter(EscalationRecord.id == eid).first()
            assert rec2.status == "In Review" and rec2.responsible_agent == "Sara Mahmood"
        finally:
            db.close()
    finally:
        db = SessionLocal()
        try:
            rec3 = db.query(EscalationRecord).filter(EscalationRecord.id == eid).first()
            if rec3:
                rec3.status = orig_status
                rec3.responsible_agent = orig_agent
                db.commit()
        finally:
            db.close()


def test_b4_03_customer_register_and_profile_password_change():
    uname = "b4_self_cust"
    db = SessionLocal()
    try:
        old = db.query(User).filter(User.username == uname).first()
        if old:
            db.delete(old)
            db.commit()
    finally:
        db.close()

    try:
        c = TestClient(app)
        assert c.get("/register").status_code == 200
        tok = _csrf(c, "/register")
        # Attempt role escalation via extra field `role=admin` -> must STILL be 'customer'!
        reg = c.post("/register", data={
            "full_name": "Self Reg Customer", "username": uname, "email": "selfreg_b4@example.com",
            "password": "Password123", "confirm_password": "Password123", "role": "admin", "csrf_token": tok,
        }, follow_redirects=False)
        assert reg.status_code == 302

        # Verify role forced to customer and cannot reach admin pages
        assert c.get("/settings").status_code == 403
        assert c.get("/users").status_code == 403
        assert c.get("/profile").status_code == 200

        # Profile update + password change
        ptok = _csrf(c, "/profile")
        assert c.post("/profile/update", data={"full_name": "Updated Self Cust", "email": "selfreg_b4@example.com", "csrf_token": ptok}, follow_redirects=False).status_code == 302
        pw_ok = c.post("/profile/password", data={"current_password": "Password123", "new_password": "NewPassword456", "confirm_password": "NewPassword456", "csrf_token": ptok}, follow_redirects=False)
        assert "changed+successfully" in pw_ok.headers["location"].lower()

        # Login with new password succeeds
        c2 = TestClient(app)
        assert _login(c2, uname, "NewPassword456").status_code == 302
    finally:
        db = SessionLocal()
        try:
            u = db.query(User).filter(User.username == uname).first()
            if u:
                db.delete(u)
                db.commit()
        finally:
            db.close()


def test_b4_04_full_multipage_pdf_export_no_truncation():
    admin = TestClient(app)
    assert _login(admin, "taha", "admin123").status_code == 302
    r = admin.get("/api/reports/export/complaints?fmt=pdf")
    assert r.status_code == 200
    assert r.content.startswith(b"%PDF-")
    # Non-truncated 600-row landscape PDF with summary + chart MUST span many pages & be substantially larger than truncated 9KB PDF
    import pymupdf
    doc = pymupdf.open(stream=r.content, filetype="pdf")
    try:
        assert len(doc) >= 10, f"Expected multi-page full export (>=10 pages for 600 rows), got {len(doc)}"
        first_txt = doc[0].get_text()
        last_txt = doc[-1].get_text()
        assert "Total Complaints" in first_txt
        assert f"Page {len(doc)} of {len(doc)}" in last_txt
    finally:
        doc.close()


def test_b4_05_project_report_exceeds_2000_words():
    rpt = (BASE_DIR / "documentation" / "PROJECT_REPORT.md").read_text(encoding="utf-8")
    words = len(rpt.split())
    assert words >= 2000, f"Expected >=2000 words in PROJECT_REPORT.md, got {words}"

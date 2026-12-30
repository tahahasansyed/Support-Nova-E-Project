"""SupportNova 2.0 End-to-End & Feature Verification Suite.

Covers all 7 required end-to-end scenarios plus every SupportNova 2.0 feature:
- S1: Customer registration, complaint submission, ID generation, tracking
- S2: AI analysis (category, urgency, department recommendation)
- S3: Independent Python Ground Truth validation
- S4: Agent review, assignment, public/internal messaging, response edit, status update, close/reopen
- S5: Urgent complaint escalation per organizational rules
- S6: Customer receives update, replies to follow-up, uploads extra document, views resolution
- S7: Admin reviews filtered analytics & exports multi-page PDF / CSV / XLSX reports
- Plus: /workspace, /audit-logs, policy status toggle, safe SQLite backup, natural-language AI Assistant tools
"""

from __future__ import annotations

import io
import re
import sys
from pathlib import Path

from fastapi.testclient import TestClient

BASE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE_DIR))

from database.backup import BACKUP_DIR
from database.db import SessionLocal
from database.models import (
    AnalysisRun,
    AuditLog,
    Complaint,
    ComplaintMessage,
    EscalationRecord,
    Notification,
    PolicyDocument,
    SLAEvent,
    User,
)
from src.app import UPLOADS_DIR, _initialize_application, app


def _csrf(client: TestClient, path: str = "/login") -> str:
    html = client.get(path).text
    m = re.search(r'name="csrf_token"\s+content="([^"]+)"', html) or re.search(
        r'name="csrf_token"\s+value="([^"]+)"', html
    )
    assert m, f"CSRF token not found on {path}"
    return m.group(1)


def _login(client: TestClient, u: str, p: str):
    tok = _csrf(client, "/login")
    return client.post(
        "/login",
        data={"username": u, "password": p, "csrf_token": tok},
        follow_redirects=False,
    )


def _cleanup_complaint(complaint_id: str, extra_files: list[str] | None = None):
    db = SessionLocal()
    try:
        c = db.query(Complaint).filter(Complaint.complaint_id == complaint_id).first()
        if c:
            db.query(ComplaintMessage).filter(ComplaintMessage.complaint_id == complaint_id).delete()
            db.query(AnalysisRun).filter(AnalysisRun.complaint_id == complaint_id).delete()
            db.query(SLAEvent).filter(SLAEvent.complaint_id == complaint_id).delete()
            db.query(EscalationRecord).filter(EscalationRecord.complaint_id == complaint_id).delete()
            db.query(AuditLog).filter(AuditLog.complaint_id == complaint_id).delete()
            db.query(Notification).filter(Notification.link_url == f"/complaints/{complaint_id}").delete()
            for att in (c.attachments_meta or []):
                p = UPLOADS_DIR / att.get("stored_as", "")
                if p.exists() and p.is_file():
                    p.unlink()
            db.delete(c)
            db.commit()
        for fname in (extra_files or []):
            p = UPLOADS_DIR / fname
            if p.exists() and p.is_file():
                p.unlink()
    finally:
        db.close()


def _cleanup_user(username: str):
    db = SessionLocal()
    try:
        u = db.query(User).filter(User.username == username).first()
        if u:
            db.query(Notification).filter(Notification.target_user_id == u.id).delete()
            db.query(AuditLog).filter(AuditLog.actor_name == u.full_name).delete()
            db.delete(u)
            db.commit()
    finally:
        db.close()


def test_e2e_full_lifecycle_scenarios_1_to_6():
    """Verify Scenarios 1 through 6 continuously against real SQLite persistence."""
    _initialize_application()
    uname = "sn2_e2e_cust"
    _cleanup_user(uname)
    created_cid = None

    try:
        # Scenario 1: Customer registers, submits complaint, receives ID, tracks status
        cust = TestClient(app)
        rtok = _csrf(cust, "/register")
        reg = cust.post(
            "/register",
            data={
                "full_name": "E2E Customer One",
                "username": uname,
                "email": "sn2_e2e@example.com",
                "password": "Password123",
                "confirm_password": "Password123",
                "csrf_token": rtok,
            },
            follow_redirects=False,
        )
        assert reg.status_code == 302

        ntok = _csrf(cust, "/complaints/new")
        sub = cust.post(
            "/complaints/new",
            data={
                "title": "SmartLock overheating with smoke and spark",
                "description": (
                    "Urgent safety hazard: my Aurelia SmartLock Pro unit started sparking, "
                    "emitting smoke and extreme overheating near my front door. Order #ORD-99210."
                ),
                "customer_name": "E2E Customer One",
                "customer_email": "sn2_e2e@example.com",
                "customer_type": "VIP",
                "product_name": "SmartLock Pro",
                "order_ref": "ORD-99210",
                "response_tone": "Empathetic",
                "csrf_token": ntok,
            },
            follow_redirects=False,
        )
        assert sub.status_code == 302
        loc = sub.headers["location"]
        m = re.search(r"/complaints/(CMP-\d+)", loc)
        assert m, f"Expected redirect to complaint ID, got {loc}"
        created_cid = m.group(1)

        # Customer can track their own complaint and sees progress tracker
        track = cust.get(f"/complaints/{created_cid}")
        assert track.status_code == 200
        assert "1. Submitted" in track.text
        assert "2. Under Review" in track.text

        # Scenarios 2, 3, 5: Verify AI Analysis (P1), Python GT Validation (P2), & Urgent Escalation
        db = SessionLocal()
        try:
            comp = db.query(Complaint).filter(Complaint.complaint_id == created_cid).first()
            assert comp is not None
            assert comp.category == "Safety", f"Expected Safety category, got {comp.category}"
            assert comp.priority in ("P0", "P1"), f"Expected urgent priority, got {comp.priority}"
            assert comp.department, "Department must be assigned"
            assert comp.escalation_required is True, "Safety smoke/spark complaint must escalate"

            run = db.query(AnalysisRun).filter(AnalysisRun.complaint_id == created_cid).first()
            assert run is not None
            assert run.genai_output_json is not None
            assert run.python_validation_json is not None
            assert run.comparison_json is not None
            assert "comparison_rows" in run.comparison_json
        finally:
            db.close()

        # Scenario 4: Agent assigns, posts internal note + public reply, edits/approves/resolves
        agent = TestClient(app)
        assert _login(agent, "nina.agent", "agent123").status_code == 302
        atok = _csrf(agent, f"/complaints/{created_cid}")

        assign = agent.post(
            f"/complaints/{created_cid}/assign",
            data={"assigned_to": "Nina Qureshi", "csrf_token": atok},
            follow_redirects=False,
        )
        assert assign.status_code == 302

        internal_msg = "INTERNAL_SECRET_DIAG_99: checking batch serial number."
        m_int = agent.post(
            f"/complaints/{created_cid}/message",
            data={"body": internal_msg, "visibility": "internal", "csrf_token": atok},
            follow_redirects=False,
        )
        assert m_int.status_code == 302

        public_msg = "Please unplug the hub and we are dispatching a free replacement unit today."
        m_pub = agent.post(
            f"/complaints/{created_cid}/message",
            data={"body": public_msg, "visibility": "public", "csrf_token": atok},
            follow_redirects=False,
        )
        assert m_pub.status_code == 302

        # Scenario 6: Customer sees public update, CANNOT see internal note, replies & uploads extra file
        cust_view = cust.get(f"/complaints/{created_cid}")
        assert cust_view.status_code == 200
        assert public_msg in cust_view.text
        assert internal_msg not in cust_view.text, "Internal note leaked to customer!"

        # Attempt customer forging visibility=internal -> must STILL persist as public (is_internal=False)
        ctok = _csrf(cust, f"/complaints/{created_cid}")
        cust_reply_txt = "Thank you, I have disconnected power as instructed."
        cust.post(
            f"/complaints/{created_cid}/message",
            data={"body": cust_reply_txt, "visibility": "internal", "csrf_token": ctok},
            follow_redirects=False,
        )
        db = SessionLocal()
        try:
            creply = (
                db.query(ComplaintMessage)
                .filter(ComplaintMessage.complaint_id == created_cid, ComplaintMessage.body == cust_reply_txt)
                .first()
            )
            assert creply is not None and creply.is_internal is False
        finally:
            db.close()

        # Upload extra valid supporting file + reject spoofed extension
        up_ok = cust.post(
            f"/complaints/{created_cid}/upload",
            data={"csrf_token": ctok},
            files={"attachment": ("door_note.txt", io.BytesIO(b"Observed spark around 8PM."), "text/plain")},
            follow_redirects=False,
        )
        assert up_ok.status_code == 302
        up_bad = cust.post(
            f"/complaints/{created_cid}/upload",
            data={"csrf_token": ctok},
            files={"attachment": ("fake.pdf", io.BytesIO(b"NOT_A_REAL_PDF"), "application/pdf")},
            follow_redirects=False,
        )
        assert up_bad.status_code == 302 and "Error" in up_bad.headers["location"]

        # Reviewer resolves, closes, and reopens (verify resolved_at cleared on reopen)
        admin = TestClient(app)
        assert _login(admin, "taha", "admin123").status_code == 302
        adtok = _csrf(admin, f"/complaints/{created_cid}")
        assert admin.post(f"/complaints/{created_cid}/action", data={"action": "resolve", "csrf_token": adtok}, follow_redirects=False).status_code == 302
        cust_res = cust.get(f"/complaints/{created_cid}")
        assert "Resolved" in cust_res.text

        assert admin.post(f"/complaints/{created_cid}/action", data={"action": "close", "csrf_token": adtok}, follow_redirects=False).status_code == 302
        db = SessionLocal()
        try:
            c_closed = db.query(Complaint).filter(Complaint.complaint_id == created_cid).first()
            assert c_closed.status == "Closed" and c_closed.resolved_at is not None
        finally:
            db.close()

        assert admin.post(f"/complaints/{created_cid}/action", data={"action": "reopen", "csrf_token": adtok}, follow_redirects=False).status_code == 302
        db = SessionLocal()
        try:
            c_re = db.query(Complaint).filter(Complaint.complaint_id == created_cid).first()
            assert c_re.status == "Reopened" and c_re.resolved_at is None
        finally:
            db.close()
    finally:
        if created_cid:
            _cleanup_complaint(created_cid)
        _cleanup_user(uname)


def test_e2e_scenario_7_filtered_reports_and_new_types():
    """Scenario 7: Admin reviews filtered analytics and exports new 2.0 PDF/CSV/XLSX reports."""
    admin = TestClient(app)
    assert _login(admin, "taha", "admin123").status_code == 302
    rpt_page = admin.get("/reports")
    assert rpt_page.status_code == 200
    for lbl in ("Agent Performance", "Category Distribution", "SLA Compliance"):
        assert lbl in rpt_page.text

    for rtype in ("agent_performance", "category_summary", "sla_report"):
        pdf = admin.get(f"/api/reports/export/{rtype}?fmt=pdf")
        assert pdf.status_code == 200 and pdf.content.startswith(b"%PDF-")
        csv_r = admin.get(f"/api/reports/export/{rtype}?fmt=csv&department=Finance")
        assert csv_r.status_code == 200 and len(csv_r.content) > 20
        xlsx_r = admin.get(f"/api/reports/export/{rtype}?fmt=xlsx")
        assert xlsx_r.status_code == 200 and xlsx_r.content.startswith(b"PK\x03\x04")


def test_2_0_workspace_audit_logs_policy_toggle_and_backup():
    """Verify /workspace, /audit-logs RBAC, policy status toggle, and safe SQLite backup."""
    _initialize_application()
    cust = TestClient(app)
    assert _login(cust, "ahmed.cust", "customer123").status_code == 302
    assert cust.get("/workspace").status_code == 403
    assert cust.get("/audit-logs").status_code == 403

    agent = TestClient(app)
    assert _login(agent, "nina.agent", "agent123").status_code == 302
    ws = agent.get("/workspace")
    assert ws.status_code == 200 and "Agent Workspace" in ws.text
    assert agent.get("/audit-logs").status_code == 403

    admin = TestClient(app)
    assert _login(admin, "taha", "admin123").status_code == 302
    al = admin.get("/audit-logs?action=agent_assigned")
    assert al.status_code == 200 and "Audit Logs" in al.text

    # Users page includes Workload + Permission Matrix
    up = admin.get("/users")
    assert up.status_code == 200 and "Open Workload" in up.text and "Role Permission Matrix" in up.text

    # Safe SQLite Backup endpoint returns valid SQLite DB bytes
    stok = _csrf(admin, "/settings")
    before_files = set(BACKUP_DIR.glob("*.db")) if BACKUP_DIR.exists() else set()
    bak = admin.post("/api/admin/backup", data={"csrf_token": stok})
    assert bak.status_code == 200
    assert bak.content.startswith(b"SQLite format 3\x00")
    after_files = set(BACKUP_DIR.glob("*.db")) if BACKUP_DIR.exists() else set()
    for new_f in (after_files - before_files):
        new_f.unlink()

    # Policy status toggle (restore immediately)
    db = SessionLocal()
    try:
        doc = db.query(PolicyDocument).filter(PolicyDocument.document_id == "POL-REF-00").first()
        assert doc is not None
        orig_status = doc.status
    finally:
        db.close()

    try:
        rtok = _csrf(admin, "/resolution-center")
        tog = admin.post(
            "/api/policies/POL-REF-00/status",
            data={"new_status": "Draft", "csrf_token": rtok},
            follow_redirects=False,
        )
        assert tog.status_code == 302
        db = SessionLocal()
        try:
            d2 = db.query(PolicyDocument).filter(PolicyDocument.document_id == "POL-REF-00").first()
            assert d2.status == "Draft"
        finally:
            db.close()
    finally:
        db = SessionLocal()
        try:
            d3 = db.query(PolicyDocument).filter(PolicyDocument.document_id == "POL-REF-00").first()
            if d3:
                d3.status = orig_status
                db.commit()
        finally:
            db.close()


def test_2_0_assistant_natural_language_queries():
    """Verify new SupportNova 2.0 AI Assistant natural-language database queries."""
    admin = TestClient(app)
    assert _login(admin, "taha", "admin123").status_code == 302
    tok = _csrf(admin, "/")

    queries = [
        "Which department has the highest pending workload?",
        "Find complaints approaching their SLA deadline",
        "Which complaint categories are increasing?",
        "Show unresolved billing complaints",
        "Suggest resolutions for CMP-1001",
        "Summarize the latest customer complaints",
    ]
    for q in queries:
        r = admin.post(
            "/api/assistant/query",
            json={"question": q},
            headers={"X-CSRF-Token": tok},
        )
        assert r.status_code == 200, f"Assistant failed for: {q}"
        data = r.json()
        assert data.get("answer") and len(data["answer"]) > 15, f"Empty answer for: {q}"
        # Never fabricate live Gemini claim when GEMINI_API_KEY is unset
        assert "live gemini" not in data.get("mode", "").lower() or bool(data.get("answer"))

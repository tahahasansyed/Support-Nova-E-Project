"""Batch 1 Critical Security Verification Suite for SupportNova."""

from __future__ import annotations

import re
import shutil
import sys
import time
from pathlib import Path

from fastapi.testclient import TestClient

BASE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE_DIR))

from database.db import SessionLocal, init_db
from database.models import Notification, User
from security import auth as sec_auth
from src.app import app


def _csrf(client: TestClient, path: str = "/login") -> str:
    html = client.get(path).text
    m = re.search(r'name="csrf_token"\s+content="([^"]+)"', html) or re.search(r'name="csrf_token"\s+value="([^"]+)"', html)
    assert m, f"No CSRF token found on {path}"
    return m.group(1)


def _login(client: TestClient, u: str, p: str):
    tok = _csrf(client, "/login")
    return client.post("/login", data={"username": u, "password": p, "csrf_token": tok}, follow_redirects=False)


def test_passwords_hashed_with_bcrypt():
    init_db()
    db = SessionLocal()
    try:
        users = db.query(User).all()
        assert len(users) >= 5
        for u in users:
            assert u.password_hash.startswith("$2"), f"User {u.username} password is not bcrypt hashed!"
            assert u.password_hash not in ("admin123", "manager123", "reviewer123", "agent123", "customer123")
    finally:
        db.close()


def test_security_headers_and_cookie_flags():
    c = TestClient(app)
    r = c.get("/login")
    assert r.status_code == 200
    assert r.headers["x-content-type-options"] == "nosniff"
    assert r.headers["x-frame-options"] == "DENY"
    assert r.headers["referrer-policy"] == "strict-origin-when-cross-origin"
    assert "content-security-policy" in r.headers
    assert "no-store" in r.headers.get("cache-control", "")
    set_cookie = r.headers.get("set-cookie", "").lower()
    assert "httponly" in set_cookie and "samesite=lax" in set_cookie


def test_csrf_protection_enforced_on_mutations():
    c = TestClient(app)
    # Login without CSRF -> 403
    assert c.post("/login", data={"username": "taha", "password": "admin123"}).status_code == 403
    # Login properly
    assert _login(c, "taha", "admin123").status_code == 302
    # JSON & Form POSTs without CSRF -> 403
    assert c.post("/api/assistant/query", json={"question": "hello"}).status_code == 403
    assert c.post("/api/notifications/mark-read").status_code == 403
    assert c.post("/settings/sla", data={"p0_res": 4, "p1_res": 12, "p2_res": 36, "p3_res": 72}).status_code == 403
    assert c.post("/complaints/CMP-1001/action", data={"action": "comment", "comment": "x"}).status_code == 403


def test_customer_idor_and_all_data_leaks_closed():
    init_db()
    db = SessionLocal()
    try:
        # Remember unread staff notification count
        staff_unread_before = db.query(Notification).filter(Notification.is_read.is_(False), Notification.target_role == "staff").count()
    finally:
        db.close()

    cust = TestClient(app)
    assert _login(cust, "ahmed.cust", "customer123").status_code == 302

    # 1. IDOR blocked on other customer's complaint
    assert cust.get("/complaints/CMP-1002").status_code == 403
    # 2. Customer CAN view own complaint (CMP-1001) without internal AI diff / audit trail
    own = cust.get("/complaints/CMP-1001")
    assert own.status_code == 200
    assert "Pipeline 1 (GenAI) vs Pipeline 2" not in own.text
    assert "Immutable Audit Trail" not in own.text
    assert "Verification Score" not in own.text

    # 3. All-time KPIs scoped strictly to customer (NOT 600!)
    m_all = cust.get("/api/dashboard/metrics?days=3650").json()
    assert m_all["kpis"]["total"]["value"] < 20

    # 4. Sidebar badge & Notifications bell do NOT leak internal alerts
    home = cust.get("/").text
    assert "CMP-1002" not in home
    assert "Prompt Injection" not in home
    assert 'sn-nav-badge">74' not in home

    # 5. Customer mark-read does NOT clear staff notifications
    tok = _csrf(cust, "/")
    assert cust.post("/api/notifications/mark-read", headers={"X-CSRF-Token": tok}).status_code == 200
    db = SessionLocal()
    try:
        staff_unread_after = db.query(Notification).filter(Notification.is_read.is_(False), Notification.target_role == "staff").count()
        assert staff_unread_after == staff_unread_before
    finally:
        db.close()

    # 6. Customer AI Assistant does NOT leak global urgent count or other customers' tickets
    a_urg = cust.post("/api/assistant/query", json={"question": "Show today's urgent issues."}, headers={"X-CSRF-Token": tok}).json()
    assert "CMP-1002" not in a_urg["answer"]
    assert "74 " not in a_urg["answer"] and "77 " not in a_urg["answer"]
    a_idor = cust.post("/api/assistant/query", json={"question": "Status of CMP-1002"}, headers={"X-CSRF-Token": tok}).json()
    assert "Elena" not in a_idor["answer"]


def test_session_idle_expiration(monkeypatch):
    monkeypatch.setattr(sec_auth, "SESSION_IDLE_TIMEOUT_SECONDS", 1)
    c = TestClient(app)
    assert _login(c, "taha", "admin123").status_code == 302
    assert c.get("/api/dashboard/metrics").status_code == 200
    time.sleep(1.3)
    assert c.get("/api/dashboard/metrics").status_code == 401


def test_login_rate_limiting():
    sec_auth._failed_logins.clear()
    c = TestClient(app)
    tok = _csrf(c, "/login")
    last_status = 0
    for _ in range(sec_auth.LOGIN_MAX_ATTEMPTS + 1):
        r = c.post("/login", data={"username": "brute_target", "password": "wrong", "csrf_token": tok}, follow_redirects=False)
        last_status = r.status_code
    assert last_status == 429
    sec_auth._failed_logins.clear()


def test_strict_validation_and_magic_bytes():
    cfg_path = BASE_DIR / "config" / "settings.json"
    bak = cfg_path.read_text(encoding="utf-8")
    try:
        admin = TestClient(app)
        assert _login(admin, "taha", "admin123").status_code == 302
        tok = _csrf(admin, "/")

        # Negative SLA rejected (400)
        assert admin.post("/settings/sla", data={"p0_res": -5, "p1_res": 12, "p2_res": 36, "p3_res": 72, "csrf_token": tok}).status_code == 400
        # Duplicate category rejected (400)
        assert admin.post("/settings/category", data={"name": "Billing", "display_label": "Billing Dup", "default_department": "Finance", "subcategories": "X", "keywords": "x", "csrf_token": tok}).status_code == 400
        # Invalid report type & format & date rejected
        assert admin.get("/api/reports/export/nonexistent?fmt=csv").status_code == 404
        assert admin.get("/api/reports/export/complaints?fmt=exe").status_code == 400
        assert admin.get("/complaints?date_from=not-a-date").status_code == 400

        # Spoofed PDF magic bytes rejected (400)
        fake_pdf = admin.post(
            "/complaints/new",
            data={"title": "Spoofed pdf upload", "description": "Testing spoofed file extension content check.", "customer_name": "Sec Tester", "csrf_token": tok},
            files={"attachment": ("fake.pdf", b"not actually a pdf file", "application/pdf")},
            follow_redirects=False,
        )
        assert fake_pdf.status_code == 400

        # Path traversal download blocked
        assert admin.get("/complaints/CMP-1001/attachments/..%2F..%2Fconfig%2Fsettings.json").status_code in (400, 404)
    finally:
        cfg_path.write_text(bak, encoding="utf-8")


def test_secrets_never_exposed_in_responses():
    c = TestClient(app)
    assert _login(c, "taha", "admin123").status_code == 302
    for path in ["/", "/settings", "/ai-analysis", "/complaints"]:
        body = c.get(path).text
        assert "APP_SECRET_KEY=" not in body
        assert "AIza" not in body
        assert "supportnova-dev-secret" not in body


def test_get_logout_disabled_and_hsts_on_https(monkeypatch):
    c = TestClient(app)
    assert _login(c, "taha", "admin123").status_code == 302
    # GET /logout blocked (405) — forces CSRF-protected POST /logout
    assert c.get("/logout", follow_redirects=False).status_code == 405
    # Verify HSTS header emits when SESSION_COOKIE_SECURE=true
    monkeypatch.setenv("SESSION_COOKIE_SECURE", "true")
    r = c.get("/login")
    assert "strict-transport-security" in {k.lower() for k in r.headers.keys()}

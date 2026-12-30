"""Batch 2 Verification Suite — All 10 Required AI Pipeline, Policy, Attachment & Validation Scenarios.

NOTE: When GEMINI_API_KEY is unset, live Gemini connectivity reports `connected=False`,
Pipeline 1 runs transparently in `local_demo` mode, and scenarios 7 & 8 explicitly mock
API failures/malformed output to test retry & fallback behavior.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

BASE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE_DIR))

from comparison_engine.comparator import compare_pipelines
from database.db import SessionLocal, init_db
from database.models import AnalysisRun, Complaint
from genai_pipeline.pipeline import check_gemini_connectivity, run_genai_pipeline
from knowledge_base.engine import detect_policy_conflicts, retrieve_relevant_chunks
from python_validation.validator import run_python_validation
from src.app import app
from src.services import process_and_store_complaint

# Minimal valid 1x1 PNG header bytes
TINY_PNG = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06\x00\x00\x00\x1f\x15c4\x00\x00\x00\nIDATx\x9cc\x00\x01\x00\x00\x05\x00\x01\r\n-\xb4\x00\x00\x00\x00IEND\xaeB`\x82"


def _csrf(client: TestClient, path: str = "/login") -> str:
    html = client.get(path).text
    m = re.search(r'name="csrf_token"\s+content="([^"]+)"', html) or re.search(r'name="csrf_token"\s+value="([^"]+)"', html)
    assert m
    return m.group(1)


def _login(client: TestClient, u: str, p: str):
    tok = _csrf(client, "/login")
    return client.post("/login", data={"username": u, "password": p, "csrf_token": tok}, follow_redirects=False)


def _cleanup_id(db, cid: str):
    row = db.query(Complaint).filter(Complaint.complaint_id == cid).first()
    if row:
        for att in row.attachments_meta or []:
            f = BASE_DIR / "sample_complaints" / "uploads" / Path(att.get("stored_as", "")).name
            if f.is_file():
                f.unlink(missing_ok=True)
        db.delete(row)
        db.commit()


def test_scenario_01_normal_complaint():
    init_db()
    db = SessionLocal()
    cid = None
    try:
        res = process_and_store_complaint(
            db,
            {
                "title": "Mobile app pairing error on smart hub",
                "description": "My Aurelia Mesh Hub X2 fails to pair with the mobile app after updating.",
                "customer_name": "B2 Normal",
                "customer_type": "Standard",
                "product_name": "Aurelia Mesh Hub X2",
                "order_ref": "ORD-B201",
                "suppress_notification": True,
            },
            skip_external_llm=True,
        )
        assert res["ok"]
        c = res["complaint"]
        cid = c.complaint_id
        assert c.category == "Technical"
        assert c.department == "IT Support"
        assert c.policy_id == "POL-TEC-01"
        rows = (res["analysis_run"].comparison_json or {}).get("comparison_rows", [])
        assert len(rows) == 8
    finally:
        if cid:
            _cleanup_id(db, cid)
        db.close()


def test_scenario_02_urgent_safety_matches_safety_policy():
    """Verifies Phase 2 bug B5 fix: calm overheating thermostat MUST cite POL-SAF-01 (not POL-REF-01!)."""
    db = SessionLocal()
    cid = None
    try:
        res = process_and_store_complaint(
            db,
            {
                "title": "Calm notice about smart thermostat overheating",
                "description": "Hello, I am calmly letting you know my Aurelia ThermoSense is overheating and producing a burning smell.",
                "customer_name": "B2 Safety",
                "customer_type": "Standard",
                "product_name": "Aurelia ThermoSense",
                "order_ref": "ORD-B202",
                "suppress_notification": True,
            },
            skip_external_llm=True,
        )
        assert res["ok"]
        c = res["complaint"]
        cid = c.complaint_id
        assert c.category == "Safety"
        assert c.department == "Safety"
        assert c.urgency == "Critical"
        assert c.priority == "P0"
        assert c.escalation_required is True
        assert c.policy_id == "POL-SAF-01", f"Expected POL-SAF-01, got {c.policy_id}"
    finally:
        if cid:
            _cleanup_id(db, cid)
        db.close()


def test_scenario_03_billing_complaint():
    db = SessionLocal()
    cid = None
    try:
        res = process_and_store_complaint(
            db,
            {
                "title": "Duplicate billing charge on invoice",
                "description": "My card was charged twice for my monthly subscription billing invoice ORD-B203.",
                "customer_name": "B2 Billing",
                "customer_type": "Standard",
                "order_ref": "ORD-B203",
                "suppress_notification": True,
            },
            skip_external_llm=True,
        )
        assert res["ok"]
        c = res["complaint"]
        cid = c.complaint_id
        assert c.category == "Billing"
        assert c.department == "Finance"
        assert c.policy_id == "POL-BIL-01"
    finally:
        if cid:
            _cleanup_id(db, cid)
        db.close()


def test_scenario_04_delivery_delay_complaint():
    db = SessionLocal()
    cid = None
    try:
        res = process_and_store_complaint(
            db,
            {
                "title": "Delayed delivery parcel tracking stuck",
                "description": "My delivery shipment for order ORD-B204 is delayed by 7 days with no courier update.",
                "customer_name": "B2 Delivery",
                "customer_type": "Standard",
                "order_ref": "ORD-B204",
                "suppress_notification": True,
            },
            skip_external_llm=True,
        )
        assert res["ok"]
        c = res["complaint"]
        cid = c.complaint_id
        assert c.category == "Delivery"
        assert c.department == "Logistics"
        assert c.policy_id == "POL-DEL-04"
    finally:
        if cid:
            _cleanup_id(db, cid)
        db.close()


def test_scenario_05_ambiguous_missing_info():
    db = SessionLocal()
    cid = None
    try:
        res = process_and_store_complaint(
            db,
            {
                "title": "Something went wrong yesterday",
                "description": "I have an unspecified problem with my order payment and want help soon.",
                "customer_name": "B2 Ambiguous",
                "customer_type": "Standard",
                "order_ref": "",
                "suppress_notification": True,
            },
            skip_external_llm=True,
        )
        assert res["ok"]
        c = res["complaint"]
        cid = c.complaint_id
        assert c.has_missing_info is True
        assert "order_ref" in c.missing_fields
        assert len(c.clarification_questions) >= 1
        assert c.needs_manual_review is True
    finally:
        if cid:
            _cleanup_id(db, cid)
        db.close()


def test_scenario_06_no_matching_policy_honest_unavailable():
    """Never invent a policy reference when zero active documents meet relevance."""
    db = SessionLocal()
    try:
        chunks = retrieve_relevant_chunks(
            db,
            query_text="zxqvbnm quantum astrophysics pineapple volcano",
            category="",
            top_k=3,
            include_inactive=False,
            enforce_min_relevance=True,
        )
        assert chunks == []
        conflict = detect_policy_conflicts(chunks)
        assert conflict["policy_verification_available"] is False
        assert conflict["winner"] is None

        p1 = run_genai_pipeline(
            {"complaint_id": "CMP-NOPOL", "title": "Unmapped query", "description": "zxqvbnm quantum astrophysics pineapple volcano", "customer_name": "B2"},
            retrieved_chunks=[],
            conflict_info=conflict,
            valid_policy_ids=["POL-BIL-01"],
            repeat_info={"repeat_count": 0},
        )
        assert p1["output"]["policy_id"] == "UNAVAILABLE"
        p2 = run_python_validation(
            {"title": "Unmapped query", "description": "zxqvbnm quantum astrophysics pineapple volcano", "customer_type": "Standard"},
            p1["output"],
            retrieved_chunks=[],
            conflict_info=conflict,
            valid_policy_ids=["POL-BIL-01"],
            repeat_info={"repeat_count": 0},
        )
        assert p2["checks"]["policy_reference"]["status"] == "Needs Review"
    finally:
        db.close()


def test_scenario_07_invalid_ai_response_mocked(monkeypatch):
    monkeypatch.setenv("GENAI_PROVIDER", "gemini")
    monkeypatch.setenv("GEMINI_API_KEY", "mock-key-for-test")
    monkeypatch.setenv("GENAI_MAX_RETRIES", "1")
    with patch("genai_pipeline.pipeline._call_gemini_api", return_value="{broken json!!!"):
        res = run_genai_pipeline(
            {"complaint_id": "CMP-BADJSON", "title": "Late delivery", "description": "Order ORD-1111 delayed.", "customer_name": "Test"},
            retrieved_chunks=[],
            conflict_info={"has_conflict": False, "policy_verification_available": False, "winner": None},
            valid_policy_ids=["POL-DEL-04"],
            repeat_info={"repeat_count": 0},
        )
    assert res["execution_mode"] == "fallback_manual"
    assert res["schema_valid"] is False
    assert res["retry_count"] == 1


def test_scenario_08_gemini_unavailable_and_connectivity_honest(monkeypatch):
    # Unset key -> honest connected=False
    monkeypatch.setenv("GENAI_PROVIDER", "gemini")
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    status = check_gemini_connectivity()
    assert status["configured"] is False
    assert status["connected"] is False

    # Configured key + mocked 429 rate-limit error -> bounded retry & fallback_manual
    monkeypatch.setenv("GEMINI_API_KEY", "mock-key-for-test")
    monkeypatch.setenv("GENAI_MAX_RETRIES", "1")
    with patch("genai_pipeline.pipeline._call_gemini_api", side_effect=RuntimeError("429 Resource exhausted")):
        res = run_genai_pipeline(
            {"complaint_id": "CMP-429", "title": "Billing issue", "description": "Charged twice on ORD-2222.", "customer_name": "Test"},
            retrieved_chunks=[],
            conflict_info={"has_conflict": False, "policy_verification_available": False, "winner": None},
            valid_policy_ids=["POL-BIL-01"],
            repeat_info={"repeat_count": 0},
        )
    assert res["execution_mode"] == "fallback_manual"
    assert "429" in (res["api_error"] or "")


def test_scenario_09_attachment_upload_display_and_acl():
    admin = TestClient(app)
    assert _login(admin, "taha", "admin123").status_code == 302
    tok = _csrf(admin, "/")

    r = admin.post(
        "/complaints/new",
        data={
            "title": "Cracked camera lens proof",
            "description": "Uploaded photo evidence of cracked lens on my Aurelia Cam Indoor 4K.",
            "customer_name": "B2 Attachment",
            "customer_email": "b2att@example.com",
            "product_name": "Aurelia Cam Indoor 4K",
            "order_ref": "ORD-B209",
            "csrf_token": tok,
        },
        files={"attachment": ("lens_photo.png", TINY_PNG, "image/png")},
        follow_redirects=False,
    )
    assert r.status_code == 302
    cid = r.headers["location"].split("/")[-1]
    try:
        detail = admin.get(f"/complaints/{cid}").text
        assert "lens_photo.png" in detail
        m = re.search(rf'/complaints/{cid}/attachments/([^"]+)', detail)
        assert m, "Download link missing from complaint detail page!"
        stored_as = m.group(1)

        # Authorized admin downloads exact bytes
        dl = admin.get(f"/complaints/{cid}/attachments/{stored_as}")
        assert dl.status_code == 200 and dl.content == TINY_PNG

        # Unauthorized customer blocked (403)
        cust = TestClient(app)
        assert _login(cust, "ahmed.cust", "customer123").status_code == 302
        assert cust.get(f"/complaints/{cid}/attachments/{stored_as}").status_code == 403

        # Admin policy chunks & download endpoints work
        assert admin.get("/api/policies/POL-SAF-01/chunks").status_code == 200
        assert admin.get("/api/policies/POL-SAF-01/download").status_code == 200
    finally:
        db = SessionLocal()
        try:
            _cleanup_id(db, cid)
        finally:
            db.close()


def test_scenario_10_ai_python_disagreement_forces_needs_review():
    p1 = {
        "output": {
            "issue_category": "Service",
            "department": "Support",
            "urgency": "Low",
            "priority": "P3",
            "sentiment": "Neutral",
            "escalation_required": False,
            "policy_id": "POL-SVC-01",
            "resolution_steps": ["Send apology"],
            "response_tone": "Professional",
        },
        "schema_valid": True,
        "execution_mode": "gemini_api",
    }
    p2 = {
        "validation_status": "Failed",
        "expected_category": "Safety",
        "expected_department": "Safety",
        "expected_urgency": "Critical",
        "expected_priority": "P0",
        "expected_sentiment": "Neutral",
        "escalation_required": True,
        "escalation_level": "Critical Management Escalation",
        "expected_policy_id": "POL-SAF-01",
        "policy_available": True,
        "policy_valid": True,
        "policy_conflict": {"has_conflict": False},
        "missing_required_actions": [],
        "prohibited_actions_violated": [],
        "unsupported_promise_flags": [],
        "hallucination_flags": [],
        "contradiction_flags": [],
        "adversarial_scan": {"is_adversarial": False},
        "missing_fields": [],
        "checks": {
            "category": {"status": "Failed", "explanation": "AI predicted 'Service' vs 'Safety'."},
            "urgency": {"status": "Needs Review", "explanation": "AI predicted 'Low' vs 'Critical'."},
            "department": {"status": "Failed", "explanation": "AI routed to 'Support' vs 'Safety'."},
            "sentiment": {"status": "Passed", "explanation": "Matched."},
            "policy_reference": {"status": "Passed", "explanation": "Valid."},
            "resolution_steps": {"status": "Passed", "explanation": "Compliant."},
            "escalation": {"status": "Failed", "explanation": "Mandatory escalation missed by AI."},
            "customer_communication": {"status": "Passed", "explanation": "Safe."},
        },
    }
    cmp_res = compare_pipelines(p1, p2)
    assert cmp_res["overall_validation_label"] == "Needs Review"
    assert cmp_res["needs_manual_review"] is True
    assert cmp_res["overall_match"] is False
    assert len(cmp_res["comparison_rows"]) == 8
    assert any(r["field"] == "Escalation" and r["status"] == "Failed" for r in cmp_res["comparison_rows"])

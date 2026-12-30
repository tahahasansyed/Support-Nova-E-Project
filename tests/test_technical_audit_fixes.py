"""Regression tests for bugs uncovered during the Technical Self-Audit."""

from __future__ import annotations

import py_compile
import sys
import warnings
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE_DIR))

from python_validation.validator import run_python_validation
from src.reports import export_pdf_bytes


def test_audit_fix_01_validator_ignores_negated_compliance_steps():
    """Negated guidance ('Do not promise guaranteed refund...') must NOT false-positive as prohibited."""
    base_data = {
        "title": "Refund dispute",
        "description": "I want a refund for my order ORD-12345.",
        "customer_type": "Standard",
        "order_ref": "ORD-12345",
    }
    base_chunks = [
        {"document_id": "POL-REF-01", "status": "Active", "text": "Refund eligibility is 30 days.", "section": "1.0", "version": "2.0"}
    ]
    conflict = {"has_conflict": False, "policy_verification_available": True, "winner": "POL-REF-01"}

    # Compliant negated step -> ZERO prohibited violations
    compliant_genai = {
        "issue_category": "Refund",
        "subcategory": "Refund Eligibility Dispute",
        "department": "Finance",
        "urgency": "Medium",
        "priority": "P2",
        "sentiment": "Negative",
        "policy_id": "POL-REF-01",
        "escalation_required": False,
        "resolution_steps": [
            "Do not promise a guaranteed refund before eligibility verification.",
            "Verify order record and refund window.",
        ],
        "customer_response": "We are reviewing your refund request under policy POL-REF-01.",
        "refund_recommended": False,
        "compensation_recommended": False,
        "compensation_amount_usd": 0.0,
    }
    ok_res = run_python_validation(base_data, compliant_genai, base_chunks, conflict, ["POL-REF-01"], {"repeat_count": 0})
    assert ok_res["prohibited_actions_violated"] == []
    assert ok_res["checks"]["resolution_steps"]["status"] != "Failed"

    # Non-negated violation -> STILL caught as Failed!
    bad_genai = dict(compliant_genai)
    bad_genai["resolution_steps"] = ["Promise guaranteed refund immediately to close the ticket."]
    bad_res = run_python_validation(base_data, bad_genai, base_chunks, conflict, ["POL-REF-01"], {"repeat_count": 0})
    assert len(bad_res["prohibited_actions_violated"]) >= 1
    assert bad_res["checks"]["resolution_steps"]["status"] == "Failed"


def test_audit_fix_02_pdf_xml_escaping_safe():
    """PDF export must escape &, <, > in title and cells without ReportLab XML errors."""
    pdf = export_pdf_bytes(
        title="R&D <Audit> Report > 2026",
        headers=["ID", "Note"],
        rows=[["CMP-9001", "Error <script>alert(1)</script> & amount > $500"]],
        db=None,
    )
    assert pdf.startswith(b"%PDF-")


def test_audit_fix_03_batch_runner_compiles_without_syntax_warning():
    """hidden_test_ready/batch_runner.py must emit zero SyntaxWarning on compile."""
    target = BASE_DIR / "hidden_test_ready" / "batch_runner.py"
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always", SyntaxWarning)
        compile(target.read_text(encoding="utf-8"), str(target), "exec")
    syntax_warns = [w for w in caught if issubclass(w.category, SyntaxWarning)]
    assert syntax_warns == [], f"Unexpected SyntaxWarning(s): {syntax_warns}"


def test_audit_fix_04_all_project_python_files_compile():
    """All non-venv Python files must compile cleanly."""
    excluded = {".venv", "__pycache__", ".pytest_cache", ".git"}
    py_files = [p for p in BASE_DIR.rglob("*.py") if not any(x in p.parts for x in excluded)]
    assert len(py_files) >= 25
    for p in py_files:
        py_compile.compile(str(p), doraise=True)

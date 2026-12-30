"""Tests for xAI Grok & Groq OpenAI-compatible provider integration in Pipeline 1."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

BASE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE_DIR))

from genai_pipeline.pipeline import (
    call_llm_text,
    check_llm_connectivity,
    get_llm_status,
    run_genai_pipeline,
)


def _valid_sample_json(cid: str = "CMP-GROK-1") -> str:
    return json.dumps({
        "complaint_id": cid,
        "primary_issue": "Delivery: Delayed Delivery",
        "secondary_issues": [],
        "issue_category": "Delivery",
        "subcategory": "Delayed Delivery",
        "sentiment": "Negative",
        "emotion_indicators": ["Frustration"],
        "urgency": "High",
        "priority": "P1",
        "department": "Logistics",
        "supporting_departments": [],
        "entities": {"order_id": "ORD-7788"},
        "policy_id": "POL-DEL-04",
        "policy_section": "5.2",
        "policy_version": "1.0",
        "policy_applicability": "Applicable",
        "resolution_steps": ["Check courier tracking status.", "Update customer with ETA."],
        "escalation_required": False,
        "escalation_level": "No Escalation",
        "response_type": "Apology and Resolution Update",
        "response_tone": "Professional",
        "customer_response": "Dear Customer, thank you for contacting Aurelia SmartHome Support regarding order ORD-7788.",
        "follow_up_required": True,
    })


def test_grok_status_defaults_and_xai_alias(monkeypatch):
    monkeypatch.setenv("GENAI_PROVIDER", "grok")
    monkeypatch.delenv("GROK_API_KEY", raising=False)
    monkeypatch.delenv("XAI_API_KEY", raising=False)
    monkeypatch.delenv("GROK_MODEL", raising=False)
    st = get_llm_status()
    assert st["provider"] == "grok"
    assert st["provider_label"] == "xAI Grok"
    assert st["model"] == "grok-3-mini"
    assert st["base_url"] == "https://api.x.ai/v1"
    assert st["configured"] is False

    # XAI_API_KEY alias works seamlessly
    monkeypatch.setenv("XAI_API_KEY", "xai-test-alias-key")
    st2 = get_llm_status()
    assert st2["configured"] is True
    assert "xai-test-alias-key" not in json.dumps(st2)


def test_grok_key_prefix_hint_when_groq_key_misconfigured(monkeypatch):
    monkeypatch.setenv("GENAI_PROVIDER", "grok")
    monkeypatch.setenv("GROK_API_KEY", "gsk_wrong_provider_key")
    monkeypatch.setenv("GROK_BASE_URL", "https://api.x.ai/v1")
    st = get_llm_status()
    assert "GENAI_PROVIDER=groq" in st["key_hint"]


def test_grok_pipeline_success_and_headers(monkeypatch):
    monkeypatch.setenv("GENAI_PROVIDER", "grok")
    monkeypatch.setenv("GROK_API_KEY", "xai-mock-secret-key-999")
    monkeypatch.setenv("GROK_MODEL", "grok-3-mini")
    monkeypatch.setenv("GROK_BASE_URL", "https://api.x.ai/v1")

    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.json.return_value = {"choices": [{"message": {"content": _valid_sample_json("CMP-GROK-1")}}]}

    captured = {}

    def fake_post(url, headers=None, json=None):
        captured["url"] = url
        captured["headers"] = headers
        captured["json"] = json
        return mock_resp

    with patch("genai_pipeline.pipeline.httpx.Client") as mock_client_cls:
        mock_client = mock_client_cls.return_value.__enter__.return_value
        mock_client.post.side_effect = fake_post
        res = run_genai_pipeline(
            {"complaint_id": "CMP-GROK-1", "title": "Late delivery", "description": "Order ORD-7788 delayed 6 days.", "customer_name": "Sara"},
            retrieved_chunks=[],
            conflict_info={"has_conflict": False, "policy_verification_available": True, "winner": "POL-DEL-04"},
            valid_policy_ids=["POL-DEL-04"],
            repeat_info={"repeat_count": 0},
        )

    assert res["execution_mode"] == "grok_api"
    assert res["schema_valid"] is True
    assert captured["url"] == "https://api.x.ai/v1/chat/completions"
    assert captured["headers"]["Authorization"] == "Bearer xai-mock-secret-key-999"
    assert captured["json"]["model"] == "grok-3-mini"
    assert captured["json"]["response_format"] == {"type": "json_object"}


def test_grok_429_retry_then_success(monkeypatch):
    monkeypatch.setenv("GENAI_PROVIDER", "grok")
    monkeypatch.setenv("GROK_API_KEY", "xai-mock-retry-key")
    monkeypatch.setenv("GENAI_MAX_RETRIES", "2")

    calls = {"n": 0}

    def fake_chat(**_kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("429 Rate limited by API")
        return _valid_sample_json("CMP-RETRY-GROK")

    with patch("genai_pipeline.pipeline._call_openai_compat_chat", side_effect=fake_chat):
        res = run_genai_pipeline(
            {"complaint_id": "CMP-RETRY-GROK", "title": "Delayed order", "description": "Package ORD-7788 late.", "customer_name": "Ali"},
            retrieved_chunks=[],
            conflict_info={"has_conflict": False, "policy_verification_available": True, "winner": "POL-DEL-04"},
            valid_policy_ids=["POL-DEL-04"],
            repeat_info={"repeat_count": 0},
        )
    assert res["execution_mode"] == "grok_api"
    assert res["retry_count"] == 1
    assert res["schema_valid"] is True


def test_grok_error_never_leaks_api_key_and_falls_back(monkeypatch):
    secret = "xai-SUPER-SECRET-NEVER-LEAK"
    monkeypatch.setenv("GENAI_PROVIDER", "grok")
    monkeypatch.setenv("GROK_API_KEY", secret)
    monkeypatch.setenv("GENAI_MAX_RETRIES", "0")

    mock_resp = MagicMock()
    mock_resp.status_code = 401
    mock_resp.text = f"Unauthorized key {secret}"

    with patch("genai_pipeline.pipeline.httpx.Client") as mock_client_cls:
        mock_client_cls.return_value.__enter__.return_value.post.return_value = mock_resp
        res = run_genai_pipeline(
            {"complaint_id": "CMP-FAIL-GROK", "title": "Delayed order", "description": "Package ORD-7788 late.", "customer_name": "Ali"},
            retrieved_chunks=[],
            conflict_info={"has_conflict": False},
            valid_policy_ids=["POL-DEL-04"],
            repeat_info={"repeat_count": 0},
        )
        chk = check_llm_connectivity()

    assert res["execution_mode"] == "fallback_manual"
    assert res["schema_valid"] is False
    assert secret not in (res["api_error"] or "")
    assert chk["connected"] is False
    assert secret not in (chk["error"] or "")


def test_groq_provider_and_assistant_helper(monkeypatch):
    monkeypatch.setenv("GENAI_PROVIDER", "groq")
    monkeypatch.setenv("GROQ_API_KEY", "gsk_mock_groq_key")
    monkeypatch.delenv("GROQ_BASE_URL", raising=False)
    monkeypatch.delenv("GROQ_MODEL", raising=False)

    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.json.return_value = {"choices": [{"message": {"content": "OK"}}]}

    with patch("genai_pipeline.pipeline.httpx.Client") as mock_client_cls:
        mock_client_cls.return_value.__enter__.return_value.post.return_value = mock_resp
        chk = check_llm_connectivity()
        txt, mode = call_llm_text("Summarize stats")

    assert chk["provider"] == "groq"
    assert chk["base_url"] == "https://api.groq.com/openai/v1"
    assert chk["model"] == "qwen/qwen3.8-27b"
    assert chk["connected"] is True
    assert txt == "OK" and mode == "groq_api"

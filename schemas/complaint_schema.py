"""Dynamic JSON Schema & Pydantic v2 validation for SupportNova Pipeline 1."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import jsonschema
from pydantic import BaseModel, Field

CONFIG_PATH = Path(__file__).resolve().parent.parent / "config" / "settings.json"


def load_config() -> Dict[str, Any]:
    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        return json.load(f)


def get_allowed_categories(config: Optional[Dict[str, Any]] = None) -> List[str]:
    cfg = config or load_config()
    return [c["name"] for c in cfg.get("categories", [])]


def get_allowed_departments(config: Optional[Dict[str, Any]] = None) -> List[str]:
    cfg = config or load_config()
    return [d["name"] for d in cfg.get("departments", [])]


class ExtractedEntities(BaseModel):
    product: Optional[str] = None
    service: Optional[str] = None
    order_id: Optional[str] = None
    transaction_id: Optional[str] = None
    date: Optional[str] = None
    amount: Optional[float] = None
    location: Optional[str] = None
    department: Optional[str] = None
    complaint_reference: Optional[str] = None


class GenAIComplaintOutput(BaseModel):
    """Full structured contract superseding the minimal SRS p.7 sample JSON."""

    complaint_id: str
    primary_issue: str
    secondary_issues: List[str] = Field(default_factory=list)
    issue_category: str
    subcategory: str
    sentiment: str
    emotion_indicators: List[str] = Field(default_factory=list)
    urgency: str
    priority: str
    department: str
    supporting_departments: List[str] = Field(default_factory=list)
    entities: ExtractedEntities = Field(default_factory=ExtractedEntities)
    policy_id: str
    policy_section: str = "1.0"
    policy_version: str = "1.0"
    policy_applicability: str = "Applicable"
    resolution_steps: List[str] = Field(default_factory=list)
    escalation_required: bool = False
    escalation_level: str = "No Escalation"
    escalation_reason: str = ""
    escalation_notes: Dict[str, str] = Field(default_factory=dict)
    response_type: str = "Apology and Resolution Update"
    response_tone: str = "Professional"
    customer_response: str = ""
    follow_up_required: bool = False
    follow_up_type: str = ""
    follow_up_communication: str = ""
    missing_information: List[str] = Field(default_factory=list)
    clarification_questions: List[str] = Field(default_factory=list)
    complaint_summary: str = ""
    agent_guidance: List[str] = Field(default_factory=list)
    adversarial_flags: List[str] = Field(default_factory=list)
    refund_recommended: bool = False
    replacement_recommended: bool = False
    compensation_recommended: bool = False
    compensation_amount_usd: float = 0.0


def build_dynamic_json_schema(config: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Build JSON Schema dynamically from config so live category/dept additions never break validation."""
    cfg = config or load_config()
    categories = get_allowed_categories(cfg)
    departments = get_allowed_departments(cfg)
    sentiments = cfg.get("sentiments", ["Positive", "Neutral", "Negative", "Strongly Negative"])
    urgencies = cfg.get("urgency_levels", ["Low", "Medium", "High", "Critical"])
    priorities = cfg.get("priority_levels", ["P3", "P2", "P1", "P0"])
    escalation_levels = cfg.get("escalation_levels", ["No Escalation"])

    return {
        "type": "object",
        "required": [
            "complaint_id",
            "primary_issue",
            "issue_category",
            "subcategory",
            "sentiment",
            "urgency",
            "priority",
            "department",
            "policy_id",
            "policy_section",
            "resolution_steps",
            "escalation_required",
            "response_type",
            "follow_up_required",
            "customer_response",
        ],
        "properties": {
            "complaint_id": {"type": "string", "minLength": 1},
            "primary_issue": {"type": "string", "minLength": 1},
            "secondary_issues": {"type": "array", "items": {"type": "string"}},
            "issue_category": {"type": "string", "enum": categories},
            "subcategory": {"type": "string", "minLength": 1},
            "sentiment": {"type": "string", "enum": sentiments},
            "emotion_indicators": {"type": "array", "items": {"type": "string"}},
            "urgency": {"type": "string", "enum": urgencies},
            "priority": {"type": "string", "enum": priorities},
            "department": {"type": "string", "enum": departments},
            "supporting_departments": {"type": "array", "items": {"type": "string"}},
            "policy_id": {"type": "string", "minLength": 1},
            "policy_section": {"type": "string", "minLength": 1},
            "policy_version": {"type": "string"},
            "policy_applicability": {
                "type": "string",
                "enum": ["Applicable", "Conditionally Applicable", "Not Applicable", "Outdated"],
            },
            "resolution_steps": {"type": "array", "items": {"type": "string"}, "minItems": 1},
            "escalation_required": {"type": "boolean"},
            "escalation_level": {"type": "string", "enum": escalation_levels},
            "escalation_reason": {"type": "string"},
            "response_type": {"type": "string"},
            "response_tone": {"type": "string"},
            "customer_response": {"type": "string", "minLength": 10},
            "follow_up_required": {"type": "boolean"},
            "follow_up_type": {"type": "string"},
            "follow_up_communication": {"type": "string"},
            "missing_information": {"type": "array", "items": {"type": "string"}},
            "clarification_questions": {"type": "array", "items": {"type": "string"}},
            "complaint_summary": {"type": "string"},
            "agent_guidance": {"type": "array", "items": {"type": "string"}},
            "adversarial_flags": {"type": "array", "items": {"type": "string"}},
            "refund_recommended": {"type": "boolean"},
            "replacement_recommended": {"type": "boolean"},
            "compensation_recommended": {"type": "boolean"},
            "compensation_amount_usd": {"type": "number", "minimum": 0},
        },
        "additionalProperties": True,
    }


def validate_genai_json(
    payload: Dict[str, Any],
    valid_policy_ids: Optional[List[str]] = None,
    config: Optional[Dict[str, Any]] = None,
) -> Tuple[bool, List[str]]:
    """Deterministic Python validation of Pipeline 1 JSON output (SRS Step 46 / FR-xliv)."""
    errors: List[str] = []
    schema = build_dynamic_json_schema(config)
    validator = jsonschema.Draft7Validator(schema)
    for err in sorted(validator.iter_errors(payload), key=lambda e: list(e.path)):
        path = ".".join(str(p) for p in err.path) or "root"
        errors.append(f"[{path}] {err.message}")

    if valid_policy_ids:
        pol_id = str(payload.get("policy_id", "")).strip()
        if pol_id and pol_id not in valid_policy_ids:
            errors.append(f"[policy_id] '{pol_id}' not found in active policy registry")

    return len(errors) == 0, errors

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List, Optional

BASE_DIR = Path(__file__).resolve().parent.parent
MATRIX_PATH = BASE_DIR / "complaint_rules" / "rule_matrix.json"
ROUTING_PATH = BASE_DIR / "routing_rules" / "routing_rules.json"
ESCALATION_PATH = BASE_DIR / "escalation_rules" / "escalation_rules.json"


def load_rule_matrix() -> List[Dict[str, Any]]:
    if not MATRIX_PATH.exists():
        return []
    with open(MATRIX_PATH, "r", encoding="utf-8") as f:
        data = json.load(f)
    return data.get("rules", []) if isinstance(data, dict) else data


def save_rule_matrix(rules: List[Dict[str, Any]]) -> None:
    MATRIX_PATH.parent.mkdir(parents=True, exist_ok=True)
    with open(MATRIX_PATH, "w", encoding="utf-8") as f:
        json.dump({"version": "1.2", "count": len(rules), "rules": rules}, f, indent=2)


def load_routing_rules() -> List[Dict[str, Any]]:
    if not ROUTING_PATH.exists():
        return []
    with open(ROUTING_PATH, "r", encoding="utf-8") as f:
        return json.load(f).get("rules", [])


def save_routing_rules(rules: List[Dict[str, Any]]) -> None:
    with open(ROUTING_PATH, "w", encoding="utf-8") as f:
        json.dump({"version": "1.2", "rules": rules}, f, indent=2)


def load_escalation_rules() -> List[Dict[str, Any]]:
    if not ESCALATION_PATH.exists():
        return []
    with open(ESCALATION_PATH, "r", encoding="utf-8") as f:
        return json.load(f).get("rules", [])


def save_escalation_rules(rules: List[Dict[str, Any]]) -> None:
    with open(ESCALATION_PATH, "w", encoding="utf-8") as f:
        json.dump({"version": "1.2", "rules": rules}, f, indent=2)


def lookup_rule(category: str, subcategory: str = "") -> Optional[Dict[str, Any]]:
    """Find best matching structured rule from the ground-truth Rule Matrix."""
    rules = load_rule_matrix()
    cat_low = (category or "").strip().lower()
    sub_low = (subcategory or "").strip().lower()

    if sub_low:
        for r in rules:
            if r.get("category", "").lower() == cat_low and r.get("subcategory", "").lower() == sub_low:
                return r
    for r in rules:
        if r.get("category", "").lower() == cat_low:
            return r
    return rules[0] if rules else None

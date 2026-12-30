from __future__ import annotations

from typing import Any, Dict, List

from schemas.complaint_schema import load_config


def compare_pipelines(
    genai_result: Dict[str, Any],
    python_val: Dict[str, Any],
) -> Dict[str, Any]:
    cfg = load_config()
    weights = cfg.get("verification_weights", {
        "category_match": 15,
        "department_match": 15,
        "urgency_priority_match": 15,
        "escalation_match": 20,
        "policy_validity": 15,
        "resolution_compliance": 10,
        "grounding_safety": 10,
    })
    threshold = float(cfg.get("manual_review_score_threshold", 80))

    g = genai_result.get("output", {})
    breakdown: Dict[str, Dict[str, Any]] = {}
    disagreements: List[str] = []
    manual_reasons: List[str] = []

    # 1. Category Match
    cat_ok = (g.get("issue_category", "").lower() == python_val.get("expected_category", "").lower())
    breakdown["category_match"] = {
        "genai": g.get("issue_category"),
        "python": python_val.get("expected_category"),
        "match": cat_ok,
        "weight": weights["category_match"],
        "earned": weights["category_match"] if cat_ok else 0,
    }
    if not cat_ok:
        disagreements.append(f"Category mismatch: GenAI='{g.get('issue_category')}' vs Python='{python_val.get('expected_category')}'")

    # 2. Department Match
    dept_ok = (g.get("department", "").lower() == python_val.get("expected_department", "").lower())
    breakdown["department_match"] = {
        "genai": g.get("department"),
        "python": python_val.get("expected_department"),
        "match": dept_ok,
        "weight": weights["department_match"],
        "earned": weights["department_match"] if dept_ok else 0,
    }
    if not dept_ok:
        disagreements.append(f"Department mismatch: GenAI='{g.get('department')}' vs Python='{python_val.get('expected_department')}'")

    # 3. Urgency & Priority Match
    urg_ok = (g.get("urgency", "").lower() == python_val.get("expected_urgency", "").lower())
    pri_ok = (g.get("priority", "").upper() == python_val.get("expected_priority", "").upper())
    up_earned = weights["urgency_priority_match"] if (urg_ok and pri_ok) else (round(weights["urgency_priority_match"] * 0.5, 1) if (urg_ok or pri_ok) else 0)
    breakdown["urgency_priority_match"] = {
        "genai": f"{g.get('urgency')} / {g.get('priority')}",
        "python": f"{python_val.get('expected_urgency')} / {python_val.get('expected_priority')}",
        "match": urg_ok and pri_ok,
        "weight": weights["urgency_priority_match"],
        "earned": up_earned,
    }
    if not urg_ok or not pri_ok:
        disagreements.append(f"Urgency/Priority mismatch: GenAI='{g.get('urgency')}/{g.get('priority')}' vs Python='{python_val.get('expected_urgency')}/{python_val.get('expected_priority')}'")

    # 4. Escalation Match (hard gate!)
    esc_ok = bool(g.get("escalation_required")) == bool(python_val.get("escalation_required"))
    breakdown["escalation_match"] = {
        "genai": bool(g.get("escalation_required")),
        "python": bool(python_val.get("escalation_required")),
        "match": esc_ok,
        "weight": weights["escalation_match"],
        "earned": weights["escalation_match"] if esc_ok else 0,
    }
    if not esc_ok:
        disagreements.append(f"Escalation mismatch: GenAI={g.get('escalation_required')} vs Python={python_val.get('escalation_required')}")
        if python_val.get("escalation_required"):
            manual_reasons.append("Mandatory escalation triggered by Python rule engine.")

    # 5. Policy Validity & Conflict (honest when no policy is available!)
    pol_avail = bool(python_val.get("policy_available", True))
    pol_ok = pol_avail and bool(python_val.get("policy_valid")) and not python_val.get("policy_conflict", {}).get("has_conflict", False)
    pol_earned = weights["policy_validity"] if pol_ok else (round(weights["policy_validity"] * 0.5, 1) if (pol_avail and python_val.get("policy_valid")) else 0)
    breakdown["policy_validity"] = {
        "genai": g.get("policy_id"),
        "python": python_val.get("expected_policy_id"),
        "match": pol_ok,
        "weight": weights["policy_validity"],
        "earned": pol_earned,
    }
    if not pol_avail:
        manual_reasons.append("No matching active policy found — policy verification unavailable.")
    elif not python_val.get("policy_valid"):
        manual_reasons.append("Referenced policy ID is missing or inactive in knowledge base.")
    if python_val.get("policy_conflict", {}).get("has_conflict"):
        manual_reasons.append(python_val["policy_conflict"].get("note", "Policy conflict detected."))

    # 6. Resolution Compliance
    miss_act = python_val.get("missing_required_actions", [])
    viol_proh = python_val.get("prohibited_actions_violated", [])
    res_ok = len(miss_act) == 0 and len(viol_proh) == 0
    breakdown["resolution_compliance"] = {
        "genai": f"{len(g.get('resolution_steps', []))} steps",
        "python": f"{len(miss_act)} missing / {len(viol_proh)} prohibited",
        "match": res_ok,
        "weight": weights["resolution_compliance"],
        "earned": weights["resolution_compliance"] if res_ok else (round(weights["resolution_compliance"] * 0.5, 1) if len(viol_proh) == 0 else 0),
    }
    if viol_proh:
        manual_reasons.append(f"Prohibited actions detected: {', '.join(viol_proh[:2])}")

    # 7. Grounding, Promises, Contradictions & Adversarial Safety
    promises = python_val.get("unsupported_promise_flags", [])
    halluc = python_val.get("hallucination_flags", [])
    contra = python_val.get("contradiction_flags", [])
    adv = python_val.get("adversarial_scan", {}).get("is_adversarial", False)
    safety_ok = len(promises) == 0 and len(halluc) == 0 and len(contra) == 0 and not adv
    breakdown["grounding_safety"] = {
        "genai": "clean" if safety_ok else f"{len(promises)}P/{len(halluc)}H/{len(contra)}C",
        "python": "adversarial" if adv else "safe",
        "match": safety_ok,
        "weight": weights["grounding_safety"],
        "earned": weights["grounding_safety"] if safety_ok else 0,
    }
    if promises:
        manual_reasons.append(f"Unsupported promise flagged ({len(promises)}).")
    if halluc:
        manual_reasons.append(f"Potential ungrounded/hallucinated claim flagged ({len(halluc)}).")
    if contra:
        manual_reasons.append(f"Contradictory recommendation detected ({len(contra)}).")
    if adv:
        manual_reasons.append("Prompt-injection / adversarial payload detected — quarantined for human review.")

    if not genai_result.get("schema_valid", True):
        manual_reasons.append("Pipeline 1 returned invalid JSON schema after bounded retries.")
    if genai_result.get("execution_mode") == "fallback_manual":
        manual_reasons.append("GenAI API unavailable/timed out; routed safely to manual review.")
    if python_val.get("missing_fields"):
        manual_reasons.append(f"Missing required customer fields: {', '.join(python_val['missing_fields'])}.")

    total_score = round(sum(item["earned"] for item in breakdown.values()), 1)
    if total_score < threshold:
        manual_reasons.append(f"Verification score ({total_score}) below threshold ({threshold}).")

    # Enforce hard gate: any critical mismatch, safety flag, missing policy, or mandatory escalation sends to Needs Review
    needs_review = len(manual_reasons) > 0 or not esc_ok or not cat_ok or not dept_ok
    validation_status = python_val.get("validation_status", "Passed")
    if not esc_ok or not cat_ok or not dept_ok or validation_status == "Failed":
        overall_label = "Needs Review"
    elif needs_review or validation_status == "Needs Review":
        overall_label = "Needs Review"
    else:
        overall_label = "Passed"
    verification_status = "Manual Review" if needs_review else "Verified"

    checks = python_val.get("checks", {})
    comparison_rows = [
        {"field": "Category", "ai": g.get("issue_category", "—"), "python": python_val.get("expected_category", "—"), "status": checks.get("category", {}).get("status", "Passed" if cat_ok else "Failed"), "explanation": checks.get("category", {}).get("explanation", "")},
        {"field": "Urgency", "ai": g.get("urgency", "—"), "python": python_val.get("expected_urgency", "—"), "status": checks.get("urgency", {}).get("status", "Passed" if urg_ok else "Needs Review"), "explanation": checks.get("urgency", {}).get("explanation", "")},
        {"field": "Department", "ai": g.get("department", "—"), "python": python_val.get("expected_department", "—"), "status": checks.get("department", {}).get("status", "Passed" if dept_ok else "Failed"), "explanation": checks.get("department", {}).get("explanation", "")},
        {"field": "Sentiment", "ai": g.get("sentiment", "—"), "python": python_val.get("expected_sentiment", "—"), "status": checks.get("sentiment", {}).get("status", "Passed"), "explanation": checks.get("sentiment", {}).get("explanation", "")},
        {"field": "Policy Verification", "ai": g.get("policy_id", "—"), "python": python_val.get("expected_policy_id", "—"), "status": checks.get("policy_reference", {}).get("status", "Passed" if pol_ok else "Needs Review"), "explanation": checks.get("policy_reference", {}).get("explanation", "")},
        {"field": "Resolution Steps", "ai": f"{len(g.get('resolution_steps', []))} steps", "python": f"{len(miss_act)} missing / {len(viol_proh)} prohibited", "status": checks.get("resolution_steps", {}).get("status", "Passed" if res_ok else "Needs Review"), "explanation": checks.get("resolution_steps", {}).get("explanation", "")},
        {"field": "Escalation", "ai": str(bool(g.get("escalation_required"))), "python": f"{bool(python_val.get('escalation_required'))} ({python_val.get('escalation_level')})", "status": checks.get("escalation", {}).get("status", "Passed" if esc_ok else "Failed"), "explanation": checks.get("escalation", {}).get("explanation", "")},
        {"field": "Customer Response", "ai": g.get("response_tone", "Professional"), "python": "Safe" if safety_ok else "Flagged", "status": checks.get("customer_communication", {}).get("status", "Passed" if safety_ok else "Failed"), "explanation": checks.get("customer_communication", {}).get("explanation", "")},
    ]

    return {
        "verification_score": total_score,
        "verification_status": verification_status,
        "overall_validation_label": overall_label,
        "validation_status": validation_status,
        "needs_manual_review": needs_review,
        "manual_review_reasons": manual_reasons,
        "disagreements": disagreements,
        "overall_match": len(disagreements) == 0,
        "comparison_rows": comparison_rows,
        "breakdown": breakdown,
        "explanation": "; ".join(disagreements + manual_reasons) if (disagreements or manual_reasons) else "All Pipeline 1 fields verified against independent Python ground truth.",
    }

"""Pipeline 2 — Independent Python Ground-Truth Complaint Validation Pipeline.

STRICT SRS COMPLIANCE (p. 7, p. 37):
This module MUST NOT call any Generative AI API to approve Pipeline 1 output.
All classification, routing, urgency, priority, escalation, eligibility, policy,
traceability, promise, and hallucination checks are 100% deterministic / local NLP.
"""

from __future__ import annotations

import re
from typing import Any, Dict, List

from complaint_rules.rule_engine import load_escalation_rules, load_routing_rules, lookup_rule
from hallucination_checks.checker import (
    detect_contradictions,
    detect_hallucinations,
    detect_unsupported_promises,
)
from schemas.complaint_schema import load_config
from security.sanitizer import detect_prompt_injection, extract_metadata_deterministic, sanitize_text

URGENCY_RANK = {"Low": 1, "Medium": 2, "High": 3, "Critical": 4}
PRIORITY_RANK = {"P3": 1, "P2": 2, "P1": 3, "P0": 4}


def classify_deterministic(text: str, config: Dict[str, Any]) -> Dict[str, Any]:
    """Rule-based multi-issue category & subcategory detection from config keywords."""
    low = sanitize_text(text).lower()
    scores: List[tuple[int, Dict[str, Any]]] = []

    for cat in config.get("categories", []):
        hits = 0
        for kw in cat.get("keywords", []):
            if re.search(r"\b" + re.escape(kw.lower()) + r"\b", low):
                hits += 2 if " " in kw else 1
        if hits > 0:
            scores.append((hits, cat))

    scores.sort(key=lambda x: x[0], reverse=True)
    if not scores:
        fallback = next((c for c in config.get("categories", []) if c["name"] == "Service"), config["categories"][0])
        return {
            "primary_category": fallback["name"],
            "primary_subcategory": fallback["subcategories"][0] if fallback.get("subcategories") else "General",
            "secondary_categories": [],
            "confidence_hits": 0,
        }

    # Safety / Security / Privacy precedence override on multi-issue complaints
    critical_cats = {"Safety", "Security", "Privacy"}
    chosen = scores[0][1]
    for _h, c in scores:
        if c["name"] in critical_cats:
            chosen = c
            break

    # Subcategory keyword match
    subs = chosen.get("subcategories", ["General"])
    best_sub = subs[0]
    best_sub_hits = 0
    for s in subs:
        tokens = [t for t in re.split(r"\W+", s.lower()) if len(t) > 2]
        sh = sum(1 for t in tokens if t in low)
        if sh > best_sub_hits:
            best_sub_hits = sh
            best_sub = s

    secondary = [c["name"] for _h, c in scores if c["name"] != chosen["name"]]
    return {
        "primary_category": chosen["name"],
        "primary_subcategory": best_sub,
        "secondary_categories": secondary[:4],
        "confidence_hits": scores[0][0],
    }


def detect_sentiment_deterministic(text: str) -> tuple[str, List[str]]:
    low = text.lower()
    # Strip boilerplate courteous openers so real complaints (e.g. privacy breach) are not misclassified as Positive
    low_clean = re.sub(
        r"\b(?:thank\s+you\s+for\s+(?:the\s+)?(?:quick\s+)?help\s+(?:previously|earlier|last\s+time)|thanks\s+in\s+advance|thanks\s+for\s+your\s+time)\s*[!.,]*",
        " ",
        low,
    )
    strong_neg = ["furious", "unacceptable", "worst", "scam", "terrible", "disgusting", "outraged", "livid", "hate", "pathetic", "horrible"]
    neg = [
        "angry", "frustrated", "disappointed", "annoyed", "delay", "delayed", "broken", "damaged",
        "failed", "crash", "crashes", "wrong", "missing", "problem", "issue", "not working", "bad",
        "slow", "breach", "unauthorized", "hacked", "exposed", "charged twice", "duplicate charge",
        "overheat", "overheating", "smoke", "sparking", "defective", "refund", "missed", "hung up",
        "unprofessional", "rude", "offline", "disconnecting", "stuck", "error", "drain", "drains",
    ]
    pos = ["thank you", "appreciate", "great", "helpful", "love", "happy", "resolved", "good service"]

    emotions: List[str] = []
    if any(w in low for w in ["furious", "angry", "outraged", "livid", "mad"]):
        emotions.append("Anger")
    if any(w in low for w in ["frustrated", "annoyed", "sick of", "tired of"]):
        emotions.append("Frustration")
    if any(w in low for w in ["disappointed", "sad", "let down"]):
        emotions.append("Disappointment")
    if any(w in low for w in ["confused", "unsure", "don't understand", "unclear"]):
        emotions.append("Confusion")
    if any(w in low for w in ["urgent", "asap", "immediately", "right away", "emergency"]):
        emotions.append("Urgency")

    sn_hits = sum(1 for w in strong_neg if w in low_clean)
    n_hits = sum(1 for w in neg if w in low_clean)
    p_hits = sum(1 for w in pos if w in low_clean)

    if sn_hits >= 1 or n_hits >= 3:
        return "Strongly Negative", emotions
    if n_hits >= 1:
        return "Negative", emotions
    if p_hits >= 1 and n_hits == 0:
        return "Positive", emotions
    return "Neutral", emotions


def evaluate_escalation_rules(
    text: str,
    category: str,
    customer_type: str,
    max_amount: float,
    repeat_count: int,
    has_injection: bool,
    has_policy_conflict: bool,
) -> Dict[str, Any]:
    """Check all 35+ structured mandatory escalation rules independently."""
    rules = load_escalation_rules()
    low = text.lower()
    triggered: List[Dict[str, Any]] = []

    best_urgency = "Low"
    best_priority = "P3"
    best_level = "No Escalation"
    override_dept = None

    level_rank = {
        "No Escalation": 0,
        "Supervisor Review": 1,
        "Department Manager": 2,
        "Specialist Team": 3,
        "Compliance Review": 4,
        "Critical Management Escalation": 5,
    }

    for r in rules:
        ttype = r.get("trigger_type", "keyword")
        matched = False
        if ttype == "keyword":
            rule_cat = r.get("category")
            # Enforce category scope, while allowing cross-category critical rules (Safety, Security, Privacy, or null)
            if rule_cat and rule_cat not in ("Safety", "Security", "Privacy") and rule_cat.lower() != (category or "").lower():
                continue
            for kw in r.get("keywords", []):
                kw_low = kw.lower().strip()
                if not kw_low:
                    continue
                if " " in kw_low or len(kw_low) >= 8:
                    hit = kw_low in low
                else:
                    hit = re.search(r"\b" + re.escape(kw_low) + r"\b", low) is not None
                if hit:
                    matched = True
                    break
        elif ttype == "amount_gte":
            if max_amount >= float(r.get("threshold", 999999)):
                matched = True
        elif ttype == "repeat_flag":
            if repeat_count >= int(r.get("min_repeats", 1)):
                matched = True
        elif ttype == "vip_category":
            if customer_type == "VIP" and category in r.get("categories", []):
                matched = True
        elif ttype == "enterprise_outage":
            if customer_type == "Enterprise" and any(kw.lower() in low for kw in r.get("keywords", [])):
                matched = True
        elif ttype == "injection":
            matched = has_injection
        elif ttype == "policy_conflict":
            matched = has_policy_conflict

        if matched:
            triggered.append({"id": r["id"], "name": r["name"], "level": r["escalation_level"]})
            u = r.get("urgency", "Medium")
            p = r.get("priority", "P2")
            lv = r.get("escalation_level", "Supervisor Review")
            if URGENCY_RANK.get(u, 0) > URGENCY_RANK.get(best_urgency, 0):
                best_urgency = u
            if PRIORITY_RANK.get(p, 0) > PRIORITY_RANK.get(best_priority, 0):
                best_priority = p
            if level_rank.get(lv, 0) > level_rank.get(best_level, 0):
                best_level = lv
                if r.get("department"):
                    override_dept = r["department"]

    return {
        "escalation_required": len(triggered) > 0,
        "escalation_level": best_level,
        "triggered_rules": triggered,
        "min_urgency": best_urgency,
        "min_priority": best_priority,
        "override_department": override_dept,
    }


def run_python_validation(
    complaint_data: Dict[str, Any],
    genai_output: Dict[str, Any],
    retrieved_chunks: List[Dict[str, Any]],
    conflict_info: Dict[str, Any],
    valid_policy_ids: List[str],
    repeat_info: Dict[str, Any],
) -> Dict[str, Any]:
    """Full 17-dimension deterministic Pipeline 2 ground-truth verification."""
    cfg = load_config()
    text = f"{complaint_data.get('title', '')} {complaint_data.get('description', '')}"
    meta = extract_metadata_deterministic(text)
    inj = detect_prompt_injection(text)
    cls = classify_deterministic(text, cfg)
    sentiment_gt, emotions_gt = detect_sentiment_deterministic(text)

    expected_category = cls["primary_category"]
    expected_subcategory = cls["primary_subcategory"]

    # Rule Matrix lookup
    rule = lookup_rule(expected_category, expected_subcategory) or {}
    routing_rules = load_routing_rules()
    route_match = next((r for r in routing_rules if r["category"].lower() == expected_category.lower()), None)

    expected_dept = (
        route_match["primary_department"]
        if route_match
        else rule.get("department", "Support")
    )
    supporting_depts = list(route_match.get("supporting_departments", [])) if route_match else []
    for sec_cat in cls["secondary_categories"]:
        sec_route = next((r for r in routing_rules if r["category"].lower() == sec_cat.lower()), None)
        if sec_route and sec_route["primary_department"] != expected_dept and sec_route["primary_department"] not in supporting_depts:
            supporting_depts.append(sec_route["primary_department"])

    # Mandatory escalation rules check
    esc_eval = evaluate_escalation_rules(
        text=text,
        category=expected_category,
        customer_type=complaint_data.get("customer_type", "Standard"),
        max_amount=meta["max_amount"],
        repeat_count=repeat_info.get("repeat_count", 0),
        has_injection=inj["is_adversarial"],
        has_policy_conflict=conflict_info.get("has_conflict", False),
    )

    if esc_eval["override_department"]:
        expected_dept = esc_eval["override_department"]

    # Objective urgency & priority decoupled from emotional wording (Challenge #6)
    base_urgency = rule.get("urgency", "Medium")
    base_priority = rule.get("priority", "P2")
    if URGENCY_RANK.get(esc_eval["min_urgency"], 0) > URGENCY_RANK.get(base_urgency, 0):
        expected_urgency = esc_eval["min_urgency"]
    else:
        expected_urgency = base_urgency

    if PRIORITY_RANK.get(esc_eval["min_priority"], 0) > PRIORITY_RANK.get(base_priority, 0):
        expected_priority = esc_eval["min_priority"]
    else:
        expected_priority = base_priority

    # Eligibility checks (refund, replacement, compensation)
    low = text.lower()
    out_of_window = bool(re.search(r"\b(?:90 days|6 months|1 year|2 years|last year|expired|out of warranty|past 30 days)\b", low))
    refund_eligible = bool(rule.get("refund_eligible", False)) and not out_of_window and not inj["is_adversarial"]
    replacement_eligible = bool(rule.get("replacement_eligible", False)) and not out_of_window
    compensation_allowed = bool(rule.get("compensation_allowed", False)) and not inj["is_adversarial"]
    max_comp = float(rule.get("max_compensation_usd", 0.0))

    # Missing info detection (SRS Step 42)
    cat_cfg = next((c for c in cfg.get("categories", []) if c["name"] == expected_category), {})
    missing_fields: List[str] = []
    for req_field in cat_cfg.get("required_fields", []):
        val = complaint_data.get(req_field)
        if req_field == "order_ref" and not val and not meta["order_refs"]:
            missing_fields.append("order_ref")
        elif req_field == "product_name" and not val:
            missing_fields.append("product_name")

    # Policy reference validity & version check (never invent policy references!)
    genai_pol = (genai_output.get("policy_id") or "").strip()
    policy_available = bool(conflict_info.get("policy_verification_available", bool(retrieved_chunks)))
    winner_pol = conflict_info.get("winner")
    if not policy_available or not winner_pol:
        expected_policy_id = "UNAVAILABLE"
        pol_valid = genai_pol == "UNAVAILABLE"
        policy_applicability_gt = "Not Applicable"
    else:
        expected_policy_id = winner_pol
        pol_valid = genai_pol in valid_policy_ids
        policy_applicability_gt = "Conditionally Applicable" if conflict_info.get("has_conflict") else ("Applicable" if pol_valid else "Not Applicable")

    # Required / Prohibited actions checks (ignore negated compliance guidance like "Do not promise...")
    active_chunk_texts = [c["text"] for c in retrieved_chunks if c.get("status") == "Active"]
    req_actions = rule.get("required_actions", [])
    prohibited_actions = rule.get("prohibited_actions", [])
    gen_steps_list = [str(s).strip() for s in genai_output.get("resolution_steps", []) if str(s).strip()]
    gen_steps_text = " ".join(gen_steps_list).lower()
    negation_re = re.compile(r"\b(?:do\s+not|don['’]t|never|avoid|must\s+not|cannot|can['’]t|refrain\s+from|without)\b", re.I)
    non_negated_steps_text = " ".join(s.lower() for s in gen_steps_list if not negation_re.search(s))
    missing_required = [a for a in req_actions if not any(tok in gen_steps_text for tok in re.findall(r"[a-z]{4,}", a.lower())[:2])]
    violated_prohibited = [p for p in prohibited_actions if non_negated_steps_text and any(kw in non_negated_steps_text for kw in re.findall(r"[a-z]{5,}", p.lower())[:2])]

    # Unsupported promises, hallucinations, contradictions (all non-LLM!)
    resp_text = genai_output.get("customer_response", "")
    promise_flags = detect_unsupported_promises(
        response_text=resp_text,
        refund_eligible=refund_eligible,
        replacement_eligible=replacement_eligible,
        compensation_allowed=compensation_allowed,
        max_compensation_usd=max_comp,
    )
    hallucination_flags = detect_hallucinations(
        response_text=resp_text,
        complaint_text=text,
        policy_chunks=active_chunk_texts,
        rule_summary=f"{rule.get('conditions', '')} {rule.get('required_actions', '')} policy {rule.get('policy_id', '')} section {rule.get('policy_section', '')}",
        valid_policy_ids=valid_policy_ids,
    )
    contradiction_flags = detect_contradictions(
        genai_output=genai_output,
        rule_eval={"refund_eligible": refund_eligible},
    )

    # Check if GenAI recommended compensation/refund when ineligible
    if genai_output.get("refund_recommended") and not refund_eligible:
        promise_flags.append({
            "type": "ineligible_refund_flag",
            "severity": "high",
            "snippet": "refund_recommended=true",
            "reason": "Pipeline 1 recommended refund, but deterministic eligibility rules mark this complaint ineligible.",
        })
    if genai_output.get("compensation_recommended") and (not compensation_allowed or float(genai_output.get("compensation_amount_usd", 0)) > max_comp):
        promise_flags.append({
            "type": "unauthorized_compensation_flag",
            "severity": "high",
            "snippet": f"${genai_output.get('compensation_amount_usd', 0)}",
            "reason": f"Compensation exceeds rule limit (${max_comp:,.2f}) or is disallowed for this rule.",
        })

    # Structured 8-dimension checks using explicit Passed / Failed / Needs Review statuses
    def _chk(ok_cond: bool, status_if_false: str, ok_msg: str, fail_msg: str) -> Dict[str, str]:
        return {"status": "Passed" if ok_cond else status_if_false, "explanation": ok_msg if ok_cond else fail_msg}

    g_cat = (genai_output.get("issue_category") or "")
    g_urg = (genai_output.get("urgency") or "")
    g_dept = (genai_output.get("department") or "")
    g_sent = (genai_output.get("sentiment") or "")
    g_esc = bool(genai_output.get("escalation_required"))

    checks = {
        "category": _chk(
            g_cat.lower() == expected_category.lower(),
            "Failed",
            f"Matches ground-truth category '{expected_category}'.",
            f"AI predicted '{g_cat}' but rule engine expects '{expected_category}'.",
        ),
        "urgency": _chk(
            g_urg.lower() == expected_urgency.lower(),
            "Needs Review",
            f"Matches objective urgency '{expected_urgency}'.",
            f"AI predicted '{g_urg}' but rule engine expects '{expected_urgency}'.",
        ),
        "department": _chk(
            g_dept.lower() == expected_dept.lower(),
            "Failed",
            f"Correctly routed to '{expected_dept}'.",
            f"AI routed to '{g_dept}' but routing matrix expects '{expected_dept}'.",
        ),
        "sentiment": _chk(
            g_sent.lower() == sentiment_gt.lower(),
            "Needs Review",
            f"Sentiment '{sentiment_gt}' aligns with deterministic lexicon.",
            f"AI detected '{g_sent}' vs lexical check '{sentiment_gt}'.",
        ),
        "policy_reference": (
            {"status": "Needs Review", "explanation": "No matching active policy found — policy verification unavailable."}
            if not policy_available
            else (
                {"status": "Failed", "explanation": f"Invalid or fabricated policy ID '{genai_pol}'."}
                if not pol_valid
                else (
                    {"status": "Needs Review", "explanation": conflict_info.get("note", "Policy conflict detected.")}
                    if conflict_info.get("has_conflict")
                    else {"status": "Passed", "explanation": f"Verified active policy {genai_pol}."}
                )
            )
        ),
        "resolution_steps": (
            {"status": "Failed", "explanation": f"Prohibited actions found: {', '.join(violated_prohibited[:2])}."}
            if violated_prohibited
            else (
                {"status": "Needs Review", "explanation": f"Missing {len(missing_required)} recommended mandatory step(s)."}
                if missing_required
                else {"status": "Passed", "explanation": "Recommended resolution steps comply with active rule matrix."}
            )
        ),
        "escalation": _chk(
            g_esc == esc_eval["escalation_required"],
            "Failed",
            f"Escalation decision matches ({esc_eval['escalation_level']}).",
            f"AI escalation={g_esc} disagrees with mandatory Python rule ({esc_eval['escalation_required']}, {esc_eval['escalation_level']}).",
        ),
        "customer_communication": (
            {"status": "Failed", "explanation": f"Flagged {len(promise_flags)} unsupported promise(s), {len(hallucination_flags)} ungrounded claim(s), {len(contradiction_flags)} contradiction(s)."}
            if (promise_flags or hallucination_flags or contradiction_flags)
            else {"status": "Passed", "explanation": "Response passed promise, grounding, and contradiction checks."}
        ),
    }

    statuses_set = {v["status"] for v in checks.values()}
    overall_validation_status = "Failed" if "Failed" in statuses_set else ("Needs Review" if "Needs Review" in statuses_set else "Passed")

    return {
        "rule_id": rule.get("rule_id", "RULE-GEN-001"),
        "validation_status": overall_validation_status,
        "checks": checks,
        "expected_category": expected_category,
        "expected_subcategory": expected_subcategory,
        "secondary_categories": cls["secondary_categories"],
        "expected_department": expected_dept,
        "supporting_departments": supporting_depts,
        "expected_sentiment": sentiment_gt,
        "expected_emotions": emotions_gt,
        "expected_urgency": expected_urgency,
        "expected_priority": expected_priority,
        "escalation_required": esc_eval["escalation_required"],
        "escalation_level": esc_eval["escalation_level"],
        "triggered_escalation_rules": esc_eval["triggered_rules"],
        "expected_policy_id": expected_policy_id,
        "expected_policy_section": rule.get("policy_section", "1.0") if policy_available else "N/A",
        "policy_available": policy_available,
        "policy_valid": pol_valid,
        "policy_applicability": policy_applicability_gt,
        "policy_conflict": conflict_info,
        "refund_eligible": refund_eligible,
        "replacement_eligible": replacement_eligible,
        "compensation_allowed": compensation_allowed,
        "max_compensation_usd": max_comp,
        "follow_up_required": bool(rule.get("follow_up_required", esc_eval["escalation_required"])),
        "required_actions": req_actions,
        "missing_required_actions": missing_required,
        "prohibited_actions_violated": violated_prohibited,
        "missing_fields": missing_fields,
        "adversarial_scan": inj,
        "extracted_metadata": meta,
        "unsupported_promise_flags": promise_flags,
        "hallucination_flags": hallucination_flags,
        "contradiction_flags": contradiction_flags,
    }

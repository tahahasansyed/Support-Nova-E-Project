"""End-to-end complaint processing orchestrator uniting both pipelines, comparison engine, SLA & audit."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from sqlalchemy.orm import Session

from comparison_engine.comparator import compare_pipelines
from complaint_processing.processor import (
    compute_sla_deadlines,
    detect_duplicate_or_repeat,
    validate_complaint_intake,
)
from database.models import AnalysisRun, AuditLog, Complaint, EscalationRecord, Notification, PolicyDocument, SLAEvent
from genai_pipeline.pipeline import run_genai_pipeline
from knowledge_base.engine import detect_policy_conflicts, retrieve_relevant_chunks
from python_validation.validator import classify_deterministic, run_python_validation
from schemas.complaint_schema import load_config
from security.sanitizer import sanitize_text


def generate_next_complaint_id(db: Session) -> str:
    last = db.query(Complaint).order_by(Complaint.id.desc()).first()
    next_num = (last.id + 1001) if last else 1001
    # Ensure uniqueness
    while db.query(Complaint).filter(Complaint.complaint_id == f"CMP-{next_num}").first():
        next_num += 1
    return f"CMP-{next_num}"


def process_and_store_complaint(
    db: Session,
    payload: Dict[str, Any],
    actor_name: str = "System",
    actor_role: str = "admin",
    response_tone: str = "Professional",
    created_at_override: Optional[datetime] = None,
    skip_external_llm: bool = False,
) -> Dict[str, Any]:
    """Full SRS processing pipeline: validate -> sanitize -> dedup -> retrieve -> P1 -> P2 -> compare -> persist."""
    ok, val_errors = validate_complaint_intake(
        title=payload.get("title", ""),
        description=payload.get("description", ""),
        customer_name=payload.get("customer_name", ""),
        order_ref=payload.get("order_ref", ""),
        attachment_names=[a.get("name", "") for a in payload.get("attachments_meta", [])],
    )
    if not ok:
        return {"ok": False, "errors": val_errors}

    comp_id = payload.get("complaint_id") or generate_next_complaint_id(db)
    clean_title = sanitize_text(payload["title"])
    clean_desc = sanitize_text(payload["description"])
    full_text = f"{clean_title} {clean_desc}"

    # Dedup & paraphrased repeat detection
    repeat_info = detect_duplicate_or_repeat(
        db,
        text=full_text,
        customer_name=payload.get("customer_name", ""),
        customer_email=payload.get("customer_email", ""),
    )

    # Two-pass category-aware KB retrieval (fixes safety/billing/delivery policy matching!)
    cfg = load_config()
    pre_cls = classify_deterministic(full_text, cfg)
    hint_cat = pre_cls["primary_category"]
    retrieved_active = retrieve_relevant_chunks(db, query_text=full_text, category=hint_cat, top_k=4, include_inactive=False, enforce_min_relevance=True)
    retrieved_all = retrieve_relevant_chunks(db, query_text=full_text, category=hint_cat, top_k=5, include_inactive=True, enforce_min_relevance=True)
    conflict_info = detect_policy_conflicts(retrieved_all)

    active_policy_ids = [
        d.document_id for d in db.query(PolicyDocument.document_id).filter(PolicyDocument.status == "Active").all()
    ]

    p_input = {
        **payload,
        "complaint_id": comp_id,
        "title": clean_title,
        "description": clean_desc,
    }

    # Pipeline 1 (GenAI or transparent local mode during batch seeding if skip_external_llm=True)
    if skip_external_llm:
        import os
        saved_keys = {k: os.environ.pop(k, None) for k in ("GROK_API_KEY", "XAI_API_KEY", "GROQ_API_KEY", "GEMINI_API_KEY")}
        try:
            p1_res = run_genai_pipeline(
                p_input,
                retrieved_chunks=retrieved_active,
                conflict_info=conflict_info,
                valid_policy_ids=active_policy_ids,
                repeat_info=repeat_info,
                response_tone=response_tone,
            )
        finally:
            for k, v in saved_keys.items():
                if v:
                    os.environ[k] = v
    else:
        p1_res = run_genai_pipeline(
            p_input,
            retrieved_chunks=retrieved_active,
            conflict_info=conflict_info,
            valid_policy_ids=active_policy_ids,
            repeat_info=repeat_info,
            response_tone=response_tone,
        )

    # Pipeline 2 — Independent Python Ground-Truth Validator (ZERO GenAI calls!)
    p2_res = run_python_validation(
        complaint_data=p_input,
        genai_output=p1_res["output"],
        retrieved_chunks=retrieved_all,
        conflict_info=conflict_info,
        valid_policy_ids=active_policy_ids,
        repeat_info=repeat_info,
    )

    # Comparison Engine
    cmp_res = compare_pipelines(p1_res, p2_res)

    g = p1_res["output"]
    # Ground-truth safety gate: always honor higher escalation/priority from Pipeline 2
    prio_rank = {"P3": 1, "P2": 2, "P1": 3, "P0": 4}
    urg_rank = {"Low": 1, "Medium": 2, "High": 3, "Critical": 4}

    eff_priority = p2_res["expected_priority"] if prio_rank.get(p2_res["expected_priority"], 0) > prio_rank.get(g.get("priority", "P2"), 0) else g.get("priority", "P2")
    eff_urgency = p2_res["expected_urgency"] if urg_rank.get(p2_res["expected_urgency"], 0) > urg_rank.get(g.get("urgency", "Medium"), 0) else g.get("urgency", "Medium")
    eff_escalation = bool(g.get("escalation_required")) or bool(p2_res.get("escalation_required"))
    eff_esc_level = p2_res["escalation_level"] if p2_res.get("escalation_required") else g.get("escalation_level", "No Escalation")
    eff_dept = p2_res["expected_department"] if not cmp_res["breakdown"]["department_match"]["match"] else g.get("department", "Support")
    eff_cat = p2_res["expected_category"] if not cmp_res["breakdown"]["category_match"]["match"] else g.get("issue_category", "Service")

    created_ts = created_at_override or datetime.now(timezone.utc)
    sla = compute_sla_deadlines(eff_priority, created_ts)
    initial_status = "Escalated" if eff_escalation else (
        "Awaiting Customer" if p2_res.get("missing_fields") else (
            "In Progress" if cmp_res["needs_manual_review"] else "Analyzed"
        )
    )
    if payload.get("status_override"):
        initial_status = payload["status_override"]

    winner_chunk = retrieved_active[0] if retrieved_active else None
    follow_up_due = (created_ts + timedelta(hours=24)) if (g.get("follow_up_required") or p2_res.get("follow_up_required")) else None
    resolved_ts = payload.get("resolved_at")

    complaint = Complaint(
        complaint_id=comp_id,
        title=clean_title,
        description=clean_desc,
        sanitized_description=clean_desc,
        customer_user_id=payload.get("customer_user_id"),
        customer_name=payload["customer_name"].strip(),
        customer_email=payload.get("customer_email", "").strip() or None,
        customer_type=payload.get("customer_type", "Standard"),
        product_name=payload.get("product_name", "").strip() or None,
        order_ref=payload.get("order_ref", "").strip() or None,
        channel=payload.get("channel", "Web Form"),
        preferred_contact=payload.get("preferred_contact", "Email"),
        previous_complaint_ref=payload.get("previous_complaint_ref", "").strip() or repeat_info.get("related_complaint_id"),
        requested_resolution=payload.get("requested_resolution", "").strip() or None,
        attachments_meta=payload.get("attachments_meta", []),
        primary_issue=g.get("primary_issue", f"{eff_cat}: {p2_res['expected_subcategory']}"),
        secondary_issues=list(dict.fromkeys((g.get("secondary_issues") or []) + (p2_res.get("secondary_categories") or []))),
        category=eff_cat,
        subcategory=p2_res["expected_subcategory"],
        sentiment=g.get("sentiment", p2_res["expected_sentiment"]),
        emotion_indicators=g.get("emotion_indicators", p2_res["expected_emotions"]),
        urgency=eff_urgency,
        priority=eff_priority,
        department=eff_dept,
        supporting_departments=list(dict.fromkeys((g.get("supporting_departments") or []) + (p2_res.get("supporting_departments") or []))),
        status=initial_status,
        escalation_required=eff_escalation,
        escalation_level=eff_esc_level,
        escalation_reason=g.get("escalation_reason") or "; ".join(r["name"] for r in p2_res.get("triggered_escalation_rules", [])),
        verification_status=cmp_res["verification_status"],
        verification_score=cmp_res["verification_score"],
        needs_manual_review=cmp_res["needs_manual_review"],
        manual_review_reasons=cmp_res["manual_review_reasons"],
        is_duplicate=repeat_info["is_duplicate"],
        is_repeat=repeat_info["is_repeat"],
        related_complaint_id=repeat_info.get("related_complaint_id"),
        is_adversarial=p2_res["adversarial_scan"]["is_adversarial"],
        adversarial_flags=p2_res["adversarial_scan"]["flags"],
        has_missing_info=len(p2_res.get("missing_fields", [])) > 0,
        missing_fields=p2_res.get("missing_fields", []),
        archetype=payload.get("archetype", "live"),
        dataset_split=payload.get("dataset_split", "live"),
        policy_id=p2_res["expected_policy_id"],
        policy_section=p2_res["expected_policy_section"],
        policy_version=(winner_chunk["version"] if winner_chunk else g.get("policy_version", "1.0")),
        chunk_id=(winner_chunk["chunk_id"] if winner_chunk else None),
        customer_response=g.get("customer_response", ""),
        follow_up_required=bool(g.get("follow_up_required") or p2_res.get("follow_up_required")),
        follow_up_due_at=follow_up_due,
        follow_up_message=g.get("follow_up_communication", ""),
        complaint_summary=g.get("complaint_summary", ""),
        resolution_steps=g.get("resolution_steps", p2_res.get("required_actions", [])),
        escalation_notes=g.get("escalation_notes", {}),
        agent_guidance=g.get("agent_guidance", []),
        clarification_questions=g.get("clarification_questions", []),
        expected_category=payload.get("expected_category"),
        expected_department=payload.get("expected_department"),
        expected_urgency=payload.get("expected_urgency"),
        expected_escalation=payload.get("expected_escalation"),
        sla_due_at=sla["resolution_due_at"],
        sla_first_response_due_at=sla["first_response_due_at"],
        sla_at_risk=(eff_priority in ("P0", "P1") and initial_status not in ("Resolved", "Closed")),
        resolved_at=resolved_ts,
        created_at=created_ts,
        updated_at=resolved_ts or created_ts,
    )
    db.add(complaint)
    db.flush()

    # Attach retrieved excerpts into python_validation_json for complete source traceability
    p2_res["retrieved_policy_chunks"] = [
        {
            "chunk_id": ch["chunk_id"],
            "document_id": ch["document_id"],
            "title": ch["title"],
            "version": ch["version"],
            "section": ch["section"],
            "page_number": ch["page_number"],
            "status": ch["status"],
            "excerpt": ch.get("excerpt", ch["text"][:280]),
            "score": ch["score"],
        }
        for ch in retrieved_active[:3]
    ]

    run = AnalysisRun(
        complaint_pk=complaint.id,
        complaint_id=comp_id,
        prompt_version=p1_res["prompt_version"],
        genai_provider=p1_res["genai_provider"],
        model_name=p1_res["model_name"],
        execution_mode=p1_res["execution_mode"],
        policy_version=complaint.policy_version,
        retry_count=p1_res["retry_count"],
        latency_ms=p1_res["latency_ms"],
        schema_valid=p1_res["schema_valid"],
        schema_errors=p1_res["schema_errors"],
        genai_output_json=p1_res["output"],
        python_validation_json=p2_res,
        comparison_json=cmp_res,
        hallucination_flags=p2_res["hallucination_flags"],
        unsupported_promise_flags=p2_res["unsupported_promise_flags"],
        contradiction_flags=p2_res["contradiction_flags"],
        verification_score=cmp_res["verification_score"],
        verification_status=cmp_res["verification_status"],
        created_at=created_ts,
    )
    db.add(run)

    db.add(AuditLog(
        complaint_pk=complaint.id,
        complaint_id=comp_id,
        actor_name=actor_name,
        actor_role=actor_role,
        action="submitted_and_analyzed",
        original_value={"genai_category": g.get("issue_category"), "genai_department": g.get("department"), "genai_escalation": g.get("escalation_required")},
        new_value={"effective_category": eff_cat, "effective_department": eff_dept, "verification_status": cmp_res["verification_status"], "score": cmp_res["verification_score"]},
        comment=f"Processed via {p1_res['execution_mode']} ({p1_res['prompt_version']}) and validated by Python Pipeline 2.",
        created_at=created_ts,
    ))

    db.add(SLAEvent(
        complaint_pk=complaint.id,
        complaint_id=comp_id,
        event_type="risk_warning" if complaint.sla_at_risk else "created",
        due_at=sla["resolution_due_at"],
        triggered_at=created_ts,
        note=f"{eff_priority} SLA target set ({sla['resolution_hours']}h resolution window).",
    ))

    if eff_escalation:
        db.add(EscalationRecord(
            complaint_pk=complaint.id,
            complaint_id=comp_id,
            reason=complaint.escalation_reason or "Mandatory escalation rule triggered.",
            priority=eff_priority,
            escalation_level=eff_esc_level,
            department=eff_dept,
            responsible_agent="Unassigned",
            status="Open",
            created_at=created_ts,
        ))

    if not payload.get("suppress_notification"):
        if eff_escalation or complaint.is_adversarial:
            db.add(Notification(
                title=f"Urgent {eff_priority} Escalation: {comp_id}",
                message=f"{clean_title[:90]} ({eff_dept}) — {complaint.escalation_reason or 'Flagged for immediate review.'}",
                severity="urgent",
                link_url=f"/complaints/{comp_id}",
                target_role="staff",
                created_at=created_ts,
            ))
        elif cmp_res["needs_manual_review"]:
            db.add(Notification(
                title=f"Manual Review Needed: {comp_id}",
                message=f"Score {cmp_res['verification_score']}% — {cmp_res['manual_review_reasons'][0] if cmp_res['manual_review_reasons'] else 'Review required.'}",
                severity="warning",
                link_url=f"/complaints/{comp_id}",
                target_role="staff",
                created_at=created_ts,
            ))
        if payload.get("customer_user_id"):
            db.add(Notification(
                title=f"Complaint Received: {comp_id}",
                message=f"We received your request '{clean_title[:70]}' and assigned it for review.",
                severity="info",
                link_url=f"/complaints/{comp_id}",
                target_role="customer",
                target_user_id=int(payload["customer_user_id"]),
                created_at=created_ts,
            ))

    db.commit()
    db.refresh(complaint)
    return {
        "ok": True,
        "complaint": complaint,
        "analysis_run": run,
        "comparison": cmp_res,
    }

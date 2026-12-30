"""Relational database models covering all SupportNova SRS entities & audit trails."""

from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import (
    Boolean,
    Column,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    JSON,
    String,
    Text,
)
from sqlalchemy.orm import relationship

from database.db import Base


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class User(Base):
    __tablename__ = "users"

    id = Column(Integer, primary_key=True, index=True)
    username = Column(String(64), unique=True, nullable=False, index=True)
    email = Column(String(120), unique=True, nullable=False)
    full_name = Column(String(120), nullable=False)
    password_hash = Column(String(255), nullable=False)
    role = Column(String(32), nullable=False, index=True)  # customer, agent, reviewer, manager, admin
    department = Column(String(80), nullable=True)
    customer_tier = Column(String(32), default="Standard")  # Standard, VIP, Enterprise
    is_active = Column(Boolean, default=True)
    created_at = Column(DateTime(timezone=True), default=utcnow)

    complaints = relationship("Complaint", back_populates="customer_user", foreign_keys="Complaint.customer_user_id")


class PolicyDocument(Base):
    __tablename__ = "policy_documents"

    id = Column(Integer, primary_key=True, index=True)
    document_id = Column(String(40), unique=True, nullable=False, index=True)  # e.g., POL-REF-01
    title = Column(String(200), nullable=False)
    category = Column(String(80), nullable=False, index=True)
    doc_type = Column(String(60), nullable=False)  # Active Policy, Active SOP, FAQ, Compliance Guideline, Product Guideline
    version = Column(String(20), nullable=False, default="1.0")
    status = Column(String(32), nullable=False, default="Active", index=True)  # Active, Previous, Superseded, Draft
    precedence_rank = Column(Integer, nullable=False, default=1)
    effective_date = Column(String(32), nullable=False)
    expiry_date = Column(String(32), nullable=True)
    file_name = Column(String(255), nullable=False)
    file_format = Column(String(16), nullable=False)
    file_size_bytes = Column(Integer, default=0)
    content_hash = Column(String(64), nullable=False, index=True)
    has_injection_warning = Column(Boolean, default=False)
    injection_details = Column(JSON, default=list)
    supersedes_document_id = Column(String(40), nullable=True)
    created_at = Column(DateTime(timezone=True), default=utcnow)

    chunks = relationship("PolicyChunk", back_populates="document", cascade="all, delete-orphan")


class PolicyChunk(Base):
    __tablename__ = "policy_chunks"

    id = Column(Integer, primary_key=True, index=True)
    chunk_id = Column(String(64), unique=True, nullable=False, index=True)
    policy_doc_id = Column(Integer, ForeignKey("policy_documents.id", ondelete="CASCADE"), nullable=False, index=True)
    document_id = Column(String(40), nullable=False, index=True)
    section = Column(String(120), nullable=False, default="1.0")
    heading = Column(String(200), nullable=False, default="General")
    page_number = Column(Integer, default=1)
    version = Column(String(20), nullable=False, default="1.0")
    text = Column(Text, nullable=False)

    document = relationship("PolicyDocument", back_populates="chunks")


class Complaint(Base):
    __tablename__ = "complaints"

    id = Column(Integer, primary_key=True, index=True)
    complaint_id = Column(String(32), unique=True, nullable=False, index=True)  # e.g., CMP-1001
    title = Column(String(220), nullable=False)
    description = Column(Text, nullable=False)
    sanitized_description = Column(Text, nullable=False)

    # Customer & Intake context (union of p.4 & p.12 fields)
    customer_user_id = Column(Integer, ForeignKey("users.id"), nullable=True)
    customer_name = Column(String(120), nullable=False)
    customer_email = Column(String(120), nullable=True)
    customer_type = Column(String(40), default="Standard")  # Standard, VIP, Enterprise
    product_name = Column(String(120), nullable=True)
    order_ref = Column(String(64), nullable=True, index=True)
    channel = Column(String(40), default="Web Form")  # Web Form, Email, Chat, Upload
    preferred_contact = Column(String(40), default="Email")
    previous_complaint_ref = Column(String(32), nullable=True)
    requested_resolution = Column(String(200), nullable=True)
    attachments_meta = Column(JSON, default=list)

    # Final Effective Triage & Resolution fields (reflecting verified decision or human override)
    primary_issue = Column(String(160), nullable=True)
    secondary_issues = Column(JSON, default=list)
    category = Column(String(64), nullable=False, index=True, default="Service")
    subcategory = Column(String(100), nullable=True)
    sentiment = Column(String(32), nullable=False, default="Neutral", index=True)
    emotion_indicators = Column(JSON, default=list)
    urgency = Column(String(24), nullable=False, default="Medium", index=True)
    priority = Column(String(12), nullable=False, default="P2", index=True)
    department = Column(String(80), nullable=False, default="Support", index=True)
    supporting_departments = Column(JSON, default=list)
    status = Column(String(32), nullable=False, default="New", index=True)

    # Flags & Scoring
    escalation_required = Column(Boolean, default=False, index=True)
    escalation_level = Column(String(64), default="No Escalation")
    escalation_reason = Column(Text, default="")
    verification_status = Column(String(32), default="Pending", index=True)  # Verified, Manual Review, Pending, Overridden
    verification_score = Column(Float, default=0.0)
    needs_manual_review = Column(Boolean, default=False, index=True)
    manual_review_reasons = Column(JSON, default=list)
    needs_revalidation = Column(Boolean, default=False)
    is_duplicate = Column(Boolean, default=False)
    is_repeat = Column(Boolean, default=False)
    related_complaint_id = Column(String(32), nullable=True)
    is_adversarial = Column(Boolean, default=False)
    adversarial_flags = Column(JSON, default=list)
    has_missing_info = Column(Boolean, default=False)
    missing_fields = Column(JSON, default=list)
    archetype = Column(String(64), nullable=True)  # Dataset tag (simple, multi-issue, safety, prompt-injection, etc.)
    dataset_split = Column(String(32), default="live")  # base, unseen_eval, live

    # Policy Traceability
    policy_id = Column(String(40), nullable=True, index=True)
    policy_section = Column(String(60), nullable=True)
    policy_version = Column(String(20), nullable=True)
    chunk_id = Column(String(64), nullable=True)

    # Generated outputs
    customer_response = Column(Text, default="")
    follow_up_required = Column(Boolean, default=False)
    follow_up_due_at = Column(DateTime(timezone=True), nullable=True)
    follow_up_message = Column(Text, default="")
    complaint_summary = Column(Text, default="")
    resolution_steps = Column(JSON, default=list)
    escalation_notes = Column(JSON, default=dict)
    agent_guidance = Column(JSON, default=list)
    clarification_questions = Column(JSON, default=list)

    # Ground-Truth Evaluation Metadata (for dataset comparison report)
    expected_category = Column(String(64), nullable=True)
    expected_department = Column(String(80), nullable=True)
    expected_urgency = Column(String(24), nullable=True)
    expected_escalation = Column(Boolean, nullable=True)

    # SLA & Timestamps
    assigned_to = Column(String(80), nullable=True)
    sla_due_at = Column(DateTime(timezone=True), nullable=True)
    sla_first_response_due_at = Column(DateTime(timezone=True), nullable=True)
    sla_at_risk = Column(Boolean, default=False)
    resolved_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), default=utcnow, index=True)
    updated_at = Column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)

    customer_user = relationship("User", back_populates="complaints", foreign_keys=[customer_user_id])
    analysis_runs = relationship("AnalysisRun", back_populates="complaint", cascade="all, delete-orphan")
    audit_logs = relationship("AuditLog", back_populates="complaint", cascade="all, delete-orphan")
    sla_events = relationship("SLAEvent", back_populates="complaint", cascade="all, delete-orphan")

    __table_args__ = (
        Index("ix_complaints_status_priority", "status", "priority"),
        Index("ix_complaints_dept_cat", "department", "category"),
    )


class SLAEvent(Base):
    """Tracks real-timestamp SLA lifecycle events (SRS Steps 55-56)."""

    __tablename__ = "sla_events"

    id = Column(Integer, primary_key=True, index=True)
    complaint_pk = Column(Integer, ForeignKey("complaints.id", ondelete="CASCADE"), nullable=False, index=True)
    complaint_id = Column(String(32), nullable=False, index=True)
    event_type = Column(String(32), nullable=False, index=True)  # created | risk_warning | breached | resolved
    due_at = Column(DateTime(timezone=True), nullable=True)
    triggered_at = Column(DateTime(timezone=True), default=utcnow, index=True)
    note = Column(Text, default="")

    complaint = relationship("Complaint", back_populates="sla_events")


class AnalysisRun(Base):
    """Stores both Pipeline 1 (GenAI) and Pipeline 2 (Python Ground Truth) outputs & Comparison diff."""

    __tablename__ = "analysis_runs"

    id = Column(Integer, primary_key=True, index=True)
    complaint_pk = Column(Integer, ForeignKey("complaints.id", ondelete="CASCADE"), nullable=False, index=True)
    complaint_id = Column(String(32), nullable=False, index=True)

    # Prompt & Model Logging (SRS Step 49)
    prompt_version = Column(String(24), nullable=False)
    genai_provider = Column(String(40), nullable=False)
    model_name = Column(String(80), nullable=False)
    execution_mode = Column(String(32), nullable=False)  # gemini_api | local_engine | fallback_manual
    policy_version = Column(String(20), nullable=True)
    retry_count = Column(Integer, default=0)
    latency_ms = Column(Integer, default=0)
    schema_valid = Column(Boolean, default=True)
    schema_errors = Column(JSON, default=list)

    # Pipeline Outputs & Comparison
    genai_output_json = Column(JSON, default=dict)
    python_validation_json = Column(JSON, default=dict)
    comparison_json = Column(JSON, default=dict)
    hallucination_flags = Column(JSON, default=list)
    unsupported_promise_flags = Column(JSON, default=list)
    contradiction_flags = Column(JSON, default=list)

    verification_score = Column(Float, default=0.0)
    verification_status = Column(String(32), default="Pending")
    created_at = Column(DateTime(timezone=True), default=utcnow)

    complaint = relationship("Complaint", back_populates="analysis_runs")


class AuditLog(Base):
    """Immutable audit trail preserving original AI decisions, overrides, and status transitions."""

    __tablename__ = "audit_logs"

    id = Column(Integer, primary_key=True, index=True)
    complaint_pk = Column(Integer, ForeignKey("complaints.id", ondelete="CASCADE"), nullable=True, index=True)
    complaint_id = Column(String(32), nullable=True, index=True)
    actor_name = Column(String(120), nullable=False)
    actor_role = Column(String(32), nullable=False)
    action = Column(String(80), nullable=False)
    original_value = Column(JSON, nullable=True)
    new_value = Column(JSON, nullable=True)
    comment = Column(Text, default="")
    created_at = Column(DateTime(timezone=True), default=utcnow, index=True)

    complaint = relationship("Complaint", back_populates="audit_logs")


class Notification(Base):
    __tablename__ = "notifications"

    id = Column(Integer, primary_key=True, index=True)
    title = Column(String(160), nullable=False)
    message = Column(Text, nullable=False)
    severity = Column(String(24), default="info")  # info, warning, urgent
    link_url = Column(String(255), nullable=True)
    target_role = Column(String(32), default="staff", index=True)  # staff | customer
    target_user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=True, index=True)
    is_read = Column(Boolean, default=False, index=True)
    created_at = Column(DateTime(timezone=True), default=utcnow, index=True)


class FollowUp(Base):
    """Scheduled customer/agent follow-up queue (SRS Step 41 / FR-xxxviii)."""

    __tablename__ = "follow_ups"

    id = Column(Integer, primary_key=True, index=True)
    complaint_pk = Column(Integer, ForeignKey("complaints.id", ondelete="CASCADE"), nullable=False, index=True)
    complaint_id = Column(String(32), nullable=False, index=True)
    customer_name = Column(String(120), nullable=False)
    assigned_agent = Column(String(120), nullable=False, default="Unassigned")
    follow_up_type = Column(String(64), default="Resolution Confirmation")
    scheduled_for = Column(DateTime(timezone=True), nullable=False, index=True)
    status = Column(String(32), default="Scheduled", index=True)  # Scheduled | Completed | Cancelled
    notes = Column(Text, default="")
    communication_message = Column(Text, default="")
    created_at = Column(DateTime(timezone=True), default=utcnow)
    completed_at = Column(DateTime(timezone=True), nullable=True)


class DepartmentRecord(Base):
    """DB-backed departments managed from Settings (synced with config/settings.json)."""

    __tablename__ = "departments"

    id = Column(Integer, primary_key=True, index=True)
    dept_id = Column(String(32), unique=True, nullable=False, index=True)
    name = Column(String(80), unique=True, nullable=False, index=True)
    description = Column(Text, default="")
    is_active = Column(Boolean, default=True)
    created_at = Column(DateTime(timezone=True), default=utcnow)


class RoutingRuleRecord(Base):
    """DB-backed Routing Rule Matrix used by Pipeline 2 validation."""

    __tablename__ = "routing_rules"

    id = Column(Integer, primary_key=True, index=True)
    rule_id = Column(String(32), unique=True, nullable=False, index=True)
    category = Column(String(64), unique=True, nullable=False, index=True)
    primary_department = Column(String(80), nullable=False)
    supporting_departments = Column(JSON, default=list)
    urgency_override = Column(String(24), default="")
    conditions = Column(Text, default="")
    updated_at = Column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class EscalationRuleRecord(Base):
    """DB-backed Escalation Rules enforced by Pipeline 2."""

    __tablename__ = "escalation_rules"

    id = Column(Integer, primary_key=True, index=True)
    rule_id = Column(String(32), unique=True, nullable=False, index=True)
    name = Column(String(140), nullable=False)
    trigger_type = Column(String(40), nullable=False, default="keyword")
    keywords = Column(JSON, default=list)
    threshold = Column(Float, nullable=True)
    category = Column(String(64), nullable=True)
    urgency = Column(String(24), nullable=False, default="High")
    priority = Column(String(12), nullable=False, default="P1")
    escalation_level = Column(String(64), nullable=False, default="Supervisor Review")
    department = Column(String(80), nullable=True)
    updated_at = Column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class EscalationRecord(Base):
    """Tracks escalation workflow history & responsible agent assignments."""

    __tablename__ = "escalations"

    id = Column(Integer, primary_key=True, index=True)
    complaint_pk = Column(Integer, ForeignKey("complaints.id", ondelete="CASCADE"), nullable=False, index=True)
    complaint_id = Column(String(32), nullable=False, index=True)
    reason = Column(Text, default="")
    priority = Column(String(12), nullable=False, default="P1")
    escalation_level = Column(String(64), nullable=False, default="Supervisor Review")
    department = Column(String(80), nullable=False)
    responsible_agent = Column(String(120), nullable=False, default="Unassigned")
    status = Column(String(32), nullable=False, default="Open", index=True)  # Open | In Review | Resolved
    created_at = Column(DateTime(timezone=True), default=utcnow)
    updated_at = Column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)
    resolved_at = Column(DateTime(timezone=True), nullable=True)


class ComplaintMessage(Base):
    """Stores both public customer<->agent communication and staff-only internal notes."""

    __tablename__ = "complaint_messages"

    id = Column(Integer, primary_key=True, index=True)
    complaint_pk = Column(Integer, ForeignKey("complaints.id", ondelete="CASCADE"), nullable=False, index=True)
    complaint_id = Column(String(32), nullable=False, index=True)
    sender_user_id = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    sender_name = Column(String(120), nullable=False)
    sender_role = Column(String(32), nullable=False)  # customer | agent | reviewer | manager | admin
    is_internal = Column(Boolean, default=False, index=True)  # True = staff-only internal note
    body = Column(Text, nullable=False)
    created_at = Column(DateTime(timezone=True), default=utcnow, index=True)

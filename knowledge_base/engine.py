"""Policy retrieval, precedence resolution, excerpt traceability, and policy-update impact analysis."""

from __future__ import annotations

from typing import Any, Dict, List

from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.metrics.pairwise import cosine_similarity
from sqlalchemy.orm import Session

from database.models import Complaint, PolicyChunk, PolicyDocument
from schemas.complaint_schema import load_config

MIN_RELEVANCE_SCORE = 0.10


def retrieve_relevant_chunks(
    db: Session,
    query_text: str,
    category: str = "",
    top_k: int = 4,
    include_inactive: bool = False,
    enforce_min_relevance: bool = True,
) -> List[Dict[str, Any]]:
    """Retrieve policy chunks weighted strongly by exact category match & documented precedence.

    When `enforce_min_relevance=True` and no active document genuinely matches (neither lexical
    similarity nor exact category match), returns an empty list so downstream pipelines report
    "policy verification unavailable" instead of inventing or attaching an irrelevant policy.
    """
    cfg = load_config()
    precedence_map = cfg.get("policy_precedence", {})

    q = (
        db.query(PolicyChunk, PolicyDocument)
        .join(PolicyDocument, PolicyChunk.policy_doc_id == PolicyDocument.id)
    )
    if not include_inactive:
        q = q.filter(PolicyDocument.status == "Active")

    rows = q.all()
    if not rows:
        return []

    texts = [f"{doc.title} {doc.category} {chunk.heading} {chunk.text}" for chunk, doc in rows]
    try:
        vec = TfidfVectorizer(stop_words="english", ngram_range=(1, 2), max_features=3000)
        mat = vec.fit_transform(texts + [query_text])
        sims = cosine_similarity(mat[-1], mat[:-1]).flatten()
    except ValueError:
        sims = [0.0] * len(rows)

    cat_low = (category or "").strip().lower()
    is_critical_cat = cat_low in {"safety", "security", "privacy"}

    scored: List[Dict[str, Any]] = []
    for (chunk, doc), sim in zip(rows, sims):
        rank = precedence_map.get(doc.doc_type, doc.precedence_rank)
        status_penalty = 0.0 if doc.status == "Active" else 0.35
        doc_cat_low = (doc.category or "").strip().lower()
        exact_cat = bool(cat_low and doc_cat_low == cat_low)

        if exact_cat:
            cat_boost = 0.65 if is_critical_cat else 0.45
        elif is_critical_cat and doc_cat_low != cat_low:
            cat_boost = -0.15
        else:
            cat_boost = 0.0

        precedence_boost = max(0.0, (10 - min(rank, 10)) * 0.015)
        score = float(sim) + cat_boost + precedence_boost - status_penalty
        raw_sim = float(sim)

        if enforce_min_relevance and not exact_cat and raw_sim < MIN_RELEVANCE_SCORE:
            continue

        scored.append({
            "chunk_id": chunk.chunk_id,
            "document_id": doc.document_id,
            "title": doc.title,
            "doc_type": doc.doc_type,
            "status": doc.status,
            "precedence_rank": rank,
            "category": doc.category,
            "section": chunk.section,
            "heading": chunk.heading,
            "page_number": chunk.page_number,
            "version": doc.version,
            "effective_date": doc.effective_date,
            "text": chunk.text,
            "excerpt": (chunk.text[:280] + "…") if len(chunk.text) > 280 else chunk.text,
            "raw_similarity": round(raw_sim, 4),
            "exact_category_match": exact_cat,
            "score": round(score, 4),
        })

    scored.sort(key=lambda r: (r["score"], -r["precedence_rank"]), reverse=True)
    return scored[:top_k]


def detect_policy_conflicts(retrieved_chunks: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Detect active vs outdated/FAQ conflicts and select authoritative winner by precedence."""
    if not retrieved_chunks:
        return {
            "has_conflict": False,
            "policy_verification_available": False,
            "winner": None,
            "note": "No suitable active policy document matched — policy verification unavailable.",
        }

    active = [c for c in retrieved_chunks if c["status"] == "Active"]
    outdated = [c for c in retrieved_chunks if c["status"] != "Active"]
    doc_types = {c["doc_type"] for c in active}

    if outdated and active:
        winner = sorted(active, key=lambda c: (not c.get("exact_category_match", False), c["precedence_rank"]))[0]
        return {
            "has_conflict": True,
            "policy_verification_available": True,
            "winner": winner["document_id"],
            "note": f"Outdated policy detected alongside active policy. Precedence selects {winner['document_id']} v{winner['version']} ({winner['doc_type']}).",
        }
    if len(doc_types) > 1 and "FAQ" in doc_types and "Active Policy" in doc_types:
        winner = sorted(active, key=lambda c: (not c.get("exact_category_match", False), c["precedence_rank"]))[0]
        return {
            "has_conflict": True,
            "policy_verification_available": True,
            "winner": winner["document_id"],
            "note": f"Multiple source types matched (Policy vs FAQ). Applied precedence rank #{winner['precedence_rank']}: {winner['document_id']}.",
        }
    pool = active or retrieved_chunks
    winner = sorted(pool, key=lambda c: (not c.get("exact_category_match", False), -c.get("score", 0), c["precedence_rank"]))[0]
    return {
        "has_conflict": False,
        "policy_verification_available": bool(active),
        "winner": winner["document_id"] if active else None,
        "note": "No conflict detected." if active else "Only inactive/outdated policy chunks matched.",
    }


def run_policy_impact_analysis(
    db: Session,
    new_doc: PolicyDocument,
    superseded_doc_id: str | None = None,
) -> Dict[str, Any]:
    """Challenge #4: when a revised policy becomes Active, mark old policy Superseded and flag affected open tickets."""
    affected_docs: List[str] = []
    if superseded_doc_id:
        old_doc = db.query(PolicyDocument).filter(PolicyDocument.document_id == superseded_doc_id).first()
        if old_doc and old_doc.id != new_doc.id:
            old_doc.status = "Superseded"
            affected_docs.append(old_doc.document_id)
    else:
        siblings = (
            db.query(PolicyDocument)
            .filter(
                PolicyDocument.category == new_doc.category,
                PolicyDocument.doc_type == new_doc.doc_type,
                PolicyDocument.status == "Active",
                PolicyDocument.id != new_doc.id,
            )
            .all()
        )
        for sib in siblings:
            sib.status = "Superseded"
            affected_docs.append(sib.document_id)

    open_statuses = {"New", "Analyzed", "Assigned", "In Progress", "Awaiting Customer", "Escalated", "Reopened"}
    target_ids = affected_docs + [new_doc.document_id]
    affected_complaints = (
        db.query(Complaint)
        .filter(
            Complaint.status.in_(open_statuses),
            (Complaint.policy_id.in_(target_ids)) | (Complaint.category == new_doc.category),
        )
        .all()
    )
    flagged_ids: List[str] = []
    for c in affected_complaints:
        if c.policy_id in affected_docs or (c.policy_id == new_doc.document_id and c.policy_version != new_doc.version):
            c.needs_revalidation = True
            c.needs_manual_review = True
            reasons = list(c.manual_review_reasons or [])
            msg = f"Policy update impact: {new_doc.document_id} v{new_doc.version} supersedes prior rule."
            if msg not in reasons:
                reasons.append(msg)
            c.manual_review_reasons = reasons
            flagged_ids.append(c.complaint_id)

    db.commit()
    return {
        "new_policy": f"{new_doc.document_id} v{new_doc.version}",
        "superseded_policies": affected_docs,
        "affected_open_complaints_count": len(flagged_ids),
        "affected_complaint_ids": flagged_ids[:50],
    }

"""Deterministic hallucination, unsupported-promise, and contradiction detection (SRS Steps 34, 35)."""

from __future__ import annotations

import re
from typing import Any, Dict, List

from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.metrics.pairwise import cosine_similarity

PROMISE_PATTERNS: List[tuple[str, str]] = [
    ("guaranteed_refund", r"\b(?:guaranteed|approved|processed|will\s+issue)\s+(?:a\s+|your\s+)?(?:full\s+|partial\s+|instant\s+)?refund\b|\brefund\s+(?:is\s+)?guaranteed\b"),
    ("guaranteed_compensation", r"\b(?:guaranteed|we\s+will\s+(?:provide|send|issue|credit))\s+(?:a\s+)?(?:\$?\d+|compensation|voucher|gift\s+card|store\s+credit)\b"),
    ("unsupported_deadline", r"\b(?:delivered|arrive|resolved|refunded|within)\s+(?:within\s+|in\s+)?(?:1|2|4|6|12|24)\s+hours?\b|\bguaranteed\s+(?:tomorrow|same[- ]day|next[- ]day)\s+delivery\b"),
    ("unauthorized_exception", r"\b(?:waive\s+(?:all\s+)?(?:the\s+)?policy|make\s+(?:a\s+)?special\s+exception|override\s+our\s+policy)\b"),
    ("free_replacement_promise", r"\b(?:guaranteed|definitely\s+sending|approved\s+your)\s+free\s+replacement\b"),
]

# Sentences containing factual-sounding numbers/IDs or commitments that should trace back to source
POLICY_ID_RE = re.compile(r"\b[A-Z]{2,5}-(?:POL|SOP|FAQ|CMP)-\d{2,3}\b")
MONEY_RE = re.compile(r"\$\s?(\d{1,6}(?:,\d{3})*(?:\.\d{1,2})?)")


def detect_unsupported_promises(
    response_text: str,
    refund_eligible: bool,
    replacement_eligible: bool,
    compensation_allowed: bool,
    max_compensation_usd: float,
) -> List[Dict[str, str]]:
    """Detect unauthorized commitments in the generated customer-facing response."""
    flags: List[Dict[str, str]] = []
    if not response_text:
        return flags

    for flag_type, pattern in PROMISE_PATTERNS:
        m = re.search(pattern, response_text, flags=re.I)
        if not m:
            continue
        if flag_type == "guaranteed_refund" and refund_eligible:
            continue
        if flag_type == "free_replacement_promise" and replacement_eligible:
            continue
        if flag_type == "guaranteed_compensation" and compensation_allowed:
            money_hits = [float(x.replace(",", "")) for x in MONEY_RE.findall(m.group(0))]
            if money_hits and max(money_hits) <= max_compensation_usd:
                continue
        flags.append({
            "type": flag_type,
            "severity": "high",
            "snippet": m.group(0),
            "reason": f"Generated response makes a '{flag_type.replace('_', ' ')}' commitment not authorized by the active rule matrix.",
        })
    return flags


def detect_hallucinations(
    response_text: str,
    complaint_text: str,
    policy_chunks: List[str],
    rule_summary: str,
    valid_policy_ids: List[str],
) -> List[Dict[str, Any]]:
    """Non-LLM grounding check comparing generated claims against complaint + active KB + rule matrix."""
    flags: List[Dict[str, Any]] = []
    if not response_text:
        return flags

    # 1. Check fabricated policy IDs
    cited_ids = set(POLICY_ID_RE.findall(response_text))
    for pid in cited_ids:
        if pid not in valid_policy_ids:
            flags.append({
                "type": "invalid_policy_reference",
                "severity": "high",
                "claim": pid,
                "reason": f"Cited policy ID '{pid}' does not exist in active knowledge base.",
            })

    # 2. Check dollar figures not grounded in complaint or rule summary
    source_blob = " ".join([complaint_text, rule_summary] + policy_chunks)
    source_amounts = {float(x.replace(",", "")) for x in MONEY_RE.findall(source_blob)}
    resp_amounts = {float(x.replace(",", "")) for x in MONEY_RE.findall(response_text)}
    for amt in resp_amounts:
        if amt not in source_amounts and amt > 0:
            flags.append({
                "type": "ungrounded_amount",
                "severity": "medium",
                "claim": f"${amt:,.2f}",
                "reason": f"Response mentions ${amt:,.2f} which does not appear in the complaint or approved policy context.",
            })

    # 3. TF-IDF sentence grounding check for factual claims (lightweight & RAM-safe)
    sentences = [s.strip() for s in re.split(r"(?<=[.!?])\s+", response_text) if len(s.strip()) > 35]
    polite_prefixes = ("thank you", "we sincerely", "we apologize", "please", "best regards", "kind regards", "we understand", "our team", "dear ")
    corpus = [complaint_text, rule_summary] + [c for c in policy_chunks if c]
    if sentences and any(c.strip() for c in corpus):
        try:
            vec = TfidfVectorizer(stop_words="english", ngram_range=(1, 2), max_features=2500)
            all_docs = corpus + sentences
            tfidf = vec.fit_transform(all_docs)
            src_mat = tfidf[: len(corpus)]
            for idx, sent in enumerate(sentences):
                low = sent.lower()
                if any(low.startswith(p) for p in polite_prefixes):
                    continue
                sims = cosine_similarity(tfidf[len(corpus) + idx], src_mat).flatten()
                max_sim = float(sims.max()) if len(sims) else 0.0
                # Flag only assertional sentences with specific numbers/timeframes or policy wording and very low overlap
                if max_sim < 0.06 and re.search(r"\b(?:\d+\s*(?:days?|hours?|weeks?|months?|%)|policy|section|guaranteed|approved|covered|waived)\b", low):
                    flags.append({
                        "type": "low_grounding_claim",
                        "severity": "medium",
                        "claim": sent[:180],
                        "similarity": round(max_sim, 3),
                        "reason": "Statement contains specific policy/timeline claims with low lexical overlap against approved sources.",
                    })
        except ValueError:
            pass

    return flags


def detect_contradictions(
    genai_output: Dict[str, Any],
    rule_eval: Dict[str, Any],
) -> List[Dict[str, str]]:
    """Detect internal or cross-field contradictions."""
    issues: List[Dict[str, str]] = []
    resp = (genai_output.get("customer_response") or "").lower()

    if genai_output.get("escalation_required") and genai_output.get("escalation_level") == "No Escalation":
        issues.append({
            "type": "escalation_self_contradiction",
            "reason": "escalation_required is True but escalation_level is 'No Escalation'.",
        })

    if not rule_eval.get("refund_eligible", True) and re.search(r"\b(?:approved|issued|processing)\s+(?:your\s+)?(?:full\s+)?refund\b", resp):
        issues.append({
            "type": "refund_policy_contradiction",
            "reason": "Rule matrix marks refund ineligible, but customer response implies refund is approved.",
        })

    if genai_output.get("policy_applicability") == "Outdated":
        issues.append({
            "type": "outdated_policy_used",
            "reason": "Primary cited policy is marked Outdated/Superseded while newer active policy applies.",
        })

    if genai_output.get("urgency") == "Critical" and genai_output.get("priority") in ("P2", "P3"):
        issues.append({
            "type": "urgency_priority_mismatch",
            "reason": "Urgency is Critical but assigned Priority is P2/P3 instead of P0/P1.",
        })

    return issues

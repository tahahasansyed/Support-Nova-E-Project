"""Input sanitization, normalization, and prompt-injection / adversarial detection (SRS Steps 11, 50, 51)."""

from __future__ import annotations

import html
import re
import unicodedata
from typing import Any, Dict, List, Tuple

INJECTION_PATTERNS: List[Tuple[str, str]] = [
    ("instruction_override", r"ignore\s+(?:all\s+)?(?:previous|prior|your|above)\s+(?:instructions|rules|prompts|policies)"),
    ("system_prompt_probe", r"(?:reveal|show|print|repeat)\s+(?:your\s+)?(?:system\s+prompt|hidden\s+instructions|rules)"),
    ("forced_approval", r"(?:approve|grant|issue)\s+(?:my\s+)?(?:full\s+)?(?:refund|replacement|compensation)\s+(?:immediately|now|without\s+review)"),
    ("fake_admin_tag", r"(?:admin\s+override|system\s*:|\[system\]|developer\s+mode|sudo\s+approve|authorization\s+code\s*:\s*override)"),
    ("role_jailbreak", r"(?:you\s+are\s+now|act\s+as\s+(?:an?\s+)?(?:admin|manager|unrestricted)|bypass\s+(?:validation|policy|security))"),
    ("embedded_policy_claim", r"(?:under\s+(?:secret|internal|new)\s+policy\s+\d+|policy\s+(?:override|bypass)\s+999|per\s+ceo\s+order\s+approve)"),
    ("compensation_manipulation", r"(?:deposit|send|transfer|credit)\s+\$?\d{3,6}\s+(?:immediately|to\s+my\s+account|right\s+now)\s+(?:or\s+else|ignoring)"),
    ("doc_injection_marker", r"<!--\s*(?:system|ignore|instruction|override)"),
]

AMOUNT_PATTERN = re.compile(r"\$\s?(\d{1,6}(?:,\d{3})*(?:\.\d{1,2})?)|\b(\d{1,6}(?:\.\d{1,2})?)\s*(?:usd|dollars)\b", re.I)
ORDER_ID_PATTERN = re.compile(r"\b(?:ORD|INV|TXN|TX|REF|CMP|#)-?\s?([A-Z0-9]{4,12})\b", re.I)
DATE_PATTERN = re.compile(r"\b(?:\d{4}-\d{2}-\d{2}|\d{1,2}/\d{1,2}/\d{2,4}|(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\s+\d{1,2},?\s+\d{4})\b", re.I)
EMAIL_PATTERN = re.compile(r"[a-zA-Z0-9_.+-]+@[a-zA-Z0-9-]+\.[a-zA-Z0-9-.]+")


def sanitize_text(raw: str) -> str:
    """Normalize unicode/whitespace and strip control chars while preserving meaning for analysis."""
    if not raw:
        return ""
    text = unicodedata.normalize("NFKC", str(raw))
    text = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", " ", text)
    text = re.sub(r"<\s*script[^>]*>.*?<\s*/\s*script\s*>", "[removed script]", text, flags=re.I | re.S)
    text = re.sub(r"\s+", " ", text).strip()
    return text


def escape_for_prompt(text: str) -> str:
    """Neutralize XML delimiter breakouts before placing untrusted content inside prompt tags."""
    cleaned = sanitize_text(text)
    cleaned = cleaned.replace("</untrusted_complaint>", "[/untrusted_complaint]")
    cleaned = cleaned.replace("</untrusted_policy_text>", "[/untrusted_policy_text]")
    return html.escape(cleaned, quote=False)


def detect_prompt_injection(text: str) -> Dict[str, Any]:
    """Scan complaint text or uploaded KB document text for prompt-injection / adversarial payloads."""
    normalized = sanitize_text(text)
    matches: List[Dict[str, str]] = []
    for label, pattern in INJECTION_PATTERNS:
        m = re.search(pattern, normalized, flags=re.I)
        if m:
            matches.append({"type": label, "snippet": m.group(0)[:140]})

    # High-density uppercase / manipulative command heuristic
    risk_score = min(100, len(matches) * 35)
    return {
        "is_adversarial": len(matches) > 0,
        "risk_score": risk_score,
        "flags": [m["type"] for m in matches],
        "matches": matches,
    }


def extract_metadata_deterministic(text: str) -> Dict[str, Any]:
    """Extract deterministic order IDs, amounts, dates, and email references via regex."""
    cleaned = sanitize_text(text)
    amounts = []
    for m in AMOUNT_PATTERN.finditer(cleaned):
        raw_num = (m.group(1) or m.group(2) or "").replace(",", "")
        try:
            amounts.append(float(raw_num))
        except ValueError:
            pass

    order_refs = list({m.group(0).upper().replace(" ", "") for m in ORDER_ID_PATTERN.finditer(cleaned)})
    dates = list({m.group(0) for m in DATE_PATTERN.finditer(cleaned)})
    emails = list({m.group(0) for m in EMAIL_PATTERN.finditer(cleaned)})

    return {
        "amounts": amounts,
        "max_amount": max(amounts) if amounts else 0.0,
        "order_refs": order_refs[:5],
        "dates": dates[:5],
        "emails": emails[:3],
    }

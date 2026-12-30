from __future__ import annotations

import hashlib
import re
from pathlib import Path
from typing import Any, Dict, List, Tuple

import pymupdf as fitz  # PyMuPDF
from docx import Document as DocxDocument

from security.sanitizer import detect_prompt_injection, sanitize_text

ALLOWED_EXTENSIONS = {".pdf", ".docx", ".txt", ".md", ".csv"}
MAX_FILE_BYTES = 15 * 1024 * 1024  # 15 MB


def compute_sha256(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def validate_upload_document(
    file_name: str,
    content: bytes,
    document_id: str,
    version: str,
    effective_date: str,
    category: str,
    existing_hashes: set[str],
    expiry_date: str = "",
) -> Tuple[bool, List[str]]:
    """9-point document validation per SRS Step 4."""
    errors: List[str] = []
    ext = Path(file_name).suffix.lower()
    if ext not in ALLOWED_EXTENSIONS:
        errors.append(f"Unsupported file type '{ext}'. Allowed: PDF, DOCX (optional TXT, MD, CSV).")
    if len(content) == 0:
        errors.append("File is empty (0 bytes).")
    if len(content) > MAX_FILE_BYTES:
        errors.append("File exceeds maximum allowed size of 15 MB.")
    digest = compute_sha256(content)
    if digest in existing_hashes:
        errors.append("Duplicate document detected (identical SHA-256 content already exists).")
    if not document_id or not re.match(r"^[A-Z0-9][A-Z0-9\-_]{2,39}$", document_id.strip().upper()):
        errors.append("Document ID is required (e.g., POL-REF-01).")
    if not version or not re.match(r"^\d+\.\d+(?:\.\d+)?$", version.strip()):
        errors.append("Version must follow semantic format like 1.0 or 2.1.")
    if not effective_date or not re.match(r"^\d{4}-\d{2}-\d{2}$", effective_date.strip()):
        errors.append("Effective date must be YYYY-MM-DD.")
    if expiry_date and expiry_date.strip() and expiry_date.strip() <= effective_date.strip():
        errors.append("Expiry date must be later than effective date.")
    if not category or not category.strip():
        errors.append("Document category is required.")
    return len(errors) == 0, errors


def parse_document_pages(file_name: str, content: bytes) -> List[Dict[str, Any]]:
    """Extract structured text with page numbers & headings using PyMuPDF / python-docx."""
    ext = Path(file_name).suffix.lower()
    pages: List[Dict[str, Any]] = []

    if ext == ".pdf":
        pdf = fitz.open(stream=content, filetype="pdf")
        try:
            for idx, page in enumerate(pdf, start=1):
                txt = page.get_text("text") or ""
                if txt.strip():
                    pages.append({"page_number": idx, "text": txt})
        finally:
            pdf.close()
    elif ext == ".docx":
        import io
        doc = DocxDocument(io.BytesIO(content))
        current_lines: List[str] = []
        current_page = 1
        for p in doc.paragraphs:
            t = p.text.strip()
            if not t:
                continue
            style_name = (p.style.name or "").lower()
            if "heading" in style_name:
                t = f"## {t}"
            current_lines.append(t)
            if len("\n".join(current_lines)) > 2200:
                pages.append({"page_number": current_page, "text": "\n".join(current_lines)})
                current_lines = []
                current_page += 1
        if current_lines:
            pages.append({"page_number": current_page, "text": "\n".join(current_lines)})
    else:
        txt = content.decode("utf-8", errors="replace")
        pages.append({"page_number": 1, "text": txt})

    return pages


def chunk_document(
    document_id: str,
    title: str,
    version: str,
    pages: List[Dict[str, Any]],
) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """Divide parsed pages into traceable chunks and scan for embedded prompt injections."""
    chunks: List[Dict[str, Any]] = []
    injection_hits: List[Dict[str, str]] = []
    chunk_idx = 1

    section_re = re.compile(r"^(?:##\s*)?(?:section\s*)?(\d+(?:\.\d+)*)\s*[:\-–.]?\s*(.+)$", re.I)

    for page in pages:
        page_num = page["page_number"]
        raw_text = page["text"]
        scan = detect_prompt_injection(raw_text)
        if scan["is_adversarial"]:
            injection_hits.extend(scan["matches"])

        lines = [ln.strip() for ln in raw_text.splitlines() if ln.strip()]
        curr_section = f"{page_num}.1"
        curr_heading = title
        buf: List[str] = []

        def flush() -> None:
            nonlocal chunk_idx
            body = sanitize_text(" ".join(buf))
            if len(body) >= 25:
                chunks.append({
                    "chunk_id": f"{document_id}-v{version}-C{chunk_idx:03d}",
                    "document_id": document_id,
                    "section": curr_section,
                    "heading": curr_heading[:180],
                    "page_number": page_num,
                    "version": version,
                    "text": body,
                })
                chunk_idx += 1

        for ln in lines:
            m = section_re.match(ln)
            if m and len(ln) < 110:
                if buf:
                    flush()
                    buf = []
                curr_section = m.group(1)
                curr_heading = m.group(2).strip()
            elif ln.startswith("## "):
                if buf:
                    flush()
                    buf = []
                curr_heading = ln[3:].strip()
            else:
                buf.append(ln)
                if len(" ".join(buf)) > 850:
                    flush()
                    buf = []
        if buf:
            flush()

    return chunks, {
        "has_injection_warning": len(injection_hits) > 0,
        "matches": injection_hits[:10],
    }

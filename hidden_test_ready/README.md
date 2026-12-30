# Hidden Evaluation Readiness Guide (`hidden_test_ready/`)

SupportNova processes unseen evaluation complaints and revised PDF/DOCX policy documents **without modifying core source code**:

1. **New Complaint Category (Challenge #5):** Open `/settings` → **Add New Complaint Category (Live)** — updates `config/settings.json` dynamically. Both Pipeline 1 prompt schema and Pipeline 2 classifier reload instantly.
2. **Revised / Superseded Policy (Challenge #4 & #10):** Open `/resolution-center` → **Upload Company Policy (PDF / DOCX)** and set `supersedes_document_id` (e.g., `POL-REF-01`). The Policy Impact Analyzer marks the old version `Superseded`, chunks the new version, scans for embedded prompt injections, and flags all affected open complaints for revalidation.
3. **Hidden Complaint Submission:** Use `/complaints/new` or batch import via `src/services.py:process_and_store_complaint()`.
4. **SLA / Live Modification (Challenge #14):** Update P0–P3 SLA resolution targets directly from `/settings`.

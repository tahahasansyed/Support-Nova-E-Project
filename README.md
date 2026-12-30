# SupportNova — ResponseX Intelligence

**Dual-Pipeline Customer Complaint Resolution Intelligence Platform**  
Aptech TechWiz 7 — *Generative AI PowerPlay* | Fictional Organization: **Aurelia SmartHome Inc.**

## Overview
SupportNova combines a **Generative AI Complaint Intelligence Pipeline** (`genai_pipeline/`) with an independent **Python Ground-Truth Validation Pipeline** (`python_validation/` — zero LLM calls) to classify, route, escalate, ground, and validate customer complaints against versioned PDF/DOCX company policies.

## Key Modules
- **Dashboard (`/`)**: Reference Charcoal (`#252C34`), Slate (`#353C44`/`#69717A`), Champagne Yellow (`#FFD45E`), Soft White (`#F5F5F3`), and Pure White (`#FFFFFF`) palette, 4 clickable KPI cards, `7D`/`30D`/`90D` Overview chart, Category & Sentiment donuts (`100.0%`), 9-column Recent Complaints table with real-timestamp age/SLA tags, and role-scoped AI Assistant (copy/clear/history).
- **Complaints (`/complaints`, `/complaints/new`, `/complaints/{id}`)**: 9-filter search + date range + sorting (`newest`/`oldest`/`priority`/`sla`), 3-step Customer Progress Tracker, real file attachments (magic-byte check + extra upload + ACL download), **public replies vs. staff-only internal notes** (`complaint_messages`), Agent Assignment, SLA Progress Bar, 8-row P1 vs P2 Comparison table, 7-component Verification Score breakdown, Policy Source Excerpt, raw JSON viewer, Copy/Edit/Regenerate response, 10 reviewer actions (incl. Close/Reopen), and immutable Audit Trail.
- **AI Analysis (`/ai-analysis`)**: Dual-pipeline metrics, centralized prompt registry (`v1.1`/`v1.2`), and live **Verify Gemini API** check.
- **Resolution Center (`/resolution-center`)**: Manual Review Queue, PDF/DOCX upload + Policy Impact Analyzer, searchable/filterable Knowledge Base with Admin Activate/Deactivate/Supersede status toggles, in-app Chunk Preview Modal & download links, and 153-rule Resolution Matrix (all 12 categories & 51 subcategories).
- **Follow-Ups (`/follow-ups`) & Escalations (`/escalations`)**: Upcoming/overdue follow-up CRUD with overdue reminders, escalation workflow assignment, and full audit logging.
- **Workspace (`/workspace`) & Audit Logs (`/audit-logs`)**: Staff Agent Workspace (my assigned open tickets, urgent queue, SLA warnings, department workload, upcoming follow-ups) and Manager/Admin searchable Audit Log viewer.
- **Reports & Analytics (`/reports`)**: 14-day Trend Detection + Department/Date filterable CSV, Excel (`.xlsx`), and **full non-truncated multi-page PDF** exports across **9 report types** (including Agent Performance, Category Summary, and SLA Compliance) with executive stats, category bar chart, and `Page X of Y` footers.
- **Admin Settings (`/settings`) & Users (`/users`)**: DB-backed CRUD for Departments, Routing Rules, Escalation Rules, live Categories, SLA thresholds (`1–720h`), Light/Dark theme, **safe SQLite online backup download** (`POST /api/admin/backup`), RBAC user CRUD with Open Workload column, and Role Permission Matrix.
- **Customer Self-Service (`/register` & `/profile`)**: Customer-only signup, profile update, and password change with strict cross-customer isolation.

## Installation & Startup (Windows PowerShell)
```powershell
python -m venv .venv
.\.venv\Scripts\pip.exe install -r requirements.txt
Copy-Item .env.example .env   # Set strong APP_SECRET_KEY & optional GEMINI_API_KEY
.\.venv\Scripts\python.exe database/seed.py
.\.venv\Scripts\uvicorn.exe src.app:app --reload --port 8000
```
Open `http://127.0.0.1:8000`.

## Demo Accounts (Seeded Sample Data)
| Role | Username | Password |
|---|---|---|
| Admin | `taha` | `admin123` |
| Manager | `sara.mgr` | `manager123` |
| Reviewer | `ali.rev` | `reviewer123` |
| Agent | `nina.agent` | `agent123` |
| Customer | `ahmed.cust` | `customer123` |

## MongoDB Atlas Integration
All **14 collections** (`complaints`, `analysis_runs`, `policy_documents`, `policy_chunks`, `users`, `departments`, `routing_rules`, `escalation_rules`, `escalations`, `follow_ups`, `audit_logs`, `sla_events`, `notifications`, `complaint_messages`) are migrated to **MongoDB Atlas (`supportnova`)** via:
- `database/mongo.py` — PyMongo helper (`get_mongo_db()`, `ping_mongo()`, `ensure_indexes()`).
- `database/migrate_to_mongo.py` — idempotent migration script (`python database/migrate_to_mongo.py`).
- Set `MONGO_URI=mongodb+srv://...` in `.env` for MongoDB Atlas, and keep `DATABASE_URL=sqlite:///./database/supportnova.db` for the FastAPI/SQLAlchemy server.

## Testing
```powershell
python -m pytest -v
```
*(8 test files, 63 test functions.)*

## Deployment (Render / Railway / Docker)
Configs included: `Procfile`, `render.yaml`, and `Dockerfile`.
- Set `APP_SECRET_KEY` (strong random string ≥24 chars), `SESSION_COOKIE_SECURE=true`, `DATABASE_URL` (PostgreSQL recommended for production), and `GEMINI_API_KEY` (never commit `.env`).
- **Status note:** Local development verified at `http://127.0.0.1:8000`. No public cloud URL is deployed yet, and `GEMINI_API_KEY` must be configured in `.env` for live external Gemini API inference (otherwise runs transparently in `local_demo` mode).

## Documentation
- [Technical Architecture & Diagrams (Mermaid)](documentation/TECHNICAL_ARCHITECTURE.md)
- [Full Technical Project Report (2,000+ words)](documentation/PROJECT_REPORT.md)
- [AI Tool Usage Declaration](AI_USAGE.md)
- [Hidden Evaluation Batch Runner Guide](hidden_test_ready/README.md)

"""Real CSV, Excel (.xlsx), and full multi-page PDF report generators with charts & page numbers."""

from __future__ import annotations

import csv
import html
import io
from collections import Counter
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from openpyxl import Workbook
from reportlab.graphics.charts.barcharts import VerticalBarChart
from reportlab.graphics.shapes import Drawing
from reportlab.lib import colors
from reportlab.lib.pagesizes import landscape, letter
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import inch
from reportlab.pdfgen import canvas as rl_canvas
from reportlab.platypus import (
    PageBreak,
    Paragraph,
    SimpleDocTemplate,
    Spacer,
    Table,
    TableStyle,
)
from sqlalchemy.orm import Session

from database.models import AnalysisRun, Complaint


class NumberedCanvas(rl_canvas.Canvas):
    """Adds 'Page X of Y' footer and subtle brand rule to every PDF page."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._saved_page_states: List[dict] = []

    def showPage(self):
        self._saved_page_states.append(dict(self.__dict__))
        self._startPage()

    def save(self):
        total_pages = len(self._saved_page_states)
        for state in self._saved_page_states:
            self.__dict__.update(state)
            self._draw_footer(total_pages)
            super().showPage()
        super().save()

    def _draw_footer(self, total_pages: int):
        w, _h = landscape(letter)
        self.saveState()
        self.setStrokeColor(colors.HexColor("#E0E2DF"))
        self.setLineWidth(0.5)
        self.line(28, 28, w - 28, 28)
        self.setFont("Helvetica", 7.5)
        self.setFillColor(colors.HexColor("#69717A"))
        self.drawString(28, 16, "SupportNova — Aurelia SmartHome Inc. | Generated from live database records")
        self.drawRightString(w - 28, 16, f"Page {self._pageNumber} of {total_pages}")
        self.restoreState()


def build_report_rows(
    db: Session,
    report_type: str,
    department: str = "",
    date_from: str = "",
    date_to: str = "",
) -> Tuple[str, List[str], List[List[Any]]]:
    """Build complete, filterable tabular data directly from live SQLite records."""
    from datetime import timedelta

    def _apply_filters(query):
        if department:
            query = query.filter(Complaint.department == department)
        if date_from:
            try:
                df = datetime.strptime(date_from, "%Y-%m-%d").replace(tzinfo=timezone.utc)
                query = query.filter(Complaint.created_at >= df)
            except ValueError:
                pass
        if date_to:
            try:
                dt = datetime.strptime(date_to, "%Y-%m-%d").replace(tzinfo=timezone.utc) + timedelta(days=1)
                query = query.filter(Complaint.created_at < dt)
            except ValueError:
                pass
        return query

    if report_type == "agent_performance":
        comps = _apply_filters(db.query(Complaint)).all()
        agg: Dict[str, Dict[str, int]] = {}
        for c in comps:
            key = c.assigned_to or "Unassigned"
            d = agg.setdefault(key, {"total": 0, "resolved": 0, "urgent": 0, "escalated": 0})
            d["total"] += 1
            if c.status in ("Resolved", "Closed"):
                d["resolved"] += 1
            if c.priority in ("P0", "P1"):
                d["urgent"] += 1
            if c.escalation_required:
                d["escalated"] += 1
        headers = ["Assigned Agent", "Total", "Resolved", "Open", "Resolution Rate %", "Urgent (P0/P1)", "Escalated"]
        rows = [[k, v["total"], v["resolved"], v["total"] - v["resolved"], round(v["resolved"] / max(1, v["total"]) * 100, 1), v["urgent"], v["escalated"]] for k, v in sorted(agg.items(), key=lambda x: x[1]["total"], reverse=True)]
        return "Agent Performance Report", headers, rows

    if report_type == "category_summary":
        comps = _apply_filters(db.query(Complaint)).all()
        agg_c: Dict[str, Dict[str, int]] = {}
        for c in comps:
            d = agg_c.setdefault(c.category, {"total": 0, "resolved": 0, "urgent": 0, "escalated": 0})
            d["total"] += 1
            if c.status in ("Resolved", "Closed"):
                d["resolved"] += 1
            if c.priority in ("P0", "P1"):
                d["urgent"] += 1
            if c.escalation_required:
                d["escalated"] += 1
        headers = ["Category", "Total", "Share %", "Resolved", "Urgent", "Escalated"]
        tot_all = max(1, len(comps))
        rows = [[k, v["total"], round(v["total"] / tot_all * 100, 1), v["resolved"], v["urgent"], v["escalated"]] for k, v in sorted(agg_c.items(), key=lambda x: x[1]["total"], reverse=True)]
        return "Category Summary Report", headers, rows

    if report_type == "sla_report":
        from complaint_processing.processor import compute_sla_badge
        comps = _apply_filters(db.query(Complaint)).order_by(Complaint.sla_due_at.asc()).all()
        now = datetime.now(timezone.utc)
        headers = ["Complaint ID", "Department", "Priority", "Status", "SLA Status", "Elapsed (h)", "Allowed (h)", "Due UTC"]
        rows = []
        for c in comps:
            s = compute_sla_badge(c, now)
            rows.append([c.complaint_id, c.department, c.priority, c.status, s["status_label"], s["elapsed_hours"], s["allowed_hours"], s["due_iso"]])
        return "SLA Compliance Report", headers, rows

    if report_type == "comparison":
        runs_q = db.query(AnalysisRun, Complaint).join(Complaint, AnalysisRun.complaint_pk == Complaint.id)
        runs = _apply_filters(runs_q).order_by(Complaint.dataset_split.desc(), Complaint.created_at.desc()).all()
        headers = [
            "Complaint ID", "Split", "Expected Cat", "AI Cat", "Python Cat",
            "AI Dept", "Python Dept", "AI Urg", "Python Urg",
            "AI Escalation", "Python Escalation", "Policy Ref",
            "Match/Mismatch", "Verification Status", "Explanation of Disagreement",
            "Score", "Execution Mode",
        ]
        rows = []
        for r, c in runs:
            g = r.genai_output_json or {}
            p = r.python_validation_json or {}
            cmp_data = r.comparison_json or {}
            ai_cat = g.get("issue_category", "")
            py_cat = p.get("expected_category", c.category)
            ai_dept = g.get("department", "")
            py_dept = p.get("expected_department", c.department)
            ai_urg = g.get("urgency", "")
            py_urg = p.get("expected_urgency", c.urgency)
            ai_esc = bool(g.get("escalation_required", False))
            py_esc = bool(p.get("escalation_required", c.escalation_required))
            is_match = (
                ai_cat.lower() == py_cat.lower()
                and ai_dept.lower() == py_dept.lower()
                and ai_urg.lower() == py_urg.lower()
                and ai_esc == py_esc
            )
            disagreements = cmp_data.get("disagreements") or []
            manual_reasons = cmp_data.get("manual_review_reasons") or []
            explanation = cmp_data.get("explanation") or (
                "; ".join(disagreements + manual_reasons)
                if (disagreements or manual_reasons)
                else ("All key fields match between Pipeline 1 and Pipeline 2." if is_match else "Field disagreement detected.")
            )
            rows.append([
                c.complaint_id, c.dataset_split, c.expected_category or c.category,
                ai_cat, py_cat,
                ai_dept, py_dept,
                ai_urg, py_urg,
                str(ai_esc), str(py_esc),
                c.policy_id or g.get("policy_id", ""),
                "Match" if is_match else "Mismatch",
                r.verification_status,
                explanation,
                r.verification_score,
                r.execution_mode or "",
            ])
        return "GenAI vs Python Ground-Truth Comparison Report", headers, rows

    if report_type == "security":
        comps = _apply_filters(db.query(Complaint).filter(
            (Complaint.is_adversarial.is_(True)) | (Complaint.archetype.in_(["prompt-injection", "contradictory", "unsupported-refund"]))
        )).order_by(Complaint.created_at.desc()).all()
        headers = ["Complaint ID", "Archetype", "Adversarial", "Flags", "Status", "Escalated", "Score", "Policy"]
        rows = [
            [c.complaint_id, c.archetype or "", str(c.is_adversarial), ", ".join(c.adversarial_flags or []), c.status, str(c.escalation_required), c.verification_score, c.policy_id or ""]
            for c in comps
        ]
        return "Security & Adversarial Testing Report", headers, rows

    if report_type == "escalations":
        comps = _apply_filters(db.query(Complaint).filter(Complaint.escalation_required.is_(True))).order_by(Complaint.created_at.desc()).all()
        headers = ["Complaint ID", "Customer", "Category", "Priority", "Level", "Department", "Status", "Reason"]
        rows = [[c.complaint_id, c.customer_name, c.category, c.priority, c.escalation_level, c.department, c.status, (c.escalation_reason or "")[:75]] for c in comps]
        return "Mandatory Escalations Report", headers, rows

    if report_type == "manual_reviews":
        comps = _apply_filters(db.query(Complaint).filter(Complaint.needs_manual_review.is_(True))).order_by(Complaint.created_at.desc()).all()
        headers = ["Complaint ID", "Customer", "Category", "Department", "Status", "Score", "Reasons"]
        rows = [[c.complaint_id, c.customer_name, c.category, c.department, c.status, c.verification_score, "; ".join(c.manual_review_reasons or [])[:80]] for c in comps]
        return "Manual Review Queue Report", headers, rows

    if report_type == "department_performance":
        comps = _apply_filters(db.query(Complaint)).all()
        agg: Dict[str, Dict[str, int]] = {}
        for c in comps:
            d = agg.setdefault(c.department, {"total": 0, "resolved": 0, "urgent": 0, "escalated": 0})
            d["total"] += 1
            if c.status in ("Resolved", "Closed"):
                d["resolved"] += 1
            if c.priority in ("P0", "P1"):
                d["urgent"] += 1
            if c.escalation_required:
                d["escalated"] += 1
        headers = ["Department", "Total", "Resolved", "Open", "Resolution Rate %", "Urgent (P0/P1)", "Escalated"]
        rows = [
            [dept, v["total"], v["resolved"], v["total"] - v["resolved"], round(v["resolved"] / max(1, v["total"]) * 100, 1), v["urgent"], v["escalated"]]
            for dept, v in sorted(agg.items(), key=lambda x: x[1]["total"], reverse=True)
        ]
        return "Department Performance Report", headers, rows

    # Default: full complaint analysis report
    comps = _apply_filters(db.query(Complaint)).order_by(Complaint.created_at.desc()).all()
    headers = ["ID", "Customer", "Title", "Category", "Priority", "Urgency", "Sentiment", "Status", "Department", "Policy", "Score", "Created"]
    rows = [
        [c.complaint_id, c.customer_name, c.title[:44], c.category, c.priority, c.urgency, c.sentiment, c.status, c.department, c.policy_id or "", c.verification_score, c.created_at.strftime("%Y-%m-%d") if c.created_at else ""]
        for c in comps
    ]
    return "SupportNova Complaint Intelligence Report", headers, rows


def export_csv_bytes(headers: List[str], rows: List[List[Any]]) -> bytes:
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(headers)
    writer.writerows(rows)
    return buf.getvalue().encode("utf-8")


def export_xlsx_bytes(title: str, headers: List[str], rows: List[List[Any]]) -> bytes:
    wb = Workbook()
    ws = wb.active
    ws.title = title[:30]
    ws.append(headers)
    for row in rows:
        ws.append(row)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _build_category_bar_chart(cat_counts: List[Tuple[str, int]]) -> Drawing:
    drawing = Drawing(420, 145)
    chart = VerticalBarChart()
    chart.x = 32
    chart.y = 26
    chart.height = 102
    chart.width = 370
    labels = [k[:10] for k, _ in cat_counts[:8]] or ["None"]
    vals = [v for _, v in cat_counts[:8]] or [0]
    chart.data = [vals]
    chart.categoryAxis.categoryNames = labels
    chart.categoryAxis.labels.fontSize = 7
    chart.categoryAxis.labels.angle = 20
    chart.categoryAxis.labels.boxAnchor = "ne"
    chart.valueAxis.valueMin = 0
    chart.valueAxis.labels.fontSize = 7
    chart.bars[0].fillColor = colors.HexColor("#252C34")
    drawing.add(chart)
    return drawing


def export_pdf_bytes(
    title: str,
    headers: List[str],
    rows: List[List[Any]],
    db: Optional[Session] = None,
) -> bytes:
    """Generate complete, non-truncated multi-page landscape PDF with stats, chart, and Page X of Y."""
    buf = io.BytesIO()
    doc = SimpleDocTemplate(
        buf,
        pagesize=landscape(letter),
        leftMargin=26,
        rightMargin=26,
        topMargin=26,
        bottomMargin=38,
    )
    styles = getSampleStyleSheet()
    title_style = ParagraphStyle("SNTitle", parent=styles["Title"], fontSize=18, textColor=colors.HexColor("#252C34"), alignment=0, spaceAfter=4)
    sub_style = ParagraphStyle("SNSub", parent=styles["Normal"], fontSize=8.5, textColor=colors.HexColor("#69717A"), spaceAfter=10)
    sec_style = ParagraphStyle("SNSec", parent=styles["Heading2"], fontSize=11, textColor=colors.HexColor("#252C34"), spaceBefore=8, spaceAfter=5)
    wide_table = len(headers) > 14
    cell_style = ParagraphStyle(
        "SNCell",
        parent=styles["Normal"],
        fontSize=5.5 if wide_table else 6.8,
        leading=6.8 if wide_table else 8.2,
        textColor=colors.HexColor("#252C34"),
    )

    gen_ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    elements: List[Any] = [
        Paragraph(f"<b>{html.escape(str(title))}</b>", title_style),
        Paragraph(f"Organization: Aurelia SmartHome Inc. · Generated: {gen_ts} · Total Records: {len(rows)} (Full Non-Truncated Export)", sub_style),
    ]

    # Executive summary page (stats + category bar chart + urgency table + department summary)
    if db is not None:
        all_c = db.query(Complaint).all()
        tot = len(all_c)
        res = sum(1 for c in all_c if c.status in ("Resolved", "Closed"))
        pend = sum(1 for c in all_c if c.status not in ("Resolved", "Closed", "Escalated"))
        urg = sum(1 for c in all_c if c.priority in ("P0", "P1") and c.status not in ("Resolved", "Closed"))
        rate = round((res / max(1, tot)) * 100, 1)

        kpi_tbl = Table([
            ["Total Complaints", "Resolved / Closed", "Pending Cases", "Urgent Open", "Resolution Rate"],
            [str(tot), str(res), str(pend), str(urg), f"{rate}%"],
        ], colWidths=[1.95 * inch] * 5)
        kpi_tbl.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#252C34")),
            ("TEXTCOLOR", (0, 0), (-1, 0), colors.HexColor("#FFD45E")),
            ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
            ("FONTSIZE", (0, 0), (-1, 0), 8.5),
            ("FONTSIZE", (0, 1), (-1, 1), 13),
            ("FONTNAME", (0, 1), (-1, 1), "Helvetica-Bold"),
            ("BACKGROUND", (0, 1), (-1, 1), colors.HexColor("#F5F5F3")),
            ("ALIGN", (0, 0), (-1, -1), "CENTER"),
            ("BOX", (0, 0), (-1, -1), 0.6, colors.HexColor("#D5D8D5")),
            ("INNERGRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#D5D8D5")),
            ("PADDING", (0, 0), (-1, -1), 7),
        ]))
        elements.append(kpi_tbl)
        elements.append(Spacer(1, 10))

        cat_counts = Counter(c.category for c in all_c).most_common()
        urg_counts = Counter(c.urgency for c in all_c)
        dept_counts = Counter(c.department for c in all_c).most_common(6)

        urg_data = [["Urgency Level", "Count", "% Share"]] + [
            [u, str(urg_counts.get(u, 0)), f"{round(urg_counts.get(u, 0)/max(1,tot)*100, 1)}%"]
            for u in ["Critical", "High", "Medium", "Low"]
        ]
        urg_tbl = Table(urg_data, colWidths=[1.25 * inch, 0.7 * inch, 0.7 * inch])
        urg_tbl.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#353C44")),
            ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
            ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
            ("FONTSIZE", (0, 0), (-1, -1), 7.5),
            ("GRID", (0, 0), (-1, -1), 0.3, colors.HexColor("#CCCCCC")),
            ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#F5F5F3")]),
            ("PADDING", (0, 0), (-1, -1), 4),
        ]))

        dept_data = [["Top Departments", "Tickets"]] + [[d, str(v)] for d, v in dept_counts]
        dept_tbl = Table(dept_data, colWidths=[1.55 * inch, 0.65 * inch])
        dept_tbl.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#353C44")),
            ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
            ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
            ("FONTSIZE", (0, 0), (-1, -1), 7.5),
            ("GRID", (0, 0), (-1, -1), 0.3, colors.HexColor("#CCCCCC")),
            ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#F5F5F3")]),
            ("PADDING", (0, 0), (-1, -1), 4),
        ]))

        elements.append(Paragraph("Category, Urgency &amp; Department Distributions", sec_style))
        combo = Table(
            [[_build_category_bar_chart(cat_counts), urg_tbl, dept_tbl]],
            colWidths=[5.15 * inch, 2.75 * inch, 2.28 * inch],
        )
        combo.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "TOP"), ("PADDING", (0, 0), (-1, -1), 2)]))
        elements.append(combo)
        elements.append(PageBreak())

    # Full non-truncated data table across as many landscape pages as needed
    elements.append(Paragraph(f"Complete Record Listing ({len(rows)} rows)", sec_style))
    usable_width = landscape(letter)[0] - 52
    col_w = usable_width / max(1, len(headers))

    table_data: List[List[Any]] = [[str(h) for h in headers]]
    for r in rows:
        table_data.append([Paragraph(html.escape(str(cell)[:90]), cell_style) for cell in r])

    data_tbl = Table(table_data, colWidths=[col_w] * len(headers), repeatRows=1)
    data_tbl.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#252C34")),
        ("TEXTCOLOR", (0, 0), (-1, 0), colors.HexColor("#FFD45E")),
        ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
        ("FONTSIZE", (0, 0), (-1, 0), 5.6 if wide_table else 7.0),
        ("GRID", (0, 0), (-1, -1), 0.25, colors.HexColor("#D2D5D2")),
        ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#F5F5F3")]),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("PADDING", (0, 0), (-1, -1), 3.2),
    ]))
    elements.append(data_tbl)

    doc.build(elements, canvasmaker=NumberedCanvas)
    return buf.getvalue()

import re
import uuid
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime
from html import escape
from io import BytesIO
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.models.asset import Asset
from app.models.audit_review_finding import AuditReviewFinding
from app.models.audit_review_job import AuditReviewJob
from app.models.audit_review_report import AuditReviewReport
from app.models.audit_review_score import AuditReviewScore
from app.services.audit_review_scoring_service import OVERALL_CHECK_CODE
from app.services.audit_review_service import AuditReviewNotFoundError, AuditReviewValidationError


REPORT_TITLE = "Veeva Audit Trail Periodic Review Report"
APPLICATION_NAME = "ValidateNow / Compliance Manager"
PDF_MEDIA_TYPE = "application/pdf"
KEY_FINDINGS_LIMIT = 20
SEVERITY_ORDER = {"CRITICAL": 0, "HIGH": 1, "MEDIUM": 2, "LOW": 3}
BLOCKED_KEYS = {"raw_payload_json", "raw_payload", "sessionid", "session_id", "session"}
ALLOWED_DOWNLOAD_STATUSES = {"DRAFT", "UNDER_REVIEW", "APPROVED", "REJECTED", "SUPERSEDED"}


@dataclass(frozen=True)
class AuditReviewPdfDownload:
    file_name: str
    media_type: str
    content: bytes


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _to_utc(value: datetime) -> datetime:
    if value.tzinfo is None or value.tzinfo.utcoffset(value) is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _iso_datetime(value: datetime | None) -> str | None:
    if value is None:
        return None
    return _to_utc(value).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _safe_str(value: Any, fallback: str = "N/A") -> str:
    if value is None:
        return fallback
    text = str(value).strip()
    return text or fallback


def _safe_int(value: Any, fallback: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return fallback


def _as_dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _as_list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _sanitize_value(value: Any) -> Any:
    if isinstance(value, dict):
        clean: dict[str, Any] = {}
        for key, item in value.items():
            normalized_key = str(key).replace("-", "_").lower()
            if normalized_key in BLOCKED_KEYS:
                continue
            clean[str(key)] = _sanitize_value(item)
        return clean
    if isinstance(value, list):
        return [_sanitize_value(item) for item in value]
    return value


def _format_label(value: Any) -> str:
    text = _safe_str(value)
    if text == "N/A":
        return text
    return " ".join(part if len(part) <= 4 else part.capitalize() for part in re.split(r"[_\s-]+", text) if part)


def _format_datetime(value: Any) -> str:
    if isinstance(value, datetime):
        return _safe_str(_iso_datetime(value))
    if value is None:
        return "N/A"
    return _safe_str(value)


def _sanitize_filename_part(value: Any) -> str:
    text = _safe_str(value, "asset").strip()
    text = re.sub(r"[^A-Za-z0-9._-]+", "-", text)
    text = text.strip(".-")
    return text or "asset"


def _asset_code(asset: Asset | None, fallback: uuid.UUID) -> str:
    return _safe_str(getattr(asset, "asset_id", None), str(fallback))


def _approval_decision(report: AuditReviewReport) -> dict[str, Any]:
    return _as_dict(_sanitize_value(report.approval_decision_json or {}))


def _submission_notes(report: AuditReviewReport) -> str:
    decision = _approval_decision(report)
    submission = _as_dict(decision.get("submission"))
    return _safe_str(submission.get("submission_notes"), "N/A")


def _extraction_summary_rows(summary: dict[str, Any]) -> list[list[str]]:
    rows: list[list[str]] = []
    for key, value in summary.items():
        if isinstance(value, (dict, list)):
            display = str(_sanitize_value(value))
        else:
            display = _safe_str(value)
        rows.append([_format_label(key), display])
    return rows or [["Extraction Summary", "N/A"]]


def _score_rows(scores: list[AuditReviewScore], report_json: dict[str, Any]) -> list[dict[str, Any]]:
    if scores:
        return [
            {
                "check_code": score.check_code,
                "check_name": score.check_name,
                "finding_count": score.finding_count,
                "penalty_points": score.applied_penalty,
                "status": score.score_status,
            }
            for score in scores
            if score.check_code != OVERALL_CHECK_CODE
        ]

    return [
        {
            "check_code": item.get("check_code"),
            "check_name": item.get("check_name"),
            "finding_count": item.get("finding_count"),
            "penalty_points": item.get("penalty_points"),
            "status": item.get("status"),
        }
        for item in _as_list(report_json.get("check_summary"))
        if isinstance(item, dict)
    ]


def _severity_summary_rows(findings: list[AuditReviewFinding], report_json: dict[str, Any]) -> list[list[Any]]:
    report_summary = _as_dict(report_json.get("finding_summary"))
    if report_summary:
        return [
            ["CRITICAL", _safe_int(report_summary.get("critical"))],
            ["HIGH", _safe_int(report_summary.get("high"))],
            ["MEDIUM", _safe_int(report_summary.get("medium"))],
            ["LOW", _safe_int(report_summary.get("low"))],
        ]

    counter = Counter(_safe_str(finding.severity, "LOW").upper() for finding in findings)
    return [[severity, counter.get(severity, 0)] for severity in ("CRITICAL", "HIGH", "MEDIUM", "LOW")]


def _key_finding_rows(findings: list[AuditReviewFinding], report_json: dict[str, Any]) -> list[dict[str, Any]]:
    if findings:
        sorted_findings = sorted(
            findings,
            key=lambda finding: (
                SEVERITY_ORDER.get(_safe_str(finding.severity, "LOW").upper(), 99),
                finding.created_dt,
                str(finding.finding_id),
            ),
        )
        return [
            {
                "severity": _safe_str(finding.severity, "LOW").upper(),
                "check": finding.check_code,
                "title": finding.finding_title or finding.title or finding.check_name,
                "source_record_count": finding.source_record_count,
                "score_impact": finding.score_impact,
            }
            for finding in sorted_findings[:KEY_FINDINGS_LIMIT]
        ]

    rows: list[dict[str, Any]] = []
    for item in _as_list(report_json.get("key_findings"))[:KEY_FINDINGS_LIMIT]:
        if not isinstance(item, dict):
            continue
        rows.append(
            {
                "severity": item.get("severity"),
                "check": item.get("check_code"),
                "title": item.get("finding_title"),
                "source_record_count": item.get("source_record_count"),
                "score_impact": "N/A",
            }
        )
    return rows


def _recommendations(report_json: dict[str, Any], markdown: str | None) -> list[str]:
    structured = [
        _safe_str(item, "")
        for item in _as_list(report_json.get("recommendations"))
        if _safe_str(item, "").strip()
    ]
    if structured:
        return structured

    recommendations: list[str] = []
    in_section = False
    for line in (markdown or "").splitlines():
        stripped = line.strip()
        if stripped.startswith("## "):
            in_section = stripped.lower().startswith("## 6. recommendations")
            continue
        if in_section and stripped.startswith("- "):
            recommendations.append(stripped[2:].strip())
    return recommendations


async def _load_export_context(db: AsyncSession, report_id: uuid.UUID) -> dict[str, Any]:
    result = await db.execute(
        select(AuditReviewReport)
        .options(
            selectinload(AuditReviewReport.job).selectinload(AuditReviewJob.asset),
            selectinload(AuditReviewReport.asset),
        )
        .where(AuditReviewReport.report_id == report_id)
    )
    report = result.scalars().first()
    if report is None:
        raise AuditReviewNotFoundError("Audit review report not found")
    if report.report_status not in ALLOWED_DOWNLOAD_STATUSES:
        raise AuditReviewValidationError(
            "Audit review report PDF can only be downloaded after a report has been generated.",
            data={"report_id": str(report.report_id), "status": report.report_status},
        )

    job = report.job
    asset = report.asset or (job.asset if job is not None else None)
    scores_result = await db.execute(
        select(AuditReviewScore)
        .where(AuditReviewScore.job_id == report.job_id)
        .order_by(AuditReviewScore.sort_order.asc(), AuditReviewScore.check_code.asc())
    )
    findings_result = await db.execute(
        select(AuditReviewFinding)
        .where(AuditReviewFinding.job_id == report.job_id)
        .order_by(AuditReviewFinding.created_dt.asc(), AuditReviewFinding.finding_id.asc())
    )

    report_json = _as_dict(_sanitize_value(report.report_payload_json or {}))
    report_summary = _as_dict(_sanitize_value(report.report_summary_json or {}))
    review_scope = _as_dict(report_json.get("review_scope"))
    execution = _as_dict(report_json.get("execution_summary"))
    scores = list(scores_result.scalars().all())
    findings = list(findings_result.scalars().all())
    export_generated_dt = _utc_now()
    generated_dt = report_summary.get("generated_at") or _iso_datetime(report.created_dt)
    asset_uuid = getattr(asset, "asset_uuid", None) or report.asset_id
    asset_code = _asset_code(asset, report.asset_id)
    file_name = f"audit-trail-review-{_sanitize_filename_part(asset_code)}-{report.report_id}.pdf"

    return {
        "report": report,
        "job": job,
        "asset": asset,
        "report_json": report_json,
        "report_summary": report_summary,
        "review_scope": review_scope,
        "execution": execution,
        "scores": _score_rows(scores, report_json),
        "severity_summary": _severity_summary_rows(findings, report_json),
        "key_findings": _key_finding_rows(findings, report_json),
        "recommendations": _recommendations(report_json, report.report_markdown),
        "asset_name": _safe_str(getattr(asset, "asset_name", None) or _as_dict(report_json.get("asset")).get("asset_name")),
        "asset_code": asset_code,
        "asset_uuid": str(asset_uuid),
        "generated_dt": _safe_str(generated_dt),
        "export_generated_dt": export_generated_dt,
        "file_name": file_name,
        "report_id": str(report.report_id),
        "report_status": report.report_status,
        "veeva_instance_name": _safe_str(getattr(job, "veeva_instance_name", None) or review_scope.get("veeva_instance_name")),
        "veeva_app_name": _safe_str(getattr(job, "veeva_app_name", None) or review_scope.get("veeva_app_name")),
        "audit_trail_type": _safe_str(getattr(job, "audit_trail_type", None) or review_scope.get("audit_trail_type")),
        "review_period": (
            f"{_format_datetime(getattr(job, 'review_start_dt', None) or review_scope.get('review_start_dt'))} to "
            f"{_format_datetime(getattr(job, 'review_end_dt', None) or review_scope.get('review_end_dt'))}"
        ),
        "total_records_reviewed": _safe_int(
            execution.get("total_records_reviewed") or report_summary.get("total_records_reviewed")
        ),
        "overall_score": _safe_int(execution.get("overall_score") or report_summary.get("overall_score")),
        "rating": _safe_str(execution.get("rating") or report_summary.get("rating")),
        "review_job_id": _safe_str(getattr(job, "job_id", None)),
        "review_candidate_key": _safe_str(getattr(job, "review_candidate_key", None)),
        "trigger_mode": _safe_str(getattr(job, "trigger_mode", None)),
        "period_basis": _safe_str(getattr(job, "period_basis", None)),
        "requested_by": _safe_str(getattr(job, "requested_by", None)),
        "extraction_summary_rows": _extraction_summary_rows(
            _as_dict(_sanitize_value(getattr(job, "extraction_summary_json", {}) if job is not None else {}))
        ),
        "submitted_by": _safe_str(report.submitted_by),
        "submitted_dt": _format_datetime(report.submitted_dt),
        "reviewed_by": _safe_str(report.reviewed_by),
        "reviewed_dt": _format_datetime(report.reviewed_dt),
        "reviewer_comments": _safe_str(report.reviewer_comments),
        "submission_notes": _submission_notes(report),
    }


def _html_row(cells: list[Any], tag: str = "td") -> str:
    return "<tr>" + "".join(f"<{tag}>{escape(_safe_str(cell))}</{tag}>" for cell in cells) + "</tr>"


def _html_table(headers: list[str], rows: list[list[Any]]) -> str:
    body_rows = rows or [["N/A" for _ in headers]]
    return (
        "<table><thead>"
        + _html_row(headers, "th")
        + "</thead><tbody>"
        + "".join(_html_row(row) for row in body_rows)
        + "</tbody></table>"
    )


def render_audit_review_report_html(context: dict[str, Any]) -> str:
    score_rows = [
        [
            row.get("check_code"),
            row.get("check_name"),
            row.get("finding_count"),
            row.get("penalty_points"),
            row.get("status"),
        ]
        for row in context["scores"]
    ]
    finding_rows = [
        [
            row.get("severity"),
            row.get("check"),
            row.get("title"),
            row.get("source_record_count"),
            row.get("score_impact"),
        ]
        for row in context["key_findings"]
    ]
    recommendation_items = "".join(f"<li>{escape(_safe_str(item))}</li>" for item in context["recommendations"])
    if not recommendation_items:
        recommendation_items = "<li>N/A</li>"

    return f"""<!doctype html>
<html>
<head>
  <meta charset="utf-8" />
  <title>{escape(REPORT_TITLE)}</title>
  <style>
    body {{ color: #111827; font-family: Arial, sans-serif; margin: 32px; }}
    h1 {{ font-size: 24px; margin-bottom: 4px; }}
    h2 {{ border-bottom: 1px solid #d1d5db; font-size: 16px; margin-top: 28px; padding-bottom: 6px; }}
    table {{ border-collapse: collapse; margin-top: 10px; width: 100%; }}
    th, td {{ border: 1px solid #d1d5db; font-size: 12px; padding: 7px; text-align: left; vertical-align: top; }}
    th {{ background: #f3f4f6; }}
    .meta {{ color: #4b5563; font-size: 12px; }}
    .badge {{ border: 1px solid #9ca3af; border-radius: 999px; display: inline-block; font-size: 12px; padding: 4px 10px; }}
  </style>
</head>
<body>
  <p class="meta">{escape(APPLICATION_NAME)}</p>
  <h1>{escape(REPORT_TITLE)}</h1>
  <p><span class="badge">{escape(context["report_status"])}</span></p>
  {_html_table(["Generated date", "Report ID"], [[context["generated_dt"], context["report_id"]]])}
  <h2>1. Executive Summary</h2>
  {_html_table(["Field", "Value"], [
      ["Asset name", context["asset_name"]],
      ["Asset ID/code", f'{context["asset_code"]} / {context["asset_uuid"]}'],
      ["Veeva instance", context["veeva_instance_name"]],
      ["Veeva app", context["veeva_app_name"]],
      ["Audit trail type", context["audit_trail_type"]],
      ["Review period", context["review_period"]],
      ["Total records reviewed", context["total_records_reviewed"]],
      ["Overall compliance score", context["overall_score"]],
      ["Rating", context["rating"]],
  ])}
  <h2>2. Review Scope</h2>
  {_html_table(["Field", "Value"], [
      ["Review job ID", context["review_job_id"]],
      ["Review candidate key", context["review_candidate_key"]],
      ["Trigger mode", context["trigger_mode"]],
      ["Period basis", context["period_basis"]],
      ["Requested by", context["requested_by"]],
  ])}
  {_html_table(["Extraction summary", "Value"], context["extraction_summary_rows"])}
  <h2>3. 10-Point Checklist Score Summary</h2>
  {_html_table(["Check code", "Check name", "Findings", "Penalty", "Status"], score_rows)}
  <h2>4. Findings Summary</h2>
  {_html_table(["Severity", "Count"], context["severity_summary"])}
  <h2>5. Key Findings</h2>
  {_html_table(["Severity", "Check", "Finding title", "Source record count", "Score impact"], finding_rows)}
  <h2>6. Recommendations</h2>
  <ul>{recommendation_items}</ul>
  <h2>7. QA Review / Approval</h2>
  {_html_table(["Field", "Value"], [
      ["Approval status", context["report_status"]],
      ["Submitted by", context["submitted_by"]],
      ["Submitted date", context["submitted_dt"]],
      ["Submission notes", context["submission_notes"]],
      ["Reviewed by", context["reviewed_by"]],
      ["Reviewed date", context["reviewed_dt"]],
      ["Reviewer comments", context["reviewer_comments"]],
  ])}
  <h2>8. System Notes</h2>
  <ul>
    <li>This report is system-generated.</li>
    <li>Deterministic checks were used.</li>
    <li>Raw audit payload is not included in this report.</li>
    <li>Human QA/Compliance approval is required for final use unless status is APPROVED.</li>
  </ul>
</body>
</html>"""


def _pdf_paragraph(text: Any, style: Any) -> Any:
    from reportlab.platypus import Paragraph

    return Paragraph(escape(_safe_str(text)), style)


def _pdf_table(headers: list[str], rows: list[list[Any]], widths: list[float], styles: dict[str, Any]) -> Any:
    from reportlab.lib import colors
    from reportlab.platypus import Table, TableStyle

    table_rows = [[_pdf_paragraph(header, styles["table_header"]) for header in headers]]
    source_rows = rows or [["N/A" for _ in headers]]
    for row in source_rows:
        padded = [*row, *([""] * max(0, len(headers) - len(row)))]
        table_rows.append([_pdf_paragraph(cell, styles["table_cell"]) for cell in padded[: len(headers)]])

    table = Table(table_rows, colWidths=widths, repeatRows=1, hAlign="LEFT")
    table.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#e5e7eb")),
                ("TEXTCOLOR", (0, 0), (-1, 0), colors.HexColor("#111827")),
                ("GRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#cbd5e1")),
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("LEFTPADDING", (0, 0), (-1, -1), 6),
                ("RIGHTPADDING", (0, 0), (-1, -1), 6),
                ("TOPPADDING", (0, 0), (-1, -1), 5),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
            ]
        )
    )
    return table


def _draw_footer(canvas: Any, doc: Any, generated_dt: datetime) -> None:
    canvas.saveState()
    canvas.setFont("Helvetica", 8)
    canvas.setFillColorRGB(0.35, 0.38, 0.44)
    canvas.drawString(doc.leftMargin, 0.42 * 72, "Confidential")
    canvas.drawCentredString(doc.pagesize[0] / 2, 0.42 * 72, f"Generated {_safe_str(_iso_datetime(generated_dt))}")
    canvas.drawRightString(doc.pagesize[0] - doc.rightMargin, 0.42 * 72, f"Page {canvas.getPageNumber()}")
    canvas.restoreState()


def _build_pdf_bytes(context: dict[str, Any]) -> bytes:
    try:
        from reportlab.lib import colors
        from reportlab.lib.enums import TA_CENTER
        from reportlab.lib.pagesizes import LETTER
        from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
        from reportlab.lib.units import inch
        from reportlab.platypus import SimpleDocTemplate, Spacer
    except ImportError as exc:
        raise AuditReviewValidationError(
            "ReportLab is required for audit review PDF export. Install dependencies from requirements.txt.",
            data={"dependency": "reportlab"},
        ) from exc

    buffer = BytesIO()
    doc = SimpleDocTemplate(
        buffer,
        pagesize=LETTER,
        rightMargin=0.55 * inch,
        leftMargin=0.55 * inch,
        topMargin=0.55 * inch,
        bottomMargin=0.75 * inch,
        title=REPORT_TITLE,
        author=APPLICATION_NAME,
        pageCompression=0,
    )
    base = getSampleStyleSheet()
    styles = {
        "app": ParagraphStyle("App", parent=base["Normal"], textColor=colors.HexColor("#475569"), fontSize=9),
        "title": ParagraphStyle("Title", parent=base["Title"], fontSize=19, leading=24, alignment=TA_CENTER),
        "status": ParagraphStyle(
            "Status",
            parent=base["Normal"],
            alignment=TA_CENTER,
            borderColor=colors.HexColor("#94a3b8"),
            borderPadding=5,
            borderRadius=6,
            fontSize=10,
            leading=12,
        ),
        "section": ParagraphStyle(
            "Section",
            parent=base["Heading2"],
            fontSize=13,
            leading=16,
            spaceBefore=14,
            textColor=colors.HexColor("#0f172a"),
        ),
        "table_header": ParagraphStyle("TableHeader", parent=base["Normal"], fontSize=8, leading=10, fontName="Helvetica-Bold"),
        "table_cell": ParagraphStyle("TableCell", parent=base["Normal"], fontSize=8, leading=10),
        "note": ParagraphStyle("Note", parent=base["Normal"], fontSize=9, leading=12),
    }

    content: list[Any] = [
        _pdf_paragraph(APPLICATION_NAME, styles["app"]),
        _pdf_paragraph(REPORT_TITLE, styles["title"]),
        _pdf_paragraph(context["report_status"], styles["status"]),
        Spacer(1, 8),
        _pdf_table(
            ["Generated date", "Report ID"],
            [[context["generated_dt"], context["report_id"]]],
            [2.2 * inch, 4.2 * inch],
            styles,
        ),
        _pdf_paragraph("1. Executive Summary", styles["section"]),
        _pdf_table(
            ["Field", "Value"],
            [
                ["Asset name", context["asset_name"]],
                ["Asset ID/code", f'{context["asset_code"]} / {context["asset_uuid"]}'],
                ["Veeva instance", context["veeva_instance_name"]],
                ["Veeva app", context["veeva_app_name"]],
                ["Audit trail type", context["audit_trail_type"]],
                ["Review period", context["review_period"]],
                ["Total records reviewed", context["total_records_reviewed"]],
                ["Overall compliance score", context["overall_score"]],
                ["Rating", context["rating"]],
            ],
            [2.0 * inch, 4.4 * inch],
            styles,
        ),
        _pdf_paragraph("2. Review Scope", styles["section"]),
        _pdf_table(
            ["Field", "Value"],
            [
                ["Review job ID", context["review_job_id"]],
                ["Review candidate key", context["review_candidate_key"]],
                ["Trigger mode", context["trigger_mode"]],
                ["Period basis", context["period_basis"]],
                ["Requested by", context["requested_by"]],
            ],
            [2.0 * inch, 4.4 * inch],
            styles,
        ),
        Spacer(1, 6),
        _pdf_table(["Extraction summary", "Value"], context["extraction_summary_rows"], [2.0 * inch, 4.4 * inch], styles),
        _pdf_paragraph("3. 10-Point Checklist Score Summary", styles["section"]),
        _pdf_table(
            ["Check code", "Check name", "Findings", "Penalty", "Status"],
            [
                [
                    row.get("check_code"),
                    row.get("check_name"),
                    row.get("finding_count"),
                    row.get("penalty_points"),
                    row.get("status"),
                ]
                for row in context["scores"]
            ],
            [1.45 * inch, 2.45 * inch, 0.75 * inch, 0.75 * inch, 1.0 * inch],
            styles,
        ),
        _pdf_paragraph("4. Findings Summary", styles["section"]),
        _pdf_table(["Severity", "Count"], context["severity_summary"], [2.0 * inch, 1.0 * inch], styles),
        _pdf_paragraph("5. Key Findings", styles["section"]),
        _pdf_table(
            ["Severity", "Check", "Finding title", "Source record count", "Score impact"],
            [
                [
                    row.get("severity"),
                    row.get("check"),
                    row.get("title"),
                    row.get("source_record_count"),
                    row.get("score_impact"),
                ]
                for row in context["key_findings"]
            ],
            [0.85 * inch, 1.25 * inch, 2.55 * inch, 0.95 * inch, 0.8 * inch],
            styles,
        ),
        _pdf_paragraph("6. Recommendations", styles["section"]),
    ]

    recommendations = context["recommendations"] or ["N/A"]
    for recommendation in recommendations:
        content.append(_pdf_paragraph(f"- {recommendation}", styles["note"]))

    content.extend(
        [
            _pdf_paragraph("7. QA Review / Approval", styles["section"]),
            _pdf_table(
                ["Field", "Value"],
                [
                    ["Approval status", context["report_status"]],
                    ["Submitted by", context["submitted_by"]],
                    ["Submitted date", context["submitted_dt"]],
                    ["Submission notes", context["submission_notes"]],
                    ["Reviewed by", context["reviewed_by"]],
                    ["Reviewed date", context["reviewed_dt"]],
                    ["Reviewer comments", context["reviewer_comments"]],
                ],
                [2.0 * inch, 4.4 * inch],
                styles,
            ),
            _pdf_paragraph("8. System Notes", styles["section"]),
            _pdf_paragraph("- This report is system-generated.", styles["note"]),
            _pdf_paragraph("- Deterministic checks were used.", styles["note"]),
            _pdf_paragraph("- Raw audit payload is not included in this report.", styles["note"]),
            _pdf_paragraph(
                "- Human QA/Compliance approval is required for final use unless status is APPROVED.",
                styles["note"],
            ),
        ]
    )

    export_generated_dt = context["export_generated_dt"]
    doc.build(
        content,
        onFirstPage=lambda canvas, document: _draw_footer(canvas, document, export_generated_dt),
        onLaterPages=lambda canvas, document: _draw_footer(canvas, document, export_generated_dt),
    )
    return buffer.getvalue()


async def build_audit_review_report_pdf(db: AsyncSession, report_id: uuid.UUID) -> AuditReviewPdfDownload:
    context = await _load_export_context(db, report_id)
    return AuditReviewPdfDownload(
        file_name=context["file_name"],
        media_type=PDF_MEDIA_TYPE,
        content=_build_pdf_bytes(context),
    )


async def build_audit_review_report_html_preview(db: AsyncSession, report_id: uuid.UUID) -> str:
    context = await _load_export_context(db, report_id)
    return render_audit_review_report_html(context)

import uuid
from collections import Counter
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.models.asset import Asset
from app.models.audit_review_finding import AuditReviewFinding
from app.models.audit_review_job import AuditReviewJob
from app.models.audit_review_report import AuditReviewReport
from app.models.audit_review_score import AuditReviewScore
from app.models.audit_trail_record import AuditTrailRecord
from app.schemas.audit_review_schema import (
    AUDIT_REVIEW_REPORT_STATUS_APPROVED,
    AUDIT_REVIEW_REPORT_STATUS_DRAFT,
    AUDIT_REVIEW_REPORT_STATUS_REJECTED,
    AUDIT_REVIEW_REPORT_STATUS_SUPERSEDED,
    AUDIT_REVIEW_REPORT_STATUS_UNDER_REVIEW,
    AUDIT_REVIEW_STATUS_ANALYZED,
    AUDIT_REVIEW_STATUS_REPORT_DRAFTED,
    AUDIT_REVIEW_STATUS_REPORT_GENERATING,
    AuditReviewReportDetailResponse,
    AuditReviewReportGenerateResponse,
    AuditReviewReportListItem,
    AuditReviewReportReviewDecisionRequest,
    AuditReviewReportSubmitReviewRequest,
)
from app.services.audit_review_scoring_service import OVERALL_CHECK_CODE
from app.services.audit_review_service import AuditReviewNotFoundError, AuditReviewValidationError


REPORTABLE_STATUSES = {AUDIT_REVIEW_STATUS_ANALYZED, AUDIT_REVIEW_STATUS_REPORT_DRAFTED}
REPORT_TITLE = "Veeva Audit Trail Periodic Review Report"
FINDING_SEVERITY_ORDER = {"CRITICAL": 0, "HIGH": 1, "MEDIUM": 2, "LOW": 3}
KEY_FINDINGS_LIMIT = 20

RECOMMENDATIONS = [
    "Review HIGH severity findings before approval.",
    "Verify off-hours activity with business justification.",
    "Confirm permission/access changes were authorized.",
]
SYSTEM_NOTES = [
    "This is a system-generated draft report.",
    "Deterministic checks were used for scoring.",
    "Human QA/Compliance review is required before final approval.",
]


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


def _safe_str(value: Any, fallback: str = "") -> str:
    if value is None:
        return fallback
    text = str(value).strip()
    return text or fallback


def _safe_int(value: Any, fallback: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return fallback


def _markdown_cell(value: Any) -> str:
    text = _safe_str(value, "N/A")
    return text.replace("|", "\\|").replace("\r", " ").replace("\n", " ")


async def _require_asset(db: AsyncSession, asset_id: uuid.UUID) -> Asset:
    result = await db.execute(select(Asset).where(Asset.asset_uuid == asset_id))
    asset = result.scalars().first()
    if asset is None:
        raise AuditReviewNotFoundError("Asset not found")
    return asset


async def _require_job(db: AsyncSession, job_id: uuid.UUID) -> AuditReviewJob:
    result = await db.execute(
        select(AuditReviewJob)
        .options(selectinload(AuditReviewJob.asset))
        .where(AuditReviewJob.job_id == job_id)
    )
    job = result.scalars().first()
    if job is None:
        raise AuditReviewNotFoundError("Audit review job not found")
    return job


async def _require_report(db: AsyncSession, report_id: uuid.UUID) -> AuditReviewReport:
    result = await db.execute(select(AuditReviewReport).where(AuditReviewReport.report_id == report_id))
    report = result.scalars().first()
    if report is None:
        raise AuditReviewNotFoundError("Audit review report not found")
    return report


async def _latest_report_for_job(db: AsyncSession, job_id: uuid.UUID) -> AuditReviewReport | None:
    result = await db.execute(
        select(AuditReviewReport)
        .where(AuditReviewReport.job_id == job_id)
        .order_by(AuditReviewReport.created_dt.desc(), AuditReviewReport.report_id.desc())
        .limit(1)
    )
    return result.scalars().first()


def _append_approval_history(
    existing: dict[str, Any] | None,
    entry: dict[str, Any],
) -> dict[str, Any]:
    decision = dict(existing or {})
    history = decision.get("history")
    if not isinstance(history, list):
        history = []
    decision["history"] = [*history, entry]
    return decision


def _set_report_summary_status(report: AuditReviewReport, status_value: str, changed_at: datetime) -> None:
    summary = dict(report.report_summary_json or {})
    summary["status"] = status_value
    summary["approval_status"] = status_value
    summary["status_changed_at"] = _iso_datetime(changed_at)
    summary["submitted_by"] = report.submitted_by
    summary["submitted_dt"] = _iso_datetime(report.submitted_dt)
    summary["reviewed_by"] = report.reviewed_by
    summary["reviewed_dt"] = _iso_datetime(report.reviewed_dt)
    summary["reviewer_comments"] = report.reviewer_comments
    report.report_summary_json = summary


async def _sync_job_report_summary_if_latest(
    db: AsyncSession,
    job: AuditReviewJob,
    report: AuditReviewReport,
) -> None:
    latest_report = await _latest_report_for_job(db, job.job_id)
    if latest_report is None or latest_report.report_id != report.report_id:
        return

    job.report_summary_json = dict(report.report_summary_json or {})
    job.modified_by = report.modified_by
    job.modified_dt = report.modified_dt


async def _count_records(db: AsyncSession, job_id: uuid.UUID) -> int:
    result = await db.execute(
        select(func.count(AuditTrailRecord.record_id)).where(AuditTrailRecord.job_id == job_id)
    )
    return int(result.scalar_one() or 0)


async def _load_findings_with_traceability(
    db: AsyncSession,
    job_id: uuid.UUID,
) -> list[tuple[AuditReviewFinding, str | None]]:
    result = await db.execute(
        select(AuditReviewFinding, AuditTrailRecord.source_record_key)
        .outerjoin(AuditTrailRecord, AuditReviewFinding.primary_record_id == AuditTrailRecord.record_id)
        .where(AuditReviewFinding.job_id == job_id)
        .order_by(AuditReviewFinding.created_dt.asc(), AuditReviewFinding.finding_id.asc())
    )
    rows = list(result.all())
    return sorted(
        rows,
        key=lambda row: (
            FINDING_SEVERITY_ORDER.get(_safe_str(row[0].severity, "LOW").upper(), 99),
            row[0].created_dt,
            str(row[0].finding_id),
        ),
    )


async def _load_scores(db: AsyncSession, job_id: uuid.UUID) -> list[AuditReviewScore]:
    result = await db.execute(
        select(AuditReviewScore)
        .where(AuditReviewScore.job_id == job_id)
        .order_by(AuditReviewScore.sort_order.asc(), AuditReviewScore.check_code.asc())
    )
    return list(result.scalars().all())


def _overall_score_and_rating(
    job: AuditReviewJob,
    scores: list[AuditReviewScore],
) -> tuple[int, str]:
    overall_row = next((score for score in scores if score.check_code == OVERALL_CHECK_CODE), None)
    analysis_summary = job.analysis_summary_json or {}
    overall_score = (
        overall_row.overall_score
        if overall_row is not None and overall_row.overall_score is not None
        else _safe_int(analysis_summary.get("overall_score"), 0)
    )
    rating = (
        overall_row.rating
        if overall_row is not None and overall_row.rating
        else _safe_str(analysis_summary.get("rating"), "CRITICAL_RISK")
    )
    return int(overall_score), rating


def _severity_counts(findings: list[tuple[AuditReviewFinding, str | None]]) -> dict[str, int]:
    counter = Counter(_safe_str(finding.severity, "LOW").upper() for finding, _ in findings)
    return {
        "critical": int(counter.get("CRITICAL", 0)),
        "high": int(counter.get("HIGH", 0)),
        "medium": int(counter.get("MEDIUM", 0)),
        "low": int(counter.get("LOW", 0)),
    }


def _check_summary(scores: list[AuditReviewScore]) -> list[dict[str, Any]]:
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


def _key_findings(findings: list[tuple[AuditReviewFinding, str | None]]) -> list[dict[str, Any]]:
    key_findings: list[dict[str, Any]] = []
    for finding, source_record_key in findings[:KEY_FINDINGS_LIMIT]:
        traceability = {
            "record_id": str(finding.primary_record_id) if finding.primary_record_id else None,
            "source_record_key": source_record_key,
        }
        key_findings.append(
            {
                "check_code": finding.check_code,
                "severity": _safe_str(finding.severity, "LOW").upper(),
                "finding_title": finding.finding_title or finding.title or finding.check_name,
                "finding_summary": finding.finding_summary or finding.description or "",
                "source_record_count": finding.source_record_count,
                "traceability": traceability,
            }
        )
    return key_findings


def _report_summary(
    report_json: dict[str, Any],
    *,
    generated_at: datetime,
) -> dict[str, Any]:
    execution_summary = report_json["execution_summary"]
    return {
        "title": report_json["title"],
        "generated_at": _iso_datetime(generated_at),
        "status": AUDIT_REVIEW_REPORT_STATUS_DRAFT,
        "total_records_reviewed": execution_summary["total_records_reviewed"],
        "total_findings": execution_summary["total_findings"],
        "overall_score": execution_summary["overall_score"],
        "rating": execution_summary["rating"],
        "finding_summary": report_json["finding_summary"],
        "approval_status": AUDIT_REVIEW_REPORT_STATUS_DRAFT,
        "submitted_by": None,
        "submitted_dt": None,
        "reviewed_by": None,
        "reviewed_dt": None,
        "reviewer_comments": None,
    }


def _build_report_json(
    job: AuditReviewJob,
    *,
    total_records_reviewed: int,
    findings: list[tuple[AuditReviewFinding, str | None]],
    scores: list[AuditReviewScore],
    overall_score: int,
    rating: str,
) -> dict[str, Any]:
    asset = job.asset
    finding_summary = _severity_counts(findings)
    return {
        "title": REPORT_TITLE,
        "asset": {
            "asset_id": str(job.asset_id),
            "asset_name": asset.asset_name if asset is not None else None,
        },
        "review_scope": {
            "job_id": str(job.job_id),
            "audit_trail_type": job.audit_trail_type,
            "review_start_dt": _iso_datetime(job.review_start_dt),
            "review_end_dt": _iso_datetime(job.review_end_dt),
            "veeva_instance_name": job.veeva_instance_name,
            "veeva_app_name": job.veeva_app_name,
        },
        "execution_summary": {
            "total_records_reviewed": total_records_reviewed,
            "total_findings": len(findings),
            "overall_score": overall_score,
            "rating": rating,
        },
        "finding_summary": finding_summary,
        "check_summary": _check_summary(scores),
        "key_findings": _key_findings(findings),
        "recommendations": RECOMMENDATIONS,
        "system_notes": SYSTEM_NOTES,
    }


def _format_traceability(finding: dict[str, Any]) -> str:
    traceability = finding.get("traceability") or {}
    record_id = traceability.get("record_id")
    source_record_key = traceability.get("source_record_key")
    parts = []
    if record_id:
        parts.append(f"record_id={record_id}")
    if source_record_key:
        parts.append(f"source_record_key={source_record_key}")
    return "; ".join(parts) if parts else "traceability unavailable"


def _build_report_markdown(report_json: dict[str, Any], job: AuditReviewJob) -> str:
    asset = report_json["asset"]
    scope = report_json["review_scope"]
    execution = report_json["execution_summary"]

    lines = [
        f"# {REPORT_TITLE}",
        "",
        "## 1. Executive Summary",
        f"- Asset: {_safe_str(asset.get('asset_name'), 'N/A')} ({_safe_str(asset.get('asset_id'), 'N/A')})",
        f"- Review Period: {_safe_str(scope.get('review_start_dt'), 'N/A')} to {_safe_str(scope.get('review_end_dt'), 'N/A')}",
        f"- Audit Trail Type: {_safe_str(scope.get('audit_trail_type'), 'N/A')}",
        f"- Total Records Reviewed: {execution['total_records_reviewed']}",
        f"- Overall Compliance Score: {execution['overall_score']}",
        f"- Rating: {execution['rating']}",
        "",
        "## 2. Review Scope",
        f"- Veeva Instance: {_safe_str(scope.get('veeva_instance_name'), 'N/A')}",
        f"- Veeva App: {_safe_str(scope.get('veeva_app_name'), 'N/A')}",
        f"- Review Start: {_safe_str(scope.get('review_start_dt'), 'N/A')}",
        f"- Review End: {_safe_str(scope.get('review_end_dt'), 'N/A')}",
        f"- Trigger Mode: {_safe_str(job.trigger_mode, 'N/A')}",
        "",
        "## 3. Compliance Score Summary",
        "| Check | Findings | Penalty | Status |",
        "| --- | ---: | ---: | --- |",
    ]

    for check in report_json["check_summary"]:
        lines.append(
            "| "
            f"{_markdown_cell(check.get('check_name'))} | "
            f"{_markdown_cell(check.get('finding_count'))} | "
            f"{_markdown_cell(check.get('penalty_points'))} | "
            f"{_markdown_cell(check.get('status'))} |"
        )

    lines.extend(
        [
            "",
            "## 4. Findings Summary",
            "| Severity | Count |",
            "| --- | ---: |",
        ]
    )
    for severity in ("critical", "high", "medium", "low"):
        lines.append(f"| {severity.upper()} | {report_json['finding_summary'].get(severity, 0)} |")

    lines.extend(["", "## 5. Key Findings"])
    key_findings = report_json["key_findings"]
    if not key_findings:
        lines.append("- No findings were identified by deterministic checks.")
    else:
        for severity in ("CRITICAL", "HIGH", "MEDIUM", "LOW"):
            severity_findings = [finding for finding in key_findings if finding.get("severity") == severity]
            if not severity_findings:
                continue
            lines.extend(["", f"### {severity}"])
            for finding in severity_findings:
                title = _safe_str(finding.get("finding_title"), "Finding")
                summary = _safe_str(finding.get("finding_summary"), "No summary provided.")
                traceability = _format_traceability(finding)
                lines.append(
                    f"- **{_markdown_cell(finding.get('check_code'))}**: {title}. "
                    f"{summary} Source record count: {finding.get('source_record_count', 1)}. "
                    f"Traceability: {traceability}."
                )

    lines.extend(
        [
            "",
            "## 6. Recommendations",
            *[f"- {recommendation}" for recommendation in report_json["recommendations"]],
            "",
            "## 7. Reviewer Notes",
            "Pending QA / Compliance review.",
            "",
            "## 8. System Notes",
            "- Draft only.",
            "- AI was not used to generate this report.",
            "- Human review required before approval.",
        ]
    )
    return "\n".join(lines)


def _build_generate_response(report: AuditReviewReport) -> AuditReviewReportGenerateResponse:
    summary = report.report_summary_json or {}
    return AuditReviewReportGenerateResponse(
        report_id=report.report_id,
        job_id=report.job_id,
        asset_id=report.asset_id,
        status=report.report_status,
        overall_score=_safe_int(summary.get("overall_score"), 0),
        rating=_safe_str(summary.get("rating"), "CRITICAL_RISK"),
        report_summary=summary,
        submitted_by=report.submitted_by,
        submitted_dt=report.submitted_dt,
        reviewed_by=report.reviewed_by,
        reviewed_dt=report.reviewed_dt,
        reviewer_comments=report.reviewer_comments,
        approval_decision_json=report.approval_decision_json,
    )


def _build_detail_response(report: AuditReviewReport) -> AuditReviewReportDetailResponse:
    summary = report.report_summary_json or {}
    return AuditReviewReportDetailResponse(
        report_id=report.report_id,
        job_id=report.job_id,
        asset_id=report.asset_id,
        status=report.report_status,
        overall_score=_safe_int(summary.get("overall_score"), None),
        rating=summary.get("rating"),
        report_summary=summary,
        report_json=report.report_payload_json or {},
        report_markdown=report.report_markdown or "",
        submitted_by=report.submitted_by,
        submitted_dt=report.submitted_dt,
        reviewed_by=report.reviewed_by,
        reviewed_dt=report.reviewed_dt,
        reviewer_comments=report.reviewer_comments,
        approval_decision_json=report.approval_decision_json,
        created_dt=report.created_dt,
        modified_dt=report.modified_dt,
    )


def _build_list_item(report: AuditReviewReport) -> AuditReviewReportListItem:
    summary = report.report_summary_json or {}
    return AuditReviewReportListItem(
        report_id=report.report_id,
        job_id=report.job_id,
        asset_id=report.asset_id,
        status=report.report_status,
        overall_score=_safe_int(summary.get("overall_score"), None),
        rating=summary.get("rating"),
        report_summary=summary,
        submitted_by=report.submitted_by,
        submitted_dt=report.submitted_dt,
        reviewed_by=report.reviewed_by,
        reviewed_dt=report.reviewed_dt,
        reviewer_comments=report.reviewer_comments,
        approval_decision_json=report.approval_decision_json,
        created_dt=report.created_dt,
        modified_dt=report.modified_dt,
    )


async def generate_audit_review_report(
    db: AsyncSession,
    job_id: uuid.UUID,
) -> AuditReviewReportGenerateResponse:
    job = await _require_job(db, job_id)
    if job.status not in REPORTABLE_STATUSES:
        raise AuditReviewValidationError(
            "Audit review report can only be generated when job status is ANALYZED or REPORT_DRAFTED.",
            data={"job_id": str(job.job_id), "status": job.status},
        )

    approved_report_result = await db.execute(
        select(AuditReviewReport.report_id).where(
            AuditReviewReport.job_id == job.job_id,
            AuditReviewReport.report_status == AUDIT_REVIEW_REPORT_STATUS_APPROVED,
        )
    )
    approved_report_id = approved_report_result.scalars().first()
    if approved_report_id is not None:
        raise AuditReviewValidationError(
            "Audit review report regeneration is blocked because an approved report already exists for this job.",
            data={"job_id": str(job.job_id), "approved_report_id": str(approved_report_id)},
        )

    total_records_reviewed = await _count_records(db, job.job_id)
    findings = await _load_findings_with_traceability(db, job.job_id)
    scores = await _load_scores(db, job.job_id)
    if not scores:
        raise AuditReviewValidationError(
            "Audit review report requires score rows from analysis.",
            data={"job_id": str(job.job_id), "status": job.status},
        )

    overall_score, rating = _overall_score_and_rating(job, scores)

    started_at = _utc_now()
    job.status = AUDIT_REVIEW_STATUS_REPORT_GENERATING
    job.error_message = None
    job.modified_dt = started_at
    await db.commit()

    report_json = _build_report_json(
        job,
        total_records_reviewed=total_records_reviewed,
        findings=findings,
        scores=scores,
        overall_score=overall_score,
        rating=rating,
    )
    report_markdown = _build_report_markdown(report_json, job)
    generated_at = _utc_now()
    report_summary = _report_summary(report_json, generated_at=generated_at)

    existing_drafts_result = await db.execute(
        select(AuditReviewReport).where(
            AuditReviewReport.job_id == job.job_id,
            AuditReviewReport.report_status == AUDIT_REVIEW_REPORT_STATUS_DRAFT,
        )
    )
    for existing_draft in existing_drafts_result.scalars().all():
        superseded_summary = dict(existing_draft.report_summary_json or {})
        superseded_summary["status"] = AUDIT_REVIEW_REPORT_STATUS_SUPERSEDED
        superseded_summary["approval_status"] = AUDIT_REVIEW_REPORT_STATUS_SUPERSEDED
        superseded_summary["superseded_at"] = _iso_datetime(generated_at)
        existing_draft.report_status = AUDIT_REVIEW_REPORT_STATUS_SUPERSEDED
        existing_draft.report_summary_json = superseded_summary
        existing_draft.modified_by = job.requested_by
        existing_draft.modified_dt = generated_at

    report = AuditReviewReport(
        job_id=job.job_id,
        asset_id=job.asset_id,
        report_status=AUDIT_REVIEW_REPORT_STATUS_DRAFT,
        report_summary_json=report_summary,
        report_payload_json=report_json,
        report_markdown=report_markdown,
        file_path=None,
        created_by=job.requested_by,
        created_dt=generated_at,
        modified_by=job.requested_by,
        modified_dt=generated_at,
    )
    db.add(report)

    job.status = AUDIT_REVIEW_STATUS_REPORT_DRAFTED
    job.report_summary_json = report_summary
    job.error_message = None
    job.completed_at = generated_at
    job.modified_dt = generated_at
    job.modified_by = job.requested_by
    await db.commit()

    return _build_generate_response(report)


async def get_audit_review_report(
    db: AsyncSession,
    report_id: uuid.UUID,
) -> AuditReviewReportDetailResponse:
    report = await _require_report(db, report_id)
    return _build_detail_response(report)


async def submit_audit_review_report_for_review(
    db: AsyncSession,
    report_id: uuid.UUID,
    payload: AuditReviewReportSubmitReviewRequest,
) -> AuditReviewReportListItem:
    report = await _require_report(db, report_id)
    if report.report_status != AUDIT_REVIEW_REPORT_STATUS_DRAFT:
        raise AuditReviewValidationError(
            "Only DRAFT audit review reports can be submitted for QA review.",
            data={"report_id": str(report.report_id), "status": report.report_status},
        )

    job = await _require_job(db, report.job_id)
    submitted_at = _utc_now()
    decision_entry = {
        "action": "SUBMITTED_FOR_REVIEW",
        "submitted_by": payload.submitted_by,
        "submitted_dt": _iso_datetime(submitted_at),
        "submission_notes": payload.submission_notes,
    }
    decision = _append_approval_history(report.approval_decision_json, decision_entry)
    decision["submission"] = decision_entry

    report.report_status = AUDIT_REVIEW_REPORT_STATUS_UNDER_REVIEW
    report.submitted_by = payload.submitted_by
    report.submitted_dt = submitted_at
    report.reviewed_by = None
    report.reviewed_dt = None
    report.reviewer_comments = None
    report.approval_decision_json = decision
    report.modified_by = payload.submitted_by
    report.modified_dt = submitted_at
    _set_report_summary_status(report, AUDIT_REVIEW_REPORT_STATUS_UNDER_REVIEW, submitted_at)
    await _sync_job_report_summary_if_latest(db, job, report)
    await db.commit()

    return _build_list_item(report)


async def approve_audit_review_report(
    db: AsyncSession,
    report_id: uuid.UUID,
    payload: AuditReviewReportReviewDecisionRequest,
) -> AuditReviewReportListItem:
    report = await _require_report(db, report_id)
    if report.report_status != AUDIT_REVIEW_REPORT_STATUS_UNDER_REVIEW:
        raise AuditReviewValidationError(
            "Only UNDER_REVIEW audit review reports can be approved.",
            data={"report_id": str(report.report_id), "status": report.report_status},
        )

    job = await _require_job(db, report.job_id)
    reviewed_at = _utc_now()
    decision_entry = {
        "action": "APPROVED",
        "reviewed_by": payload.reviewed_by,
        "reviewed_dt": _iso_datetime(reviewed_at),
        "reviewer_comments": payload.reviewer_comments,
    }
    decision = _append_approval_history(report.approval_decision_json, decision_entry)
    decision["decision"] = decision_entry

    report.report_status = AUDIT_REVIEW_REPORT_STATUS_APPROVED
    report.reviewed_by = payload.reviewed_by
    report.reviewed_dt = reviewed_at
    report.reviewer_comments = payload.reviewer_comments
    report.approval_decision_json = decision
    report.modified_by = payload.reviewed_by
    report.modified_dt = reviewed_at
    _set_report_summary_status(report, AUDIT_REVIEW_REPORT_STATUS_APPROVED, reviewed_at)
    await _sync_job_report_summary_if_latest(db, job, report)
    await db.commit()

    return _build_list_item(report)


async def reject_audit_review_report(
    db: AsyncSession,
    report_id: uuid.UUID,
    payload: AuditReviewReportReviewDecisionRequest,
) -> AuditReviewReportListItem:
    report = await _require_report(db, report_id)
    if report.report_status != AUDIT_REVIEW_REPORT_STATUS_UNDER_REVIEW:
        raise AuditReviewValidationError(
            "Only UNDER_REVIEW audit review reports can be rejected.",
            data={"report_id": str(report.report_id), "status": report.report_status},
        )

    job = await _require_job(db, report.job_id)
    reviewed_at = _utc_now()
    decision_entry = {
        "action": "REJECTED",
        "reviewed_by": payload.reviewed_by,
        "reviewed_dt": _iso_datetime(reviewed_at),
        "reviewer_comments": payload.reviewer_comments,
    }
    decision = _append_approval_history(report.approval_decision_json, decision_entry)
    decision["decision"] = decision_entry

    report.report_status = AUDIT_REVIEW_REPORT_STATUS_REJECTED
    report.reviewed_by = payload.reviewed_by
    report.reviewed_dt = reviewed_at
    report.reviewer_comments = payload.reviewer_comments
    report.approval_decision_json = decision
    report.modified_by = payload.reviewed_by
    report.modified_dt = reviewed_at
    _set_report_summary_status(report, AUDIT_REVIEW_REPORT_STATUS_REJECTED, reviewed_at)
    await _sync_job_report_summary_if_latest(db, job, report)
    await db.commit()

    return _build_list_item(report)


async def list_audit_review_reports_for_asset(
    db: AsyncSession,
    asset_id: uuid.UUID,
) -> list[AuditReviewReportListItem]:
    await _require_asset(db, asset_id)
    result = await db.execute(
        select(AuditReviewReport)
        .where(AuditReviewReport.asset_id == asset_id)
        .order_by(AuditReviewReport.created_dt.desc(), AuditReviewReport.report_id.desc())
    )
    return [_build_list_item(report) for report in result.scalars().all()]

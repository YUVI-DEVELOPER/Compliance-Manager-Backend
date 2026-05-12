from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from app.models.audit_review_job import AuditReviewJob
from app.models.audit_review_score import AuditReviewScore
from app.services.audit_review_checks_service import AuditCheckResult


OVERALL_CHECK_CODE = "OVERALL"
OVERALL_CHECK_NAME = "Overall Compliance Score"
SCORE_STATUS_SCORED = "SCORED"
SCORE_STATUS_PASS = "PASS"
SCORE_STATUS_REVIEW_REQUIRED = "REVIEW_REQUIRED"
SCORE_STATUS_NOT_APPLICABLE = "NOT_APPLICABLE"


@dataclass(frozen=True)
class ScoreBreakdownItem:
    check_code: str
    check_name: str
    finding_count: int
    penalty_per_finding: int
    penalty_cap: int
    raw_penalty: int
    applied_penalty: int
    applicable_record_count: int
    source_record_count: int
    score_status: str
    sort_order: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "check_code": self.check_code,
            "check_name": self.check_name,
            "finding_count": self.finding_count,
            "penalty_per_finding": self.penalty_per_finding,
            "penalty_cap": self.penalty_cap,
            "raw_penalty": self.raw_penalty,
            "applied_penalty": self.applied_penalty,
            "applicable_record_count": self.applicable_record_count,
            "source_record_count": self.source_record_count,
            "score_status": self.score_status,
            "sort_order": self.sort_order,
        }


@dataclass(frozen=True)
class AuditScoringResult:
    overall_score: int
    rating: str
    total_records_analyzed: int
    total_findings: int
    finding_counts_by_severity: dict[str, int]
    score_breakdown: list[ScoreBreakdownItem]

    @property
    def total_raw_penalty(self) -> int:
        return sum(item.raw_penalty for item in self.score_breakdown)

    @property
    def total_applied_penalty(self) -> int:
        return sum(item.applied_penalty for item in self.score_breakdown)

    def summary_dict(self) -> dict[str, Any]:
        return {
            "overall_score": self.overall_score,
            "rating": self.rating,
            "total_records_analyzed": self.total_records_analyzed,
            "total_findings": self.total_findings,
            "finding_counts_by_severity": self.finding_counts_by_severity,
            "score_breakdown": [item.to_dict() for item in self.score_breakdown],
            "total_raw_penalty": self.total_raw_penalty,
            "total_applied_penalty": self.total_applied_penalty,
        }


def rating_for_score(score: int) -> str:
    if score >= 90:
        return "COMPLIANT"
    if score >= 75:
        return "MINOR_FINDINGS"
    if score >= 60:
        return "MAJOR_FINDINGS"
    return "CRITICAL_RISK"


def _score_status_for_result(result: AuditCheckResult) -> str:
    if result.findings:
        return SCORE_STATUS_REVIEW_REQUIRED
    if result.applicable_record_count == 0:
        return SCORE_STATUS_NOT_APPLICABLE
    return SCORE_STATUS_PASS


def calculate_audit_review_score(
    check_results: list[AuditCheckResult],
    *,
    total_records_analyzed: int,
) -> AuditScoringResult:
    breakdown: list[ScoreBreakdownItem] = []
    severity_counts = {"HIGH": 0, "MEDIUM": 0, "LOW": 0}

    for result in check_results:
        definition = result.definition
        finding_count = len(result.findings)
        raw_penalty = finding_count * definition.penalty_per_finding
        applied_penalty = min(raw_penalty, definition.penalty_cap)
        breakdown.append(
            ScoreBreakdownItem(
                check_code=definition.check_code,
                check_name=definition.check_name,
                finding_count=finding_count,
                penalty_per_finding=definition.penalty_per_finding,
                penalty_cap=definition.penalty_cap,
                raw_penalty=raw_penalty,
                applied_penalty=applied_penalty,
                applicable_record_count=result.applicable_record_count,
                source_record_count=total_records_analyzed,
                score_status=_score_status_for_result(result),
                sort_order=definition.sort_order,
            )
        )

        for finding in result.findings:
            severity_counts[finding.severity] = severity_counts.get(finding.severity, 0) + 1

    total_findings = sum(item.finding_count for item in breakdown)
    overall_score = max(0, 100 - sum(item.applied_penalty for item in breakdown))
    return AuditScoringResult(
        overall_score=overall_score,
        rating=rating_for_score(overall_score),
        total_records_analyzed=total_records_analyzed,
        total_findings=total_findings,
        finding_counts_by_severity=severity_counts,
        score_breakdown=breakdown,
    )


def build_score_models(
    job: AuditReviewJob,
    scoring_result: AuditScoringResult,
    *,
    created_dt: datetime,
) -> list[AuditReviewScore]:
    score_rows: list[AuditReviewScore] = []
    for item in scoring_result.score_breakdown:
        score_rows.append(
            AuditReviewScore(
                job_id=job.job_id,
                asset_id=job.asset_id,
                check_code=item.check_code,
                check_name=item.check_name,
                overall_score=None,
                rating=None,
                score_status=item.score_status,
                source_record_count=item.source_record_count,
                finding_count=item.finding_count,
                penalty_per_finding=item.penalty_per_finding,
                penalty_cap=item.penalty_cap,
                raw_penalty=item.raw_penalty,
                applied_penalty=item.applied_penalty,
                sort_order=item.sort_order,
                scoring_summary_json=item.to_dict(),
                created_by=job.requested_by,
                created_dt=created_dt,
                modified_by=job.requested_by,
                modified_dt=created_dt,
            )
        )

    score_rows.append(
        AuditReviewScore(
            job_id=job.job_id,
            asset_id=job.asset_id,
            check_code=OVERALL_CHECK_CODE,
            check_name=OVERALL_CHECK_NAME,
            overall_score=scoring_result.overall_score,
            rating=scoring_result.rating,
            score_status=SCORE_STATUS_SCORED,
            source_record_count=scoring_result.total_records_analyzed,
            finding_count=scoring_result.total_findings,
            penalty_per_finding=0,
            penalty_cap=sum(item.penalty_cap for item in scoring_result.score_breakdown),
            raw_penalty=scoring_result.total_raw_penalty,
            applied_penalty=scoring_result.total_applied_penalty,
            sort_order=1000,
            scoring_summary_json=scoring_result.summary_dict(),
            created_by=job.requested_by,
            created_dt=created_dt,
            modified_by=job.requested_by,
            modified_dt=created_dt,
        )
    )
    return score_rows

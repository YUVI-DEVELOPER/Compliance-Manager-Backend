from __future__ import annotations

import asyncio
import calendar
import logging
import re
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, timezone, tzinfo
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import SessionLocal
from app.models.asset import Asset
from app.models.audit_review_job import AuditReviewJob
from app.models.audit_review_report import AuditReviewReport
from app.models.audit_review_schedule import AuditReviewSchedule
from app.models.audit_review_schedule_run import AuditReviewScheduleRun
from app.schemas.audit_review_schema import (
    AUDIT_REVIEW_SCHEDULE_RUN_STATUS_COMPLETED,
    AUDIT_REVIEW_SCHEDULE_RUN_STATUS_FAILED,
    AUDIT_REVIEW_SCHEDULE_RUN_STATUS_SKIPPED,
    AUDIT_REVIEW_SCHEDULE_RUN_STATUS_STARTED,
    AUDIT_REVIEW_STATUS_FAILED,
    AuditReviewAnalyzeRequest,
    AuditReviewJobCreateRequest,
    AuditReviewJobDetailResponse,
    AuditReviewReportGenerateResponse,
    AuditReviewReportListItem,
    AuditReviewReportReviewDecisionRequest,
    AuditReviewReportSubmitReviewRequest,
    AuditReviewSchedulePatchRequest,
    AuditReviewSchedulerRunDueResponse,
    AuditReviewScheduleResponse,
    AuditReviewScheduleRunNowResponse,
    AuditReviewScheduleRunResponse,
    AuditReviewScheduleUpsertRequest,
    DEFAULT_AUDIT_TRAIL_TYPE,
)
from app.services.audit_review_report_service import (
    approve_audit_review_report,
    generate_audit_review_report,
    submit_audit_review_report_for_review,
)
from app.services.audit_review_metadata import (
    AuditReviewMetadataError,
    get_selected_audit_trail_types,
    resolve_review_scope,
)
from app.services.audit_review_service import (
    AuditReviewNotFoundError,
    AuditReviewServiceError,
    AuditReviewValidationError,
    analyze_audit_review_job,
    build_audit_review_candidate_key,
    create_audit_review_job,
    extract_audit_review_job,
    get_audit_review_job,
)


DEFAULT_SCHEDULE_TIMEZONE = "Asia/Kolkata"
DEFAULT_BUSINESS_START_HOUR = 9
DEFAULT_BUSINESS_END_HOUR = 18
DEFAULT_REVIEW_WINDOW_DAYS = 30
DEFAULT_SCHEDULER_ACTOR = "audit-review-scheduler"
STARTED_RUN_STALE_AFTER = timedelta(hours=6)
FIXED_TIMEZONE_FALLBACKS: dict[str, tzinfo] = {
    "Asia/Kolkata": timezone(timedelta(hours=5, minutes=30), "Asia/Kolkata"),
    "Asia/Calcutta": timezone(timedelta(hours=5, minutes=30), "Asia/Calcutta"),
}
SECRET_PATTERN = re.compile(r"(?i)\b(password|passwd|secret|token|api[_-]?key|session_id)=([^&\s]+)")
BEARER_PATTERN = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]+")
logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ScheduleExecution:
    run_id: uuid.UUID
    schedule_id: uuid.UUID
    asset_id: uuid.UUID
    audit_trail_type: str
    review_scope: str
    selected_audit_trail_types: list[str]
    vault_dns: str | None
    veeva_instance_name: str | None
    veeva_app_name: str | None
    frequency: str
    timezone_name: str
    business_start_hour: int
    business_end_hour: int
    review_start_dt: datetime
    review_end_dt: datetime
    started_at: datetime
    requested_by: str | None
    trigger_mode: str


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _to_utc(value: datetime) -> datetime:
    if value.tzinfo is None or value.tzinfo.utcoffset(value) is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _iso_utc(value: datetime | None) -> str | None:
    if value is None:
        return None
    return _to_utc(value).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _strip_optional(value: str | None) -> str | None:
    if value is None:
        return None
    stripped = value.strip()
    return stripped or None


def _safe_error_message(value: Any) -> str:
    text = str(value or "Audit review scheduler failed.").strip()
    text = SECRET_PATTERN.sub(r"\1=***", text)
    text = BEARER_PATTERN.sub("Bearer ***", text)
    return text[:1000]


def _resolve_schedule_selection(
    review_scope: str | None,
    selected_audit_trail_types: list[str] | None,
    audit_trail_type: str | None,
) -> tuple[str, list[str]]:
    try:
        selected = get_selected_audit_trail_types(review_scope, selected_audit_trail_types, audit_trail_type)
        scope = resolve_review_scope(review_scope, selected, audit_trail_type)
    except AuditReviewMetadataError as exc:
        raise AuditReviewValidationError(exc.message, data=exc.data) from exc
    return scope, selected


def _schedule_selected_types(schedule: AuditReviewSchedule) -> list[str]:
    value = schedule.selected_audit_trail_types_json
    if isinstance(value, list) and value:
        return [str(item) for item in value if str(item).strip()]
    return [schedule.audit_trail_type or DEFAULT_AUDIT_TRAIL_TYPE]


def _zone_info(timezone_name: str | None) -> tzinfo:
    normalized = (timezone_name or DEFAULT_SCHEDULE_TIMEZONE).strip() or DEFAULT_SCHEDULE_TIMEZONE
    try:
        return ZoneInfo(normalized)
    except ZoneInfoNotFoundError as exc:
        fallback = FIXED_TIMEZONE_FALLBACKS.get(normalized)
        if fallback is not None:
            return fallback
        raise AuditReviewValidationError(
            f"Unsupported timezone: {normalized}",
            data={"timezone": normalized},
        ) from exc


def _add_months(value: datetime, months: int) -> datetime:
    month_index = value.month - 1 + months
    year = value.year + month_index // 12
    month = month_index % 12 + 1
    day = min(value.day, calendar.monthrange(year, month)[1])
    return value.replace(year=year, month=month, day=day)


def _add_frequency(value: datetime, frequency: str) -> datetime:
    if frequency == "DAILY":
        return value + timedelta(days=1)
    if frequency == "WEEKLY":
        return value + timedelta(days=7)
    if frequency == "MONTHLY":
        return _add_months(value, 1)
    if frequency == "QUARTERLY":
        return _add_months(value, 3)
    raise AuditReviewValidationError("Unsupported audit review schedule frequency.", data={"frequency": frequency})


def _next_run_after(schedule: AuditReviewSchedule, reference_dt: datetime) -> datetime:
    zone = _zone_info(schedule.timezone)
    reference_local = _to_utc(reference_dt).astimezone(zone)
    next_local = _to_utc(schedule.next_run_dt).astimezone(zone)
    next_local = _add_frequency(next_local, schedule.frequency)
    while next_local <= reference_local:
        next_local = _add_frequency(next_local, schedule.frequency)
    return next_local.astimezone(UTC)


def _review_window_days(schedule: AuditReviewSchedule) -> int:
    if schedule.review_window_days is not None:
        return schedule.review_window_days
    if schedule.frequency == "DAILY":
        return 1
    if schedule.frequency == "WEEKLY":
        return 7
    if schedule.frequency == "QUARTERLY":
        return 90
    return DEFAULT_REVIEW_WINDOW_DAYS


def _business_start_hour(schedule: AuditReviewSchedule) -> int:
    return schedule.business_start_hour if schedule.business_start_hour is not None else DEFAULT_BUSINESS_START_HOUR


def _business_end_hour(schedule: AuditReviewSchedule) -> int:
    return schedule.business_end_hour if schedule.business_end_hour is not None else DEFAULT_BUSINESS_END_HOUR


def _parse_iso_datetime(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return _to_utc(parsed)


def _schedule_summary(schedule: AuditReviewSchedule) -> dict[str, Any]:
    return {
        "schedule_id": str(schedule.schedule_id),
        "asset_id": str(schedule.asset_id),
        "audit_trail_type": schedule.audit_trail_type,
        "review_scope": schedule.review_scope,
        "selected_audit_trail_types": _schedule_selected_types(schedule),
        "frequency": schedule.frequency,
        "review_window_days": schedule.review_window_days,
        "timezone": schedule.timezone,
        "business_start_hour": _business_start_hour(schedule),
        "business_end_hour": _business_end_hour(schedule),
        "vault_dns": schedule.vault_dns,
        "veeva_instance_name": schedule.veeva_instance_name,
        "veeva_app_name": schedule.veeva_app_name,
        "next_run_dt": _iso_utc(schedule.next_run_dt),
        "last_run_dt": _iso_utc(schedule.last_run_dt),
    }


def _build_schedule_response(schedule: AuditReviewSchedule) -> AuditReviewScheduleResponse:
    return AuditReviewScheduleResponse(
        schedule_id=schedule.schedule_id,
        asset_id=schedule.asset_id,
        enabled=schedule.enabled,
        vault_dns=schedule.vault_dns,
        veeva_instance_name=schedule.veeva_instance_name,
        veeva_app_name=schedule.veeva_app_name,
        audit_trail_type=schedule.audit_trail_type,
        review_scope=schedule.review_scope,
        selected_audit_trail_types=_schedule_selected_types(schedule),
        frequency=schedule.frequency,
        review_window_days=schedule.review_window_days,
        next_run_dt=schedule.next_run_dt,
        last_run_dt=schedule.last_run_dt,
        last_job_id=schedule.last_job_id,
        timezone=schedule.timezone,
        business_start_hour=schedule.business_start_hour,
        business_end_hour=schedule.business_end_hour,
        created_by=schedule.created_by,
        created_dt=schedule.created_dt,
        modified_by=schedule.modified_by,
        modified_dt=schedule.modified_dt,
    )


def _build_run_response(run: AuditReviewScheduleRun) -> AuditReviewScheduleRunResponse:
    return AuditReviewScheduleRunResponse(
        run_id=run.run_id,
        schedule_id=run.schedule_id,
        asset_id=run.asset_id,
        job_id=run.job_id,
        status=run.status,
        started_at=run.started_at,
        completed_at=run.completed_at,
        message=run.message,
        error_message=run.error_message,
        run_summary_json=run.run_summary_json or {},
    )


async def _require_asset(db: AsyncSession, asset_id: uuid.UUID) -> Asset:
    result = await db.execute(select(Asset).where(Asset.asset_uuid == asset_id))
    asset = result.scalars().first()
    if asset is None:
        raise AuditReviewNotFoundError("Asset not found")
    return asset


async def _require_schedule(db: AsyncSession, schedule_id: uuid.UUID) -> AuditReviewSchedule:
    result = await db.execute(select(AuditReviewSchedule).where(AuditReviewSchedule.schedule_id == schedule_id))
    schedule = result.scalars().first()
    if schedule is None:
        raise AuditReviewNotFoundError("Audit review schedule not found")
    return schedule


async def _require_run(db: AsyncSession, run_id: uuid.UUID) -> AuditReviewScheduleRun:
    result = await db.execute(select(AuditReviewScheduleRun).where(AuditReviewScheduleRun.run_id == run_id))
    run = result.scalars().first()
    if run is None:
        raise AuditReviewNotFoundError("Audit review schedule run not found")
    return run


async def _latest_completed_review_end(db: AsyncSession, schedule: AuditReviewSchedule) -> datetime | None:
    result = await db.execute(
        select(AuditReviewScheduleRun.run_summary_json)
        .where(
            AuditReviewScheduleRun.schedule_id == schedule.schedule_id,
            AuditReviewScheduleRun.status == AUDIT_REVIEW_SCHEDULE_RUN_STATUS_COMPLETED,
        )
        .order_by(AuditReviewScheduleRun.completed_at.desc().nulls_last(), AuditReviewScheduleRun.started_at.desc())
        .limit(1)
    )
    summary = result.scalars().first()
    if isinstance(summary, dict):
        parsed = _parse_iso_datetime(summary.get("review_end_dt"))
        if parsed is not None:
            return parsed

    if schedule.last_job_id is None:
        return None

    job_result = await db.execute(
        select(AuditReviewJob.review_end_dt).where(
            AuditReviewJob.job_id == schedule.last_job_id,
            AuditReviewJob.status != AUDIT_REVIEW_STATUS_FAILED,
        )
    )
    last_job_review_end = job_result.scalars().first()
    return _to_utc(last_job_review_end) if last_job_review_end is not None else None


async def _find_matching_schedule(
    db: AsyncSession,
    asset_id: uuid.UUID,
    payload: AuditReviewScheduleUpsertRequest,
) -> AuditReviewSchedule | None:
    review_scope, selected_types = _resolve_schedule_selection(
        payload.review_scope,
        payload.selected_audit_trail_types,
        payload.audit_trail_type,
    )
    result = await db.execute(
        select(AuditReviewSchedule)
        .where(
            AuditReviewSchedule.asset_id == asset_id,
            AuditReviewSchedule.audit_trail_type == (selected_types[0] if selected_types else payload.audit_trail_type),
            AuditReviewSchedule.review_scope == review_scope,
            AuditReviewSchedule.vault_dns.isnot_distinct_from(payload.vault_dns),
            AuditReviewSchedule.veeva_instance_name.isnot_distinct_from(payload.veeva_instance_name),
            AuditReviewSchedule.veeva_app_name.isnot_distinct_from(payload.veeva_app_name),
        )
        .order_by(AuditReviewSchedule.created_dt.desc(), AuditReviewSchedule.schedule_id.desc())
        .limit(1)
    )
    return result.scalars().first()


def _apply_schedule_values(
    schedule: AuditReviewSchedule,
    payload: AuditReviewScheduleUpsertRequest,
    *,
    actor: str | None,
    now: datetime,
) -> None:
    review_scope, selected_types = _resolve_schedule_selection(
        payload.review_scope,
        payload.selected_audit_trail_types,
        payload.audit_trail_type,
    )
    schedule.enabled = payload.enabled
    schedule.vault_dns = payload.vault_dns
    schedule.veeva_instance_name = payload.veeva_instance_name
    schedule.veeva_app_name = payload.veeva_app_name
    schedule.audit_trail_type = selected_types[0] if selected_types else DEFAULT_AUDIT_TRAIL_TYPE
    schedule.review_scope = review_scope
    schedule.selected_audit_trail_types_json = selected_types
    schedule.frequency = payload.frequency
    schedule.review_window_days = payload.review_window_days
    schedule.next_run_dt = payload.next_run_dt or now
    schedule.timezone = payload.timezone or DEFAULT_SCHEDULE_TIMEZONE
    schedule.business_start_hour = payload.business_start_hour
    schedule.business_end_hour = payload.business_end_hour
    schedule.modified_by = actor
    schedule.modified_dt = now


def _validate_final_business_hours(schedule: AuditReviewSchedule) -> None:
    if schedule.business_start_hour is None or schedule.business_end_hour is None:
        return
    if schedule.business_end_hour <= schedule.business_start_hour:
        raise AuditReviewValidationError("business_end_hour must be after business_start_hour")


async def upsert_audit_review_schedule(
    db: AsyncSession,
    asset_id: uuid.UUID,
    payload: AuditReviewScheduleUpsertRequest,
) -> AuditReviewScheduleResponse:
    await _require_asset(db, asset_id)
    now = _utc_now()
    actor = payload.created_by
    review_scope, selected_types = _resolve_schedule_selection(
        payload.review_scope,
        payload.selected_audit_trail_types,
        payload.audit_trail_type,
    )
    schedule = await _find_matching_schedule(db, asset_id, payload)
    if schedule is None:
        schedule = AuditReviewSchedule(
            asset_id=asset_id,
            enabled=payload.enabled,
            vault_dns=payload.vault_dns,
            veeva_instance_name=payload.veeva_instance_name,
            veeva_app_name=payload.veeva_app_name,
            audit_trail_type=selected_types[0] if selected_types else DEFAULT_AUDIT_TRAIL_TYPE,
            review_scope=review_scope,
            selected_audit_trail_types_json=selected_types,
            frequency=payload.frequency,
            review_window_days=payload.review_window_days,
            next_run_dt=payload.next_run_dt or now,
            timezone=payload.timezone or DEFAULT_SCHEDULE_TIMEZONE,
            business_start_hour=payload.business_start_hour,
            business_end_hour=payload.business_end_hour,
            created_by=actor,
            created_dt=now,
            modified_by=actor,
            modified_dt=now,
        )
        db.add(schedule)
    else:
        _apply_schedule_values(schedule, payload, actor=actor, now=now)

    _validate_final_business_hours(schedule)
    await db.commit()
    return _build_schedule_response(schedule)


async def list_audit_review_schedules_for_asset(
    db: AsyncSession,
    asset_id: uuid.UUID,
) -> list[AuditReviewScheduleResponse]:
    await _require_asset(db, asset_id)
    result = await db.execute(
        select(AuditReviewSchedule)
        .where(AuditReviewSchedule.asset_id == asset_id)
        .order_by(AuditReviewSchedule.created_dt.desc(), AuditReviewSchedule.schedule_id.desc())
    )
    return [_build_schedule_response(schedule) for schedule in result.scalars().all()]


async def update_audit_review_schedule(
    db: AsyncSession,
    schedule_id: uuid.UUID,
    payload: AuditReviewSchedulePatchRequest,
) -> AuditReviewScheduleResponse:
    schedule = await _require_schedule(db, schedule_id)
    fields_set = payload.model_fields_set

    if "enabled" in fields_set and payload.enabled is not None:
        schedule.enabled = payload.enabled
    if (
        "audit_trail_type" in fields_set
        or "review_scope" in fields_set
        or "selected_audit_trail_types" in fields_set
    ):
        review_scope, selected_types = _resolve_schedule_selection(
            payload.review_scope if "review_scope" in fields_set else schedule.review_scope,
            payload.selected_audit_trail_types
            if "selected_audit_trail_types" in fields_set
            else _schedule_selected_types(schedule),
            payload.audit_trail_type if payload.audit_trail_type is not None else schedule.audit_trail_type,
        )
        schedule.audit_trail_type = selected_types[0] if selected_types else DEFAULT_AUDIT_TRAIL_TYPE
        schedule.review_scope = review_scope
        schedule.selected_audit_trail_types_json = selected_types
    if "veeva_instance_name" in fields_set:
        schedule.veeva_instance_name = payload.veeva_instance_name
    if "veeva_app_name" in fields_set:
        schedule.veeva_app_name = payload.veeva_app_name
    if "vault_dns" in fields_set:
        schedule.vault_dns = payload.vault_dns
    if "frequency" in fields_set and payload.frequency is not None:
        schedule.frequency = payload.frequency
    if "review_window_days" in fields_set:
        schedule.review_window_days = payload.review_window_days
    if "next_run_dt" in fields_set and payload.next_run_dt is not None:
        schedule.next_run_dt = payload.next_run_dt
    if "timezone" in fields_set and payload.timezone is not None:
        schedule.timezone = payload.timezone
    if "business_start_hour" in fields_set:
        schedule.business_start_hour = payload.business_start_hour
    if "business_end_hour" in fields_set:
        schedule.business_end_hour = payload.business_end_hour

    _validate_final_business_hours(schedule)
    now = _utc_now()
    schedule.modified_by = payload.modified_by
    schedule.modified_dt = now
    await db.commit()
    return _build_schedule_response(schedule)


async def _create_skipped_run(
    db: AsyncSession,
    schedule: AuditReviewSchedule,
    *,
    message: str,
    summary: dict[str, Any] | None = None,
    job_id: uuid.UUID | None = None,
    advance_next_run: bool = False,
) -> AuditReviewScheduleRun:
    now = _utc_now()
    run = AuditReviewScheduleRun(
        schedule_id=schedule.schedule_id,
        asset_id=schedule.asset_id,
        job_id=job_id,
        status=AUDIT_REVIEW_SCHEDULE_RUN_STATUS_SKIPPED,
        started_at=now,
        completed_at=now,
        message=message,
        error_message=None,
        run_summary_json={
            "schedule": _schedule_summary(schedule),
            "skipped_at": _iso_utc(now),
            "reason": message,
            **(summary or {}),
        },
    )
    db.add(run)
    if advance_next_run and schedule.next_run_dt <= now:
        schedule.last_run_dt = now
        schedule.last_job_id = job_id or schedule.last_job_id
        schedule.next_run_dt = _next_run_after(schedule, now)
        schedule.modified_dt = now
    await db.commit()
    return run


async def _start_schedule_execution(
    db: AsyncSession,
    schedule_id: uuid.UUID,
    *,
    trigger_mode: str,
    due_only: bool,
) -> tuple[ScheduleExecution | None, AuditReviewScheduleRun | None]:
    now = _utc_now()
    result = await db.execute(
        select(AuditReviewSchedule)
        .where(AuditReviewSchedule.schedule_id == schedule_id)
        .with_for_update()
    )
    schedule = result.scalars().first()
    if schedule is None:
        raise AuditReviewNotFoundError("Audit review schedule not found")

    if due_only and not schedule.enabled:
        run = await _create_skipped_run(db, schedule, message="Schedule is disabled.")
        return None, run

    if due_only and schedule.next_run_dt > now:
        run = await _create_skipped_run(db, schedule, message="Schedule is not due yet.")
        return None, run

    active_result = await db.execute(
        select(AuditReviewScheduleRun)
        .where(
            AuditReviewScheduleRun.schedule_id == schedule.schedule_id,
            AuditReviewScheduleRun.status == AUDIT_REVIEW_SCHEDULE_RUN_STATUS_STARTED,
            AuditReviewScheduleRun.completed_at.is_(None),
        )
        .order_by(AuditReviewScheduleRun.started_at.desc())
        .limit(1)
    )
    active_run = active_result.scalars().first()
    if active_run is not None:
        if active_run.started_at >= now - STARTED_RUN_STALE_AFTER:
            run = await _create_skipped_run(
                db,
                schedule,
                message="Another scheduler run is already in progress for this schedule.",
                summary={"active_run_id": str(active_run.run_id), "active_started_at": _iso_utc(active_run.started_at)},
            )
            return None, run

        active_run.status = AUDIT_REVIEW_SCHEDULE_RUN_STATUS_FAILED
        active_run.completed_at = now
        active_run.error_message = "Scheduler run was marked failed because it was stale."
        active_run.message = "Stale STARTED scheduler run was closed before retry."
        active_summary = dict(active_run.run_summary_json or {})
        active_summary["stale_closed_at"] = _iso_utc(now)
        active_run.run_summary_json = active_summary

    review_end_dt = now
    review_start_dt = await _latest_completed_review_end(db, schedule)
    if review_start_dt is None:
        review_start_dt = review_end_dt - timedelta(days=_review_window_days(schedule))
    if review_start_dt >= review_end_dt:
        review_start_dt = review_end_dt - timedelta(days=_review_window_days(schedule))

    selected_types = _schedule_selected_types(schedule)
    candidate_key = build_audit_review_candidate_key(
        schedule.asset_id,
        "|".join(selected_types),
        review_start_dt,
        review_end_dt,
    )
    duplicate_result = await db.execute(
        select(AuditReviewJob)
        .where(
            AuditReviewJob.asset_id == schedule.asset_id,
            AuditReviewJob.review_candidate_key == candidate_key,
        )
        .order_by(AuditReviewJob.created_dt.desc(), AuditReviewJob.job_id.desc())
        .limit(1)
    )
    duplicate_job = duplicate_result.scalars().first()
    if duplicate_job is not None:
        run = await _create_skipped_run(
            db,
            schedule,
            message="Matching audit review job already exists for this schedule period.",
            job_id=duplicate_job.job_id,
            advance_next_run=due_only,
            summary={
                "review_start_dt": _iso_utc(review_start_dt),
                "review_end_dt": _iso_utc(review_end_dt),
                "duplicate_job_id": str(duplicate_job.job_id),
            },
        )
        return None, run

    run = AuditReviewScheduleRun(
        schedule_id=schedule.schedule_id,
        asset_id=schedule.asset_id,
        job_id=None,
        status=AUDIT_REVIEW_SCHEDULE_RUN_STATUS_STARTED,
        started_at=now,
        completed_at=None,
        message="Scheduled audit review workflow started.",
        error_message=None,
        run_summary_json={
            "schedule": _schedule_summary(schedule),
            "trigger_mode": trigger_mode,
            "review_start_dt": _iso_utc(review_start_dt),
            "review_end_dt": _iso_utc(review_end_dt),
            "candidate_key": candidate_key,
        },
    )
    db.add(run)
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        schedule = await _require_schedule(db, schedule_id)
        skipped_run = await _create_skipped_run(
            db,
            schedule,
            message="Another scheduler run started first for this schedule.",
            summary={"integrity_error": _safe_error_message(exc)},
        )
        return None, skipped_run

    return (
        ScheduleExecution(
            run_id=run.run_id,
            schedule_id=schedule.schedule_id,
            asset_id=schedule.asset_id,
            audit_trail_type=schedule.audit_trail_type,
            review_scope=schedule.review_scope,
            selected_audit_trail_types=selected_types,
            vault_dns=schedule.vault_dns,
            veeva_instance_name=schedule.veeva_instance_name,
            veeva_app_name=schedule.veeva_app_name,
            frequency=schedule.frequency,
            timezone_name=schedule.timezone,
            business_start_hour=_business_start_hour(schedule),
            business_end_hour=_business_end_hour(schedule),
            review_start_dt=review_start_dt,
            review_end_dt=review_end_dt,
            started_at=now,
            requested_by=schedule.created_by or "audit-review-scheduler",
            trigger_mode=trigger_mode,
        ),
        run,
    )


async def _set_run_job(db: AsyncSession, execution: ScheduleExecution, job_id: uuid.UUID) -> None:
    run = await _require_run(db, execution.run_id)
    run.job_id = job_id
    summary = dict(run.run_summary_json or {})
    summary["job_id"] = str(job_id)
    summary["job_created_at"] = _iso_utc(_utc_now())
    run.run_summary_json = summary
    await db.commit()


async def _mark_job_failed_safe(db: AsyncSession, job_id: uuid.UUID, message: str) -> None:
    result = await db.execute(select(AuditReviewJob).where(AuditReviewJob.job_id == job_id))
    job = result.scalars().first()
    if job is None:
        return
    now = _utc_now()
    job.status = AUDIT_REVIEW_STATUS_FAILED
    job.error_message = _safe_error_message(message)
    job.completed_at = now
    job.modified_dt = now
    await db.commit()


async def _finish_schedule_run(
    db: AsyncSession,
    execution: ScheduleExecution,
    *,
    status_value: str,
    message: str,
    error_message: str | None = None,
    job_id: uuid.UUID | None = None,
    report: AuditReviewReportGenerateResponse | None = None,
    extract_summary: dict[str, Any] | None = None,
    analysis_summary: dict[str, Any] | None = None,
) -> AuditReviewScheduleRun:
    completed_at = _utc_now()
    run = await _require_run(db, execution.run_id)
    summary = dict(run.run_summary_json or {})
    summary.update(
        {
            "completed_at": _iso_utc(completed_at),
            "status": status_value,
            "review_start_dt": _iso_utc(execution.review_start_dt),
            "review_end_dt": _iso_utc(execution.review_end_dt),
            "review_scope": execution.review_scope,
            "selected_audit_trail_types": execution.selected_audit_trail_types,
            "business_timezone": execution.timezone_name,
            "business_start_hour": execution.business_start_hour,
            "business_end_hour": execution.business_end_hour,
        }
    )
    if extract_summary is not None:
        summary["extraction"] = extract_summary
    if analysis_summary is not None:
        summary["analysis"] = analysis_summary
    if report is not None:
        summary["report"] = {
            "report_id": str(report.report_id),
            "status": report.status,
            "overall_score": report.overall_score,
            "rating": report.rating,
        }

    run.status = status_value
    run.completed_at = completed_at
    run.message = message
    run.error_message = _safe_error_message(error_message) if error_message else None
    run.job_id = job_id or run.job_id
    run.run_summary_json = summary

    schedule = await _require_schedule(db, execution.schedule_id)
    schedule.last_run_dt = completed_at
    if job_id is not None:
        schedule.last_job_id = job_id
    if schedule.next_run_dt <= execution.started_at:
        schedule.next_run_dt = _next_run_after(schedule, completed_at)
        summary["next_run_dt"] = _iso_utc(schedule.next_run_dt)
        run.run_summary_json = summary
    schedule.modified_dt = completed_at

    await db.commit()
    return run


def _scheduler_actor(execution: ScheduleExecution) -> str:
    actor = str(execution.requested_by or "").strip()
    return actor or DEFAULT_SCHEDULER_ACTOR


def _report_generate_response_from_list_item(
    report: AuditReviewReportListItem,
    *,
    fallback: AuditReviewReportGenerateResponse,
) -> AuditReviewReportGenerateResponse:
    return AuditReviewReportGenerateResponse(
        report_id=report.report_id,
        job_id=report.job_id,
        asset_id=report.asset_id,
        status=report.status,
        overall_score=report.overall_score if report.overall_score is not None else fallback.overall_score,
        rating=report.rating or fallback.rating,
        report_summary=report.report_summary,
        submitted_by=report.submitted_by,
        submitted_dt=report.submitted_dt,
        reviewed_by=report.reviewed_by,
        reviewed_dt=report.reviewed_dt,
        reviewer_comments=report.reviewer_comments,
        approval_decision_json=report.approval_decision_json,
    )


async def _generate_and_approve_scheduled_report(
    db: AsyncSession,
    job_id: uuid.UUID,
    execution: ScheduleExecution,
) -> AuditReviewReportGenerateResponse:
    generated_report = await generate_audit_review_report(db, job_id)
    actor = _scheduler_actor(execution)
    await submit_audit_review_report_for_review(
        db,
        generated_report.report_id,
        AuditReviewReportSubmitReviewRequest(
            submitted_by=actor,
            submission_notes="Automatically submitted by the scheduled periodic review workflow.",
        ),
    )
    approved_report = await approve_audit_review_report(
        db,
        generated_report.report_id,
        AuditReviewReportReviewDecisionRequest(
            reviewed_by=actor,
            reviewer_comments="Automatically approved by the scheduled periodic review workflow.",
        ),
    )
    return _report_generate_response_from_list_item(approved_report, fallback=generated_report)


async def _latest_report_for_job(
    db: AsyncSession,
    job_id: uuid.UUID,
) -> AuditReviewReportGenerateResponse | None:
    result = await db.execute(
        select(AuditReviewReport)
        .where(AuditReviewReport.job_id == job_id)
        .order_by(AuditReviewReport.created_dt.desc(), AuditReviewReport.report_id.desc())
        .limit(1)
    )
    report = result.scalars().first()
    if report is None:
        return None

    summary = report.report_summary_json or {}
    return AuditReviewReportGenerateResponse(
        report_id=report.report_id,
        job_id=report.job_id,
        asset_id=report.asset_id,
        status=report.report_status,
        overall_score=int(summary.get("overall_score") or 0),
        rating=str(summary.get("rating") or "CRITICAL_RISK"),
        report_summary=summary,
        submitted_by=report.submitted_by,
        submitted_dt=report.submitted_dt,
        reviewed_by=report.reviewed_by,
        reviewed_dt=report.reviewed_dt,
        reviewer_comments=report.reviewer_comments,
        approval_decision_json=report.approval_decision_json,
    )


async def _response_for_run(
    db: AsyncSession,
    schedule_id: uuid.UUID,
    run: AuditReviewScheduleRun,
    *,
    job_detail: AuditReviewJobDetailResponse | None = None,
    report: AuditReviewReportGenerateResponse | None = None,
) -> AuditReviewScheduleRunNowResponse:
    schedule = await _require_schedule(db, schedule_id)
    if job_detail is None and run.job_id is not None:
        try:
            job_detail = await get_audit_review_job(db, run.job_id)
        except AuditReviewServiceError:
            job_detail = None
    if report is None and run.job_id is not None:
        report = await _latest_report_for_job(db, run.job_id)
    return AuditReviewScheduleRunNowResponse(
        schedule=_build_schedule_response(schedule),
        run=_build_run_response(run),
        job=job_detail,
        report=report,
    )


async def run_audit_review_schedule_now(
    db: AsyncSession,
    schedule_id: uuid.UUID,
) -> AuditReviewScheduleRunNowResponse:
    execution, run = await _start_schedule_execution(
        db,
        schedule_id,
        trigger_mode="SCHEDULED_MANUAL",
        due_only=False,
    )
    if execution is None:
        if run is None:
            raise AuditReviewValidationError("Audit review schedule run was not started.")
        return await _response_for_run(db, schedule_id, run)

    job_id: uuid.UUID | None = None
    report: AuditReviewReportGenerateResponse | None = None
    extract_summary: dict[str, Any] | None = None
    analysis_summary: dict[str, Any] | None = None
    try:
        create_payload = AuditReviewJobCreateRequest(
            review_start_dt=execution.review_start_dt,
            review_end_dt=execution.review_end_dt,
            audit_trail_type=execution.audit_trail_type,
            review_scope=execution.review_scope,
            selected_audit_trail_types=execution.selected_audit_trail_types,
            veeva_instance_name=execution.veeva_instance_name,
            veeva_app_name=execution.veeva_app_name,
            vault_dns=execution.vault_dns,
            requested_by=execution.requested_by,
        )
        created = await create_audit_review_job(
            db,
            execution.asset_id,
            create_payload,
            period_basis="SCHEDULED",
            trigger_mode=execution.trigger_mode,
            input_snapshot_extra={
                "schedule_id": str(execution.schedule_id),
                "schedule_run_id": str(execution.run_id),
                "scheduler_trigger_mode": execution.trigger_mode,
            },
        )
        job_id = created.job_id
        await _set_run_job(db, execution, job_id)

        extracted = await extract_audit_review_job(db, job_id)
        extract_summary = extracted.extraction_summary_json
        analyzed = await analyze_audit_review_job(
            db,
            job_id,
            AuditReviewAnalyzeRequest(
                business_timezone=execution.timezone_name,
                business_start_hour=execution.business_start_hour,
                business_end_hour=execution.business_end_hour,
            ),
        )
        analysis_summary = {
            "overall_score": analyzed.overall_score,
            "rating": analyzed.rating,
            "total_records_analyzed": analyzed.total_records_analyzed,
            "total_findings": analyzed.total_findings,
            "finding_counts_by_severity": analyzed.finding_counts_by_severity,
        }
        report = await _generate_and_approve_scheduled_report(db, job_id, execution)
        run = await _finish_schedule_run(
            db,
            execution,
            status_value=AUDIT_REVIEW_SCHEDULE_RUN_STATUS_COMPLETED,
            message="Scheduled audit review completed with approved report generated.",
            job_id=job_id,
            report=report,
            extract_summary=extract_summary,
            analysis_summary=analysis_summary,
        )
        job_detail = await get_audit_review_job(db, job_id)
        return await _response_for_run(db, schedule_id, run, job_detail=job_detail, report=report)
    except AuditReviewServiceError as exc:
        if job_id is not None:
            await _mark_job_failed_safe(db, job_id, exc.message)
        run = await _finish_schedule_run(
            db,
            execution,
            status_value=AUDIT_REVIEW_SCHEDULE_RUN_STATUS_FAILED,
            message="Scheduled audit review failed.",
            error_message=exc.message,
            job_id=job_id,
            extract_summary=extract_summary,
            analysis_summary=analysis_summary,
        )
        return await _response_for_run(db, schedule_id, run)
    except Exception as exc:  # noqa: BLE001 - scheduler run logs must capture unexpected failures safely.
        message = _safe_error_message(exc)
        if job_id is not None:
            await _mark_job_failed_safe(db, job_id, message)
        run = await _finish_schedule_run(
            db,
            execution,
            status_value=AUDIT_REVIEW_SCHEDULE_RUN_STATUS_FAILED,
            message="Scheduled audit review failed.",
            error_message=message,
            job_id=job_id,
            extract_summary=extract_summary,
            analysis_summary=analysis_summary,
        )
        return await _response_for_run(db, schedule_id, run)


async def run_due_audit_review_schedules(db: AsyncSession) -> AuditReviewSchedulerRunDueResponse:
    now = _utc_now()
    result = await db.execute(
        select(AuditReviewSchedule.schedule_id)
        .where(
            AuditReviewSchedule.enabled.is_(True),
            AuditReviewSchedule.next_run_dt <= now,
        )
        .order_by(AuditReviewSchedule.next_run_dt.asc(), AuditReviewSchedule.created_dt.asc())
    )
    schedule_ids = list(result.scalars().all())

    runs: list[AuditReviewScheduleRunResponse] = []
    for schedule_id in schedule_ids:
        try:
            response = await run_audit_review_schedule_due(db, schedule_id)
            runs.append(response.run)
        except Exception:  # noqa: BLE001 - one broken schedule must not block the due batch.
            await db.rollback()
            continue

    completed_count = sum(1 for run in runs if run.status == AUDIT_REVIEW_SCHEDULE_RUN_STATUS_COMPLETED)
    failed_count = sum(1 for run in runs if run.status == AUDIT_REVIEW_SCHEDULE_RUN_STATUS_FAILED)
    skipped_count = sum(1 for run in runs if run.status == AUDIT_REVIEW_SCHEDULE_RUN_STATUS_SKIPPED)
    return AuditReviewSchedulerRunDueResponse(
        processed_count=len(runs),
        completed_count=completed_count,
        failed_count=failed_count,
        skipped_count=skipped_count,
        runs=runs,
    )


async def process_due_audit_review_schedules_background(
    *,
    poll_interval_seconds: int = 60,
    initial_delay_seconds: int = 10,
) -> None:
    interval = poll_interval_seconds if poll_interval_seconds > 0 else 60
    initial_delay = max(0, initial_delay_seconds)
    if initial_delay:
        await asyncio.sleep(initial_delay)

    while True:
        try:
            async with SessionLocal() as db:
                result = await run_due_audit_review_schedules(db)
            if result.processed_count:
                logger.info(
                    "audit_review_scheduler_due_run processed=%s completed=%s failed=%s skipped=%s",
                    result.processed_count,
                    result.completed_count,
                    result.failed_count,
                    result.skipped_count,
                )
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("audit_review_scheduler_due_run_failed")

        await asyncio.sleep(interval)


async def run_audit_review_schedule_due(
    db: AsyncSession,
    schedule_id: uuid.UUID,
) -> AuditReviewScheduleRunNowResponse:
    execution, run = await _start_schedule_execution(
        db,
        schedule_id,
        trigger_mode="SCHEDULED_DUE",
        due_only=True,
    )
    if execution is None:
        if run is None:
            raise AuditReviewValidationError("Audit review schedule run was not started.")
        return await _response_for_run(db, schedule_id, run)

    return await run_audit_review_schedule_execution(db, execution, schedule_id)


async def run_audit_review_schedule_execution(
    db: AsyncSession,
    execution: ScheduleExecution,
    schedule_id: uuid.UUID,
) -> AuditReviewScheduleRunNowResponse:
    job_id: uuid.UUID | None = None
    report: AuditReviewReportGenerateResponse | None = None
    extract_summary: dict[str, Any] | None = None
    analysis_summary: dict[str, Any] | None = None
    try:
        create_payload = AuditReviewJobCreateRequest(
            review_start_dt=execution.review_start_dt,
            review_end_dt=execution.review_end_dt,
            audit_trail_type=execution.audit_trail_type,
            review_scope=execution.review_scope,
            selected_audit_trail_types=execution.selected_audit_trail_types,
            veeva_instance_name=execution.veeva_instance_name,
            veeva_app_name=execution.veeva_app_name,
            vault_dns=execution.vault_dns,
            requested_by=execution.requested_by,
        )
        created = await create_audit_review_job(
            db,
            execution.asset_id,
            create_payload,
            period_basis="SCHEDULED",
            trigger_mode=execution.trigger_mode,
            input_snapshot_extra={
                "schedule_id": str(execution.schedule_id),
                "schedule_run_id": str(execution.run_id),
                "scheduler_trigger_mode": execution.trigger_mode,
            },
        )
        job_id = created.job_id
        await _set_run_job(db, execution, job_id)

        extracted = await extract_audit_review_job(db, job_id)
        extract_summary = extracted.extraction_summary_json
        analyzed = await analyze_audit_review_job(
            db,
            job_id,
            AuditReviewAnalyzeRequest(
                business_timezone=execution.timezone_name,
                business_start_hour=execution.business_start_hour,
                business_end_hour=execution.business_end_hour,
            ),
        )
        analysis_summary = {
            "overall_score": analyzed.overall_score,
            "rating": analyzed.rating,
            "total_records_analyzed": analyzed.total_records_analyzed,
            "total_findings": analyzed.total_findings,
            "finding_counts_by_severity": analyzed.finding_counts_by_severity,
        }
        report = await _generate_and_approve_scheduled_report(db, job_id, execution)
        run = await _finish_schedule_run(
            db,
            execution,
            status_value=AUDIT_REVIEW_SCHEDULE_RUN_STATUS_COMPLETED,
            message="Scheduled audit review completed with approved report generated.",
            job_id=job_id,
            report=report,
            extract_summary=extract_summary,
            analysis_summary=analysis_summary,
        )
        job_detail = await get_audit_review_job(db, job_id)
        return await _response_for_run(db, schedule_id, run, job_detail=job_detail, report=report)
    except AuditReviewServiceError as exc:
        if job_id is not None:
            await _mark_job_failed_safe(db, job_id, exc.message)
        run = await _finish_schedule_run(
            db,
            execution,
            status_value=AUDIT_REVIEW_SCHEDULE_RUN_STATUS_FAILED,
            message="Scheduled audit review failed.",
            error_message=exc.message,
            job_id=job_id,
            extract_summary=extract_summary,
            analysis_summary=analysis_summary,
        )
        return await _response_for_run(db, schedule_id, run)
    except Exception as exc:  # noqa: BLE001
        message = _safe_error_message(exc)
        if job_id is not None:
            await _mark_job_failed_safe(db, job_id, message)
        run = await _finish_schedule_run(
            db,
            execution,
            status_value=AUDIT_REVIEW_SCHEDULE_RUN_STATUS_FAILED,
            message="Scheduled audit review failed.",
            error_message=message,
            job_id=job_id,
            extract_summary=extract_summary,
            analysis_summary=analysis_summary,
        )
        return await _response_for_run(db, schedule_id, run)


async def list_audit_review_schedule_runs(
    db: AsyncSession,
    schedule_id: uuid.UUID,
) -> list[AuditReviewScheduleRunResponse]:
    await _require_schedule(db, schedule_id)
    result = await db.execute(
        select(AuditReviewScheduleRun)
        .where(AuditReviewScheduleRun.schedule_id == schedule_id)
        .order_by(AuditReviewScheduleRun.started_at.desc(), AuditReviewScheduleRun.run_id.desc())
    )
    return [_build_run_response(run) for run in result.scalars().all()]

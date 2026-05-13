import uuid
from io import BytesIO

from fastapi import APIRouter, Depends, Query, status
from fastapi.encoders import jsonable_encoder
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.schemas.audit_review_schema import (
    ApiResponse,
    AuditReviewAiSummaryGenerateRequest,
    AuditReviewAnalyzeRequest,
    AuditReviewJobCreateRequest,
    DismissNotificationRequest,
    PrepareNotificationsRequest,
    AuditReviewReportReviewDecisionRequest,
    AuditReviewReportSubmitReviewRequest,
    AuditReviewSchedulePatchRequest,
    AuditReviewScheduleUpsertRequest,
    SendNotificationRequest,
)
from app.services.audit_review_ai_summary_service import (
    clear_audit_review_ai_summary,
    generate_audit_review_ai_summary,
    get_audit_review_ai_summary,
)
from app.services.audit_review_notification_service import (
    dismiss_audit_review_notification,
    list_asset_audit_review_notifications,
    list_audit_review_report_notifications,
    prepare_audit_review_notifications,
    send_audit_review_notification,
    send_audit_review_report_notifications,
)
from app.services.audit_review_report_service import (
    approve_audit_review_report,
    generate_audit_review_report,
    get_audit_review_report,
    list_audit_review_reports_for_asset,
    reject_audit_review_report,
    submit_audit_review_report_for_review,
)
from app.services.audit_review_pdf_service import (
    build_audit_review_report_html_preview,
    build_audit_review_report_pdf,
)
from app.services.audit_review_service import (
    AuditReviewServiceError,
    analyze_audit_review_job,
    create_audit_review_job,
    extract_audit_review_job,
    get_audit_review_job,
    get_audit_review_job_findings,
    get_audit_review_metadata,
    get_audit_review_job_records,
    get_audit_review_job_scores,
    list_audit_review_jobs_for_asset,
)
from app.services.audit_review_scheduler_service import (
    list_audit_review_schedule_runs,
    list_audit_review_schedules_for_asset,
    run_audit_review_schedule_now,
    run_due_audit_review_schedules,
    update_audit_review_schedule,
    upsert_audit_review_schedule,
)


router = APIRouter(tags=["audit-review"])


def _service_error_response(exc: AuditReviewServiceError) -> JSONResponse:
    return JSONResponse(
        status_code=exc.status_code,
        content=jsonable_encoder(
            {
                "success": False,
                "message": exc.message,
                "data": exc.data,
            }
        ),
    )


@router.get("/api/audit-reviews/metadata", response_model=ApiResponse)
async def audit_review_metadata() -> dict[str, object]:
    data = await get_audit_review_metadata()
    return {
        "success": True,
        "message": "Audit review metadata fetched successfully.",
        "data": data,
    }


@router.post("/asset/{asset_id}/audit-review-jobs", response_model=ApiResponse, status_code=status.HTTP_201_CREATED)
async def audit_review_job_create(
    asset_id: uuid.UUID,
    payload: AuditReviewJobCreateRequest,
    db: AsyncSession = Depends(get_db),
) -> dict[str, object] | JSONResponse:
    try:
        data = await create_audit_review_job(db, asset_id, payload)
    except AuditReviewServiceError as exc:
        return _service_error_response(exc)

    return {
        "success": True,
        "message": "Audit review job created successfully.",
        "data": data,
    }


@router.get("/asset/{asset_id}/audit-review-jobs", response_model=ApiResponse)
async def audit_review_job_list(
    asset_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
) -> dict[str, object] | JSONResponse:
    try:
        data = await list_audit_review_jobs_for_asset(db, asset_id)
    except AuditReviewServiceError as exc:
        return _service_error_response(exc)

    return {
        "success": True,
        "message": "Audit review jobs fetched successfully.",
        "data": data,
    }


@router.get("/asset/{asset_id}/audit-review-reports", response_model=ApiResponse)
async def audit_review_report_list_for_asset(
    asset_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
) -> dict[str, object] | JSONResponse:
    try:
        data = await list_audit_review_reports_for_asset(db, asset_id)
    except AuditReviewServiceError as exc:
        return _service_error_response(exc)

    return {
        "success": True,
        "message": "Audit review reports fetched successfully.",
        "data": data,
    }


@router.get("/asset/{asset_id}/audit-review-notifications", response_model=ApiResponse)
async def asset_audit_review_notifications(
    asset_id: uuid.UUID,
    notification_status: str | None = Query(default=None, alias="status"),
    priority: str | None = Query(default=None),
    limit: int = Query(default=100, ge=1, le=500),
    db: AsyncSession = Depends(get_db),
) -> dict[str, object] | JSONResponse:
    try:
        data = await list_asset_audit_review_notifications(
            db,
            asset_id,
            status=notification_status,
            priority=priority,
            limit=limit,
        )
    except AuditReviewServiceError as exc:
        return _service_error_response(exc)

    return {
        "success": True,
        "message": "Asset audit review notifications fetched successfully.",
        "data": data,
    }


@router.post("/asset/{asset_id}/audit-review-schedules", response_model=ApiResponse, status_code=status.HTTP_201_CREATED)
async def audit_review_schedule_create_or_update(
    asset_id: uuid.UUID,
    payload: AuditReviewScheduleUpsertRequest,
    db: AsyncSession = Depends(get_db),
) -> dict[str, object] | JSONResponse:
    try:
        data = await upsert_audit_review_schedule(db, asset_id, payload)
    except AuditReviewServiceError as exc:
        return _service_error_response(exc)

    return {
        "success": True,
        "message": "Audit review schedule saved successfully.",
        "data": data,
    }


@router.get("/asset/{asset_id}/audit-review-schedules", response_model=ApiResponse)
async def audit_review_schedule_list_for_asset(
    asset_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
) -> dict[str, object] | JSONResponse:
    try:
        data = await list_audit_review_schedules_for_asset(db, asset_id)
    except AuditReviewServiceError as exc:
        return _service_error_response(exc)

    return {
        "success": True,
        "message": "Audit review schedules fetched successfully.",
        "data": data,
    }


@router.patch("/audit-review-schedules/{schedule_id}", response_model=ApiResponse)
async def audit_review_schedule_update(
    schedule_id: uuid.UUID,
    payload: AuditReviewSchedulePatchRequest,
    db: AsyncSession = Depends(get_db),
) -> dict[str, object] | JSONResponse:
    try:
        data = await update_audit_review_schedule(db, schedule_id, payload)
    except AuditReviewServiceError as exc:
        return _service_error_response(exc)

    return {
        "success": True,
        "message": "Audit review schedule updated successfully.",
        "data": data,
    }


@router.post("/audit-review-schedules/{schedule_id}/run-now", response_model=ApiResponse)
async def audit_review_schedule_run_now(
    schedule_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
) -> dict[str, object] | JSONResponse:
    try:
        data = await run_audit_review_schedule_now(db, schedule_id)
    except AuditReviewServiceError as exc:
        return _service_error_response(exc)

    return {
        "success": True,
        "message": "Audit review schedule run processed.",
        "data": data,
    }


@router.post("/audit-review-scheduler/run-due", response_model=ApiResponse)
async def audit_review_scheduler_run_due(
    db: AsyncSession = Depends(get_db),
) -> dict[str, object] | JSONResponse:
    try:
        data = await run_due_audit_review_schedules(db)
    except AuditReviewServiceError as exc:
        return _service_error_response(exc)

    return {
        "success": True,
        "message": "Due audit review schedules processed.",
        "data": data,
    }


@router.get("/audit-review-schedules/{schedule_id}/runs", response_model=ApiResponse)
async def audit_review_schedule_runs(
    schedule_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
) -> dict[str, object] | JSONResponse:
    try:
        data = await list_audit_review_schedule_runs(db, schedule_id)
    except AuditReviewServiceError as exc:
        return _service_error_response(exc)

    return {
        "success": True,
        "message": "Audit review schedule runs fetched successfully.",
        "data": data,
    }


@router.get("/audit-review-jobs/{job_id}", response_model=ApiResponse)
async def audit_review_job_detail(
    job_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
) -> dict[str, object] | JSONResponse:
    try:
        data = await get_audit_review_job(db, job_id)
    except AuditReviewServiceError as exc:
        return _service_error_response(exc)

    return {
        "success": True,
        "message": "Audit review job fetched successfully.",
        "data": data,
    }


@router.post("/audit-review-jobs/{job_id}/extract", response_model=ApiResponse)
async def audit_review_job_extract(
    job_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
) -> dict[str, object] | JSONResponse:
    try:
        data = await extract_audit_review_job(db, job_id)
    except AuditReviewServiceError as exc:
        return _service_error_response(exc)

    return {
        "success": True,
        "message": "Audit trail records extracted successfully.",
        "data": data,
    }


@router.post("/audit-review-jobs/{job_id}/analyze", response_model=ApiResponse)
async def audit_review_job_analyze(
    job_id: uuid.UUID,
    payload: AuditReviewAnalyzeRequest | None = None,
    db: AsyncSession = Depends(get_db),
) -> dict[str, object] | JSONResponse:
    try:
        data = await analyze_audit_review_job(db, job_id, payload or AuditReviewAnalyzeRequest())
    except AuditReviewServiceError as exc:
        return _service_error_response(exc)

    return {
        "success": True,
        "message": "Audit review analysis completed successfully.",
        "data": data,
    }


@router.post("/audit-review-jobs/{job_id}/generate-report", response_model=ApiResponse)
async def audit_review_job_generate_report(
    job_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
) -> dict[str, object] | JSONResponse:
    try:
        data = await generate_audit_review_report(db, job_id)
    except AuditReviewServiceError as exc:
        return _service_error_response(exc)

    return {
        "success": True,
        "message": "Draft audit review report generated successfully.",
        "data": data,
    }


@router.get("/audit-review-jobs/{job_id}/records", response_model=ApiResponse)
async def audit_review_job_records(
    job_id: uuid.UUID,
    include_raw: bool = Query(default=False),
    audit_trail_type: str | None = Query(default=None),
    db: AsyncSession = Depends(get_db),
) -> dict[str, object] | JSONResponse:
    try:
        data = await get_audit_review_job_records(db, job_id, include_raw=include_raw, audit_trail_type=audit_trail_type)
    except AuditReviewServiceError as exc:
        return _service_error_response(exc)

    return {
        "success": True,
        "message": "Audit trail records fetched successfully.",
        "data": data,
    }


@router.get("/audit-review-jobs/{job_id}/findings", response_model=ApiResponse)
async def audit_review_job_findings(
    job_id: uuid.UUID,
    severity: str | None = Query(default=None),
    check_code: str | None = Query(default=None),
    audit_trail_type: str | None = Query(default=None),
    limit: int = Query(default=100, ge=1, le=500),
    db: AsyncSession = Depends(get_db),
) -> dict[str, object] | JSONResponse:
    try:
        data = await get_audit_review_job_findings(
            db,
            job_id,
            severity=severity,
            check_code=check_code,
            audit_trail_type=audit_trail_type,
            limit=limit,
        )
    except AuditReviewServiceError as exc:
        return _service_error_response(exc)

    return {
        "success": True,
        "message": "Audit review findings fetched successfully.",
        "data": data,
    }


@router.get("/audit-review-jobs/{job_id}/scores", response_model=ApiResponse)
async def audit_review_job_scores(
    job_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
) -> dict[str, object] | JSONResponse:
    try:
        data = await get_audit_review_job_scores(db, job_id)
    except AuditReviewServiceError as exc:
        return _service_error_response(exc)

    return {
        "success": True,
        "message": "Audit review scores fetched successfully.",
        "data": data,
    }


@router.get("/audit-review-reports/{report_id}", response_model=ApiResponse)
async def audit_review_report_detail(
    report_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
) -> dict[str, object] | JSONResponse:
    try:
        data = await get_audit_review_report(db, report_id)
    except AuditReviewServiceError as exc:
        return _service_error_response(exc)

    return {
        "success": True,
        "message": "Audit review report fetched successfully.",
        "data": data,
    }


@router.post("/audit-review-reports/{report_id}/generate-ai-summary", response_model=ApiResponse)
async def audit_review_report_generate_ai_summary(
    report_id: uuid.UUID,
    payload: AuditReviewAiSummaryGenerateRequest,
    db: AsyncSession = Depends(get_db),
) -> dict[str, object] | JSONResponse:
    try:
        data = await generate_audit_review_ai_summary(db, report_id, payload)
    except AuditReviewServiceError as exc:
        return _service_error_response(exc)

    return {
        "success": True,
        "message": "Audit review AI summary generated successfully.",
        "data": data,
    }


@router.get("/audit-review-reports/{report_id}/ai-summary", response_model=ApiResponse)
async def audit_review_report_ai_summary(
    report_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
) -> dict[str, object] | JSONResponse:
    try:
        data = await get_audit_review_ai_summary(db, report_id)
    except AuditReviewServiceError as exc:
        return _service_error_response(exc)

    return {
        "success": True,
        "message": "Audit review AI summary fetched successfully.",
        "data": data,
    }


@router.delete("/audit-review-reports/{report_id}/ai-summary", response_model=ApiResponse)
async def audit_review_report_clear_ai_summary(
    report_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
) -> dict[str, object] | JSONResponse:
    try:
        data = await clear_audit_review_ai_summary(db, report_id)
    except AuditReviewServiceError as exc:
        return _service_error_response(exc)

    return {
        "success": True,
        "message": "Audit review AI summary cleared successfully.",
        "data": data,
    }


@router.post("/audit-review-reports/{report_id}/prepare-notifications", response_model=ApiResponse)
async def audit_review_report_prepare_notifications(
    report_id: uuid.UUID,
    payload: PrepareNotificationsRequest,
    db: AsyncSession = Depends(get_db),
) -> dict[str, object] | JSONResponse:
    try:
        data = await prepare_audit_review_notifications(db, report_id, payload)
    except AuditReviewServiceError as exc:
        return _service_error_response(exc)

    return {
        "success": True,
        "message": "Audit review notifications prepared successfully.",
        "data": data,
    }


@router.get("/audit-review-reports/{report_id}/notifications", response_model=ApiResponse)
async def audit_review_report_notifications(
    report_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
) -> dict[str, object] | JSONResponse:
    try:
        data = await list_audit_review_report_notifications(db, report_id)
    except AuditReviewServiceError as exc:
        return _service_error_response(exc)

    return {
        "success": True,
        "message": "Audit review report notifications fetched successfully.",
        "data": data,
    }


@router.post("/audit-review-reports/{report_id}/send-notifications", response_model=ApiResponse)
async def audit_review_report_send_notifications(
    report_id: uuid.UUID,
    payload: SendNotificationRequest,
    db: AsyncSession = Depends(get_db),
) -> dict[str, object] | JSONResponse:
    try:
        data = await send_audit_review_report_notifications(db, report_id, payload)
    except AuditReviewServiceError as exc:
        return _service_error_response(exc)

    return {
        "success": True,
        "message": "Audit review report notifications processed.",
        "data": data,
    }


@router.get("/audit-review-reports/{report_id}/download-pdf")
async def audit_review_report_download_pdf(
    report_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
):
    try:
        download = await build_audit_review_report_pdf(db, report_id)
    except AuditReviewServiceError as exc:
        return _service_error_response(exc)

    return StreamingResponse(
        BytesIO(download.content),
        media_type=download.media_type,
        headers={"Content-Disposition": f'attachment; filename="{download.file_name}"'},
    )


@router.get("/audit-review-reports/{report_id}/preview-html", response_class=HTMLResponse)
async def audit_review_report_preview_html(
    report_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
):
    try:
        html = await build_audit_review_report_html_preview(db, report_id)
    except AuditReviewServiceError as exc:
        return _service_error_response(exc)

    return HTMLResponse(content=html)


@router.post("/audit-review-reports/{report_id}/submit-review", response_model=ApiResponse)
async def audit_review_report_submit_review(
    report_id: uuid.UUID,
    payload: AuditReviewReportSubmitReviewRequest,
    db: AsyncSession = Depends(get_db),
) -> dict[str, object] | JSONResponse:
    try:
        data = await submit_audit_review_report_for_review(db, report_id, payload)
    except AuditReviewServiceError as exc:
        return _service_error_response(exc)

    return {
        "success": True,
        "message": "Audit review report submitted for QA review successfully.",
        "data": data,
    }


@router.post("/audit-review-reports/{report_id}/approve", response_model=ApiResponse)
async def audit_review_report_approve(
    report_id: uuid.UUID,
    payload: AuditReviewReportReviewDecisionRequest,
    db: AsyncSession = Depends(get_db),
) -> dict[str, object] | JSONResponse:
    try:
        data = await approve_audit_review_report(db, report_id, payload)
    except AuditReviewServiceError as exc:
        return _service_error_response(exc)

    return {
        "success": True,
        "message": "Audit review report approved successfully.",
        "data": data,
    }


@router.post("/audit-review-reports/{report_id}/reject", response_model=ApiResponse)
async def audit_review_report_reject(
    report_id: uuid.UUID,
    payload: AuditReviewReportReviewDecisionRequest,
    db: AsyncSession = Depends(get_db),
) -> dict[str, object] | JSONResponse:
    try:
        data = await reject_audit_review_report(db, report_id, payload)
    except AuditReviewServiceError as exc:
        return _service_error_response(exc)

    return {
        "success": True,
        "message": "Audit review report rejected successfully.",
        "data": data,
    }


@router.post("/audit-review-notifications/{notification_id}/send", response_model=ApiResponse)
async def audit_review_notification_send(
    notification_id: uuid.UUID,
    payload: SendNotificationRequest,
    db: AsyncSession = Depends(get_db),
) -> dict[str, object] | JSONResponse:
    try:
        data = await send_audit_review_notification(db, notification_id, payload)
    except AuditReviewServiceError as exc:
        return _service_error_response(exc)

    return {
        "success": True,
        "message": data.message,
        "data": data,
    }


@router.post("/audit-review-notifications/{notification_id}/dismiss", response_model=ApiResponse)
async def audit_review_notification_dismiss(
    notification_id: uuid.UUID,
    payload: DismissNotificationRequest,
    db: AsyncSession = Depends(get_db),
) -> dict[str, object] | JSONResponse:
    try:
        data = await dismiss_audit_review_notification(db, notification_id, payload)
    except AuditReviewServiceError as exc:
        return _service_error_response(exc)

    return {
        "success": True,
        "message": "Audit review notification dismissed successfully.",
        "data": data,
    }

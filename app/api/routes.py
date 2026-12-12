import logging
import uuid
from typing import Any

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Response, status
from fastapi.responses import StreamingResponse

from app.api.auth import (
    check_and_increment_user_quotas,
    check_research_rate_limit,
    check_user_concurrency_limit,
    create_stream_token,
    is_admin_user,
    verify_api_key,
    verify_stream_access,
)
from app.api.events import event_broker
from app.db.run_repo import (
    delete_run_db,
    get_report,
    get_run,
    get_traces,
    list_runs,
    upsert_run,
)
from app.models.enums import RunStatus
from app.models.schemas import (
    ActionResponse,
    DeleteRunResponse,
    ErrorResponse,
    Report,
    ResearchListResponse,
    ResearchRequest,
    ResearchRunResponse,
    ResearchStatusResponse,
    ResearchSummaryItem,
    StreamTokenResponse,
    TraceResponse,
)
from app.persistence.idempotency import get_idempotent_result, save_idempotent_result
from app.persistence.redis_store import redis_store
from app.services.renderer import render_html, render_markdown

logger = logging.getLogger(__name__)

COMMON_ERROR_RESPONSES: dict[int | str, dict[str, Any]] = {
    401: {"model": ErrorResponse, "description": "Missing or invalid authentication"},
    403: {"model": ErrorResponse, "description": "Forbidden"},
    404: {"model": ErrorResponse, "description": "Run not found"},
    429: {"model": ErrorResponse, "description": "Rate limit or quota exceeded"},
}

router = APIRouter(responses=COMMON_ERROR_RESPONSES)


async def _get_owned_run_state(run_id: str, caller_id: str) -> dict[str, Any]:
    """
    Fetches run state from Redis (or SQL fallback if Redis TTL expired) and verifies ownership.
    Returns 404 for missing or non-owned runs.
    """
    state = redis_store.get_run_state(run_id)
    if state is None:
        db_run = await get_run(run_id)
        if db_run is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Research run '{run_id}' not found.",
            )
        state = {
            "run_id": db_run.id,
            "owner_id": db_run.owner_id,
            "question": db_run.question,
            "status": db_run.status,
            "current_node": db_run.current_node,
            "total_tokens": db_run.total_tokens,
            "total_usd_cost": db_run.total_cost_usd,
            "error": db_run.error,
            "partial": db_run.partial,
            "degradation_reason": db_run.degradation_reason,
        }

    if not is_admin_user(caller_id) and state.get("owner_id") != caller_id:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Research run '{run_id}' not found.",
        )
    return state


async def _get_report_json(run_id: str) -> str | None:
    raw = redis_store.get_final_report(run_id)
    if raw is not None:
        return raw
    return await get_report(run_id)


@router.get("", response_model=ResearchListResponse)
async def list_research_runs(
    status_filter: str | None = Query(None, alias="status"),
    limit: int = Query(20, ge=1, le=100),
    offset: int = Query(0, ge=0),
    caller_id: str = Depends(verify_api_key),
) -> ResearchListResponse:
    """Lists research runs owned by the caller with pagination and optional status filtering."""
    owner_scope = None if is_admin_user(caller_id) else caller_id
    rows, total = await list_runs(
        owner_id=owner_scope,
        status_filter=status_filter,
        limit=limit,
        offset=offset,
    )
    items = [
        ResearchSummaryItem(
            run_id=r.id,
            question=r.question,
            status=r.status,
            total_tokens=r.total_tokens,
            total_cost_usd=r.total_cost_usd,
            created_at=r.created_at.isoformat() if r.created_at else None,
            completed_at=r.completed_at.isoformat() if r.completed_at else None,
        )
        for r in rows
    ]
    return ResearchListResponse(items=items, total=total, limit=limit, offset=offset)


@router.post("", response_model=ResearchRunResponse, status_code=status.HTTP_202_ACCEPTED)
async def create_research_run(
    request: ResearchRequest,
    idempotency_key: str | None = Header(None, alias="Idempotency-Key"),
    caller_id: str = Depends(verify_api_key),
) -> ResearchRunResponse:
    """
    Validates, persists, and enqueues a new multi-agent research workflow to Redis Streams.
    Supports Idempotency-Key header to deduplicate retries.
    """
    if idempotency_key:
        scoped_idem = f"{caller_id}:{idempotency_key.strip()}"
        cached = get_idempotent_result(scoped_idem)
        if cached:
            return ResearchRunResponse.model_validate(cached)

    check_research_rate_limit(caller_id)
    await check_user_concurrency_limit(caller_id)
    await check_and_increment_user_quotas(caller_id)
    run_id = f"run_{uuid.uuid4().hex[:12]}"

    initial_state = {
        "run_id": run_id,
        "owner_id": caller_id,
        "question": request.question,
        "status": RunStatus.QUEUED,
        "start_time": None,
        "total_tokens": 0,
        "total_usd_cost": 0.0,
        "step_index": 0,
        "require_approval": request.require_approval,
        "approved": False,
        "cancelled": False,
    }

    # Save initial state to Redis and SQL DB BEFORE XADD
    redis_store.save_run_state(run_id, initial_state)
    await upsert_run(
        run_id=run_id,
        owner_id=caller_id,
        question=request.question,
        status=RunStatus.QUEUED,
    )
    event_broker.publish_event(run_id, "initialized", {"run_id": run_id, "question": request.question})

    # XADD to research:jobs stream (ResearchStreamWorker is the sole executor)
    try:
        client = redis_store.get_client()
        job_data = {
            "run_id": run_id,
            "owner_id": caller_id,
            "question": request.question,
            "require_approval": str(request.require_approval).lower(),
            "type": "initial",
        }
        client.xadd("research:jobs", job_data)
    except Exception as e:
        logger.exception(f"Failed to enqueue research job for {run_id}: {e}")
        redis_store.save_run_state(run_id, {"status": RunStatus.FAILED, "error": f"Failed to enqueue to stream: {e}"})
        await upsert_run(run_id=run_id, status=RunStatus.FAILED, error=f"Failed to enqueue to stream: {e}")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Failed to enqueue research job to stream.",
        )

    resp = ResearchRunResponse(
        run_id=run_id,
        status=RunStatus.QUEUED,
        message="Research run dispatched. Query status at GET /v1/research/{id} or stream events at GET /v1/research/{id}/events.",
    )
    if idempotency_key:
        save_idempotent_result(f"{caller_id}:{idempotency_key.strip()}", resp.model_dump(mode="json"))
    return resp


@router.get("/{run_id}", response_model=ResearchStatusResponse)
async def get_research_status(
    run_id: str,
    caller_id: str = Depends(verify_api_key),
) -> ResearchStatusResponse:
    """Retrieves current workflow status, progress metrics, and final report upon completion."""
    state = await _get_owned_run_state(run_id, caller_id)

    final_report = None
    raw_report_json = await _get_report_json(run_id)
    if raw_report_json:
        try:
            final_report = Report.model_validate_json(raw_report_json)
        except Exception:
            final_report = None

    plan_dict = state.get("plan")
    total_sq = len(plan_dict.get("sub_questions", [])) if plan_dict and isinstance(plan_dict, dict) else 0
    completed_sq = len(state.get("completed_subquestion_ids", []))

    return ResearchStatusResponse(
        run_id=run_id,
        status=state.get("status", RunStatus.QUEUED),
        progress_subquestions=completed_sq,
        total_subquestions=total_sq,
        total_tokens=state.get("total_tokens", 0),
        total_cost_usd=state.get("total_usd_cost", 0.0),
        current_node=state.get("current_node"),
        report=final_report,
        error=state.get("error"),
        partial=state.get("partial", False),
        degradation_reason=state.get("degradation_reason"),
    )


@router.post("/{run_id}/stream-token", response_model=StreamTokenResponse)
@router.get("/{run_id}/stream-token", response_model=StreamTokenResponse)
async def get_stream_token(
    run_id: str,
    caller_id: str = Depends(verify_api_key),
) -> StreamTokenResponse:
    """Generates a short-lived (60s), run-scoped HMAC token for browser EventSource SSE connections."""
    await _get_owned_run_state(run_id, caller_id)
    token = create_stream_token(run_id=run_id, owner_id=caller_id, ttl_seconds=60)
    return StreamTokenResponse(run_id=run_id, token=token, expires_in=60)


@router.get("/{run_id}/events")
@router.get("/{run_id}/stream")
async def stream_research_events(
    run_id: str,
    last_event_id: str | None = Header(None, alias="Last-Event-ID"),
    caller_id: str = Depends(verify_stream_access),
):
    """Server-Sent Events (SSE) live progress stream with Last-Event-ID replay."""
    last_id_num = None
    if last_event_id:
        try:
            last_id_num = int(last_event_id)
        except ValueError:
            pass

    return StreamingResponse(
        event_broker.event_generator(run_id, last_id_num),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.get("/{run_id}/trace", response_model=TraceResponse)
async def get_research_trace(
    run_id: str,
    caller_id: str = Depends(verify_api_key),
) -> TraceResponse:
    """Retrieves full ordered step audit log with token, cost, latency, and tool invocations."""
    await _get_owned_run_state(run_id, caller_id)
    raw_steps = redis_store.get_trace_steps(run_id)
    if not raw_steps:
        raw_steps = await get_traces(run_id)

    total_tokens = sum(s.get("total_tokens", 0) for s in raw_steps)
    total_cost = sum(s.get("usd_cost", 0.0) for s in raw_steps)
    total_latency = sum(s.get("latency_ms", 0.0) for s in raw_steps)

    return TraceResponse(
        run_id=run_id,
        total_steps=len(raw_steps),
        total_tokens=total_tokens,
        total_cost_usd=round(total_cost, 6),
        total_latency_ms=round(total_latency, 2),
        steps=raw_steps,
    )


@router.get("/{run_id}/report.md", response_class=Response)
async def get_report_markdown(
    run_id: str,
    caller_id: str = Depends(verify_api_key),
) -> Response:
    """Exports synthesized final report in clean GitHub-flavored Markdown."""
    await _get_owned_run_state(run_id, caller_id)
    raw_json = await _get_report_json(run_id)
    if not raw_json:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Report for run '{run_id}' not found or run still in progress.",
        )
    try:
        report = Report.model_validate_json(raw_json)
        md_text = render_markdown(report)
        return Response(content=md_text, media_type="text/markdown; charset=utf-8")
    except Exception as e:
        logger.exception(f"Failed to render Markdown report: {e}")
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Failed to format report.")


@router.get("/{run_id}/report.html", response_class=Response)
async def get_report_html(
    run_id: str,
    caller_id: str = Depends(verify_api_key),
) -> Response:
    """Exports interactive, styled HTML research report with jump-links to cited references."""
    await _get_owned_run_state(run_id, caller_id)
    raw_json = await _get_report_json(run_id)
    if not raw_json:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Report for run '{run_id}' not found or run still in progress.",
        )
    try:
        report = Report.model_validate_json(raw_json)
        html_text = render_html(report, run_id=run_id)
        return Response(content=html_text, media_type="text/html; charset=utf-8")
    except Exception as e:
        logger.exception(f"Failed to render HTML report: {e}")
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Failed to format report.")


@router.get("/{run_id}/run.json")
async def get_run_bundle(
    run_id: str,
    caller_id: str = Depends(verify_api_key),
) -> dict[str, Any]:
    """Exports entire execution bundle: status, run state, final report, and granular step trace."""
    state = await _get_owned_run_state(run_id, caller_id)
    raw_report = await _get_report_json(run_id)
    final_report = None
    if raw_report:
        try:
            final_report = Report.model_validate_json(raw_report)
        except Exception:
            final_report = None

    raw_steps = redis_store.get_trace_steps(run_id)
    if not raw_steps:
        raw_steps = await get_traces(run_id)
    return {
        "run_id": run_id,
        "state": state,
        "report": final_report,
        "trace": raw_steps,
    }


@router.delete("/{run_id}", response_model=DeleteRunResponse)
async def delete_research_run(
    run_id: str,
    caller_id: str = Depends(verify_api_key),
) -> DeleteRunResponse:
    """Deletes all persistent state, trace logs, and reports from both Redis and SQL DB."""
    await _get_owned_run_state(run_id, caller_id)
    redis_store.delete_run(run_id)
    await delete_run_db(run_id)
    event_broker.publish_event(run_id, "deleted", {"run_id": run_id})
    return DeleteRunResponse(status="deleted", run_id=run_id)


@router.post("/{run_id}/approve", response_model=ActionResponse, status_code=status.HTTP_200_OK)
async def approve_research_run(
    run_id: str,
    caller_id: str = Depends(verify_api_key),
) -> ActionResponse:
    """Human approval gate: Approves a paused research run and resumes synthesis."""
    state = await _get_owned_run_state(run_id, caller_id)

    curr_status = state.get("status")
    if curr_status is not None and hasattr(curr_status, "value"):
        curr_status = curr_status.value

    if curr_status in (RunStatus.RUNNING.value, "running", RunStatus.COMPLETED.value, "completed"):
        return ActionResponse(status=str(curr_status), message=f"Run '{run_id}' is already {curr_status}.")

    transitioned = redis_store.transition_run_status(
        run_id,
        from_status=RunStatus.AWAITING_APPROVAL,
        to_status=RunStatus.RUNNING,
    )
    if not transitioned:
        raise HTTPException(
            status_code=409,
            detail=f"Cannot approve run with status '{curr_status}'. Run must be in 'awaiting_approval'.",
        )

    await upsert_run(run_id=run_id, status=RunStatus.RUNNING)
    event_broker.publish_event(run_id, "approved", {"message": "Human approval granted; resuming synthesis."})
    try:
        client = redis_store.get_client()
        client.xadd("research:jobs", {"run_id": run_id, "type": "resume"})
    except Exception as e:
        logger.exception(f"Failed to enqueue resume job for {run_id}: {e}")
        redis_store.save_run_state(run_id, {"status": RunStatus.FAILED, "error": str(e)})
        await upsert_run(run_id=run_id, status=RunStatus.FAILED, error=str(e))
        raise HTTPException(status_code=503, detail="Failed to enqueue resume job.")

    return ActionResponse(status="approved", message=f"Run '{run_id}' approved. Resuming synthesis.")


@router.post("/{run_id}/reject", response_model=ActionResponse, status_code=status.HTTP_200_OK)
async def reject_research_run(
    run_id: str,
    caller_id: str = Depends(verify_api_key),
) -> ActionResponse:
    """Human approval gate: Rejects synthesis and marks the run cancelled."""
    state = await _get_owned_run_state(run_id, caller_id)
    curr_status = state.get("status")
    if curr_status is not None and hasattr(curr_status, "value"):
        curr_status = curr_status.value

    transitioned = redis_store.transition_run_status(
        run_id,
        from_status=RunStatus.AWAITING_APPROVAL,
        to_status=RunStatus.CANCELLED,
    )
    if not transitioned:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Cannot reject run with status '{curr_status}'. Run must be in 'awaiting_approval'.",
        )

    redis_store.save_run_state(
        run_id,
        {"status": RunStatus.CANCELLED, "cancelled": True, "message": "Rejected by reviewer"},
    )
    await upsert_run(run_id=run_id, status=RunStatus.CANCELLED)
    event_broker.publish_event(run_id, "cancelled", {"reason": "Rejected by human reviewer"})
    return ActionResponse(status="cancelled", message=f"Run '{run_id}' rejected and cancelled.")


@router.post("/{run_id}/cancel", response_model=ActionResponse, status_code=status.HTTP_200_OK)
async def cancel_research_run(
    run_id: str,
    caller_id: str = Depends(verify_api_key),
) -> ActionResponse:
    """Cancels an ongoing research workflow."""
    state = await _get_owned_run_state(run_id, caller_id)

    curr_status = state.get("status")
    if curr_status is not None and hasattr(curr_status, "value"):
        curr_status = curr_status.value

    terminal_statuses = (
        RunStatus.COMPLETED.value,
        RunStatus.FAILED.value,
        RunStatus.CANCELLED.value,
        "completed",
        "failed",
        "cancelled",
        "needs_review",
    )
    if curr_status in terminal_statuses:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Run '{run_id}' is already in terminal status '{curr_status}'.",
        )

    client = redis_store.get_client()
    client.set(f"research:cancel:{run_id}", "1", ex=86400)
    redis_store.save_run_state(run_id, {"status": RunStatus.CANCELLED, "cancelled": True})
    await upsert_run(run_id=run_id, status=RunStatus.CANCELLED)
    event_broker.publish_event(run_id, "cancelled", {"reason": "Explicit user cancellation"})
    redis_store.release_lock(run_id)
    return ActionResponse(status="cancelled", message=f"Run '{run_id}' marked cancelled.")

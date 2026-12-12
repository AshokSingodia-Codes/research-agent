import asyncio
import logging
import uuid
from typing import Any

from fastapi import APIRouter, Depends, Header, HTTPException, Response, status
from fastapi.responses import StreamingResponse

from app.api.auth import (
    check_and_increment_user_quotas,
    check_research_rate_limit,
    create_stream_token,
    is_admin_user,
    record_user_usd_usage,
    verify_api_key,
    verify_stream_access,
)
from app.api.events import event_broker
from app.config import settings
from app.graph.builder import build_research_graph
from app.models.enums import RunStatus
from app.models.schemas import (
    Report,
    ResearchRequest,
    ResearchRunResponse,
    ResearchStatusResponse,
)
from app.persistence.checkpointer import checkpointer
from app.persistence.redis_store import redis_store
from app.persistence.worker import worker
from app.services.citation_validator import validate_citations
from app.services.renderer import render_html, render_markdown

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/research", tags=["Research Workflows"])


def _get_owned_run_state(run_id: str, caller_id: str) -> dict[str, Any]:
    """Fetches run state and verifies ownership. Returns 404 for missing or non-owned runs."""
    state = redis_store.get_run_state(run_id)
    if not state:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Research run '{run_id}' not found.",
        )
    if not is_admin_user(caller_id) and state.get("owner_id") != caller_id:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Research run '{run_id}' not found.",
        )
    return state


@router.post("", response_model=ResearchRunResponse, status_code=status.HTTP_202_ACCEPTED)
async def create_research_run(
    request: ResearchRequest,
    caller_id: str = Depends(verify_api_key),
) -> ResearchRunResponse:
    """
    Initializes a new multi-agent research workflow.
    Saves initial state before XADD and returns 202 Accepted.
    Jobs are processed asynchronously by stream workers.
    """
    check_research_rate_limit(caller_id)
    check_and_increment_user_quotas(caller_id)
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

    # Save initial state BEFORE XADD
    redis_store.save_run_state(run_id, initial_state)
    event_broker.publish_event(run_id, "initialized", {"run_id": run_id, "question": request.question})

    # XADD to research:jobs stream
    try:
        client = redis_store.get_client()
        job_data = {
            "run_id": run_id,
            "question": request.question,
            "require_approval": str(request.require_approval).lower(),
            "type": "initial",
        }
        client.xadd("research:jobs", job_data)
        redis_store.sync_to_disk(force=True)
        # In fake redis mode, start background worker task directly for instantaneous execution
        if settings.use_fake_redis:
            worker.start_research_task(
                run_id=run_id,
                question=request.question,
                require_approval=request.require_approval,
            )
    except Exception as e:
        logger.exception(f"Failed to enqueue research job for {run_id}: {e}")
        redis_store.save_run_state(run_id, {"status": RunStatus.FAILED, "error": f"Failed to enqueue to stream: {e}"})
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Failed to enqueue research job to stream.",
        )

    return ResearchRunResponse(
        run_id=run_id,
        status=RunStatus.QUEUED,
        message="Research run dispatched. Query status at GET /research/{id} or stream events at GET /research/{id}/events.",
    )


@router.get("/{run_id}", response_model=ResearchStatusResponse)
async def get_research_status(
    run_id: str,
    caller_id: str = Depends(verify_api_key),
) -> ResearchStatusResponse:
    """Retrieves current workflow status, progress metrics, and final report upon completion."""
    state = _get_owned_run_state(run_id, caller_id)

    # Check for completed report
    final_report = None
    raw_report_json = redis_store.get_final_report(run_id)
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


@router.post("/{run_id}/stream-token")
@router.get("/{run_id}/stream-token")
async def get_stream_token(
    run_id: str,
    caller_id: str = Depends(verify_api_key),
) -> dict[str, Any]:
    """Generates a short-lived (60s), run-scoped HMAC token for browser EventSource SSE connections."""
    _get_owned_run_state(run_id, caller_id)
    token = create_stream_token(run_id=run_id, owner_id=caller_id, ttl_seconds=60)
    return {
        "run_id": run_id,
        "token": token,
        "expires_in": 60,
    }


@router.get("/{run_id}/events")
@router.get("/{run_id}/stream")
async def stream_research_events(
    run_id: str,
    last_event_id: str | None = Header(None, alias="Last-Event-ID"),
    caller_id: str = Depends(verify_stream_access),
):
    """
    Server-Sent Events (SSE) live progress stream.
    Supports reconnection playback via the Last-Event-ID header.
    Accessible via both /events and /stream (for frontend compatibility).
    """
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


@router.get("/{run_id}/trace")
async def get_research_trace(
    run_id: str,
    caller_id: str = Depends(verify_api_key),
) -> dict[str, Any]:
    """Retrieves full ordered step audit log with token, cost, latency, and tool invocations."""
    _get_owned_run_state(run_id, caller_id)
    raw_steps = redis_store.get_trace_steps(run_id)
    total_tokens = sum(s.get("total_tokens", 0) for s in raw_steps)
    total_cost = sum(s.get("usd_cost", 0.0) for s in raw_steps)
    total_latency = sum(s.get("latency_ms", 0.0) for s in raw_steps)

    return {
        "run_id": run_id,
        "total_steps": len(raw_steps),
        "total_tokens": total_tokens,
        "total_cost_usd": round(total_cost, 6),
        "total_latency_ms": round(total_latency, 2),
        "steps": raw_steps,
    }


@router.get("/{run_id}/report.md", response_class=Response)
async def get_report_markdown(
    run_id: str,
    caller_id: str = Depends(verify_api_key),
) -> Response:
    """Exports synthesized final report in clean GitHub-flavored Markdown."""
    _get_owned_run_state(run_id, caller_id)
    raw_json = redis_store.get_final_report(run_id)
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
    _get_owned_run_state(run_id, caller_id)
    raw_json = redis_store.get_final_report(run_id)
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
    state = _get_owned_run_state(run_id, caller_id)

    raw_report = redis_store.get_final_report(run_id)
    final_report = None
    if raw_report:
        try:
            final_report = Report.model_validate_json(raw_report)
        except Exception:
            final_report = None

    raw_steps = redis_store.get_trace_steps(run_id)
    return {
        "run_id": run_id,
        "state": state,
        "report": final_report,
        "trace": raw_steps,
    }


@router.delete("/{run_id}")
async def delete_research_run(
    run_id: str,
    caller_id: str = Depends(verify_api_key),
) -> dict[str, Any]:
    """Deletes all persistent state, trace logs, and reports associated with a research run."""
    _get_owned_run_state(run_id, caller_id)

    redis_store.delete_run(run_id)
    event_broker.publish_event(run_id, "deleted", {"run_id": run_id})
    return {"status": "deleted", "run_id": run_id}


@router.post("/{run_id}/approve", status_code=status.HTTP_200_OK)
async def approve_research_run(
    run_id: str,
    caller_id: str = Depends(verify_api_key),
) -> dict[str, str]:
    """Human approval gate: Approves a paused research run and resumes synthesis."""
    state = _get_owned_run_state(run_id, caller_id)

    curr_status = state.get("status")
    if hasattr(curr_status, "value"):
        curr_status = curr_status.value

    # If already running or completed, return idempotent 200 without starting a second resume
    if curr_status in (RunStatus.RUNNING.value, "running", RunStatus.COMPLETED.value, "completed"):
        return {"status": str(curr_status), "message": f"Run '{run_id}' is already {curr_status}."}

    # Atomic compare-and-set from awaiting_approval to running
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

    event_broker.publish_event(run_id, "approved", {"message": "Human approval granted; resuming synthesis."})
    try:
        client = redis_store.get_client()
        client.xadd("research:jobs", {"run_id": run_id, "type": "resume"})
    except Exception as e:
        logger.exception(f"Failed to enqueue resume job for {run_id}: {e}")
        redis_store.save_run_state(run_id, {"status": RunStatus.FAILED, "error": str(e)})
        raise HTTPException(status_code=503, detail="Failed to enqueue resume job.")

    return {"status": "approved", "message": f"Run '{run_id}' approved. Resuming synthesis."}


@router.post("/{run_id}/reject", status_code=status.HTTP_200_OK)
async def reject_research_run(
    run_id: str,
    caller_id: str = Depends(verify_api_key),
) -> dict[str, str]:
    """Human approval gate: Rejects synthesis and marks the run cancelled."""
    state = _get_owned_run_state(run_id, caller_id)
    curr_status = state.get("status")
    if hasattr(curr_status, "value"):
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
    event_broker.publish_event(run_id, "cancelled", {"reason": "Rejected by human reviewer"})
    return {"status": "cancelled", "message": f"Run '{run_id}' rejected and cancelled."}


@router.post("/{run_id}/cancel", status_code=status.HTTP_200_OK)
async def cancel_research_run(
    run_id: str,
    caller_id: str = Depends(verify_api_key),
) -> dict[str, str]:
    """Cancels an ongoing research workflow."""
    state = _get_owned_run_state(run_id, caller_id)

    curr_status = state.get("status")
    if hasattr(curr_status, "value"):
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
    event_broker.publish_event(run_id, "cancelled", {"reason": "Explicit user cancellation"})
    redis_store.release_lock(run_id)
    return {"status": "cancelled", "message": f"Run '{run_id}' marked cancelled."}


# --- Background Execution Helpers ---


async def _execute_research_workflow(run_id: str, question: str, require_approval: bool) -> None:
    """Executes the workflow graph, records events, validates citations, and persists reports."""
    token = redis_store.acquire_lock(run_id, timeout_seconds=120.0)
    if not token:
        logger.warning(f"Could not acquire lock for run {run_id}; already running.")
        return

    try:
        import time

        curr = redis_store.get_run_state(run_id)
        if curr and curr.get("status") == RunStatus.CANCELLED:
            return

        graph = build_research_graph(checkpointer=checkpointer, interrupt_before_write=require_approval)
        config = {"configurable": {"thread_id": run_id}}

        initial_state = {
            "run_id": run_id,
            "question": question,
            "status": RunStatus.PLANNING,
            "start_time": time.time(),
            "total_tokens": 0,
            "total_usd_cost": 0.0,
            "step_index": 0,
            "require_approval": require_approval,
            "approved": False,
            "cancelled": False,
        }

        final_state = await graph.ainvoke(initial_state, config=config)

        # Check if paused before write
        curr_state = await graph.aget_state(config)
        if curr_state.next and "write" in curr_state.next:
            redis_store.save_run_state(
                run_id,
                {
                    "run_id": run_id,
                    "status": RunStatus.AWAITING_APPROVAL,
                    "completed_subquestion_ids": curr_state.values.get("completed_subquestion_ids", []),
                    "plan": curr_state.values.get("plan").model_dump() if curr_state.values.get("plan") else None,
                },
            )
            event_broker.publish_event(run_id, "approval_requested", {"run_id": run_id})
            redis_store.release_lock(run_id, token)
            return

        # Complete run
        await _finalize_completed_state(run_id, final_state)

    except Exception as e:
        logger.exception(f"Error in research run {run_id}: {e}")
        redis_store.save_run_state(run_id, {"status": RunStatus.FAILED, "error": str(e)})
        event_broker.publish_event(run_id, "failed", {"error": str(e)})
    finally:
        redis_store.release_lock(run_id, token)


async def _resume_approved_workflow(run_id: str) -> None:
    """Resumes an approved workflow from the write interrupt."""
    token = None
    for attempt in range(5):
        token = redis_store.acquire_lock(run_id, timeout_seconds=60.0)
        if token:
            break
        await asyncio.sleep(0.05 * (2**attempt))

    if not token:
        logger.warning(f"Could not acquire lock to resume run {run_id}; another worker holds the lock.")
        return

    try:
        graph = build_research_graph(checkpointer=checkpointer, interrupt_before_write=False)
        config = {"configurable": {"thread_id": run_id}}

        final_state = await graph.ainvoke(None, config=config)

        await _finalize_completed_state(run_id, final_state)

    except Exception as e:
        logger.exception(f"Error resuming run {run_id}: {e}")
        redis_store.save_run_state(run_id, {"status": RunStatus.FAILED, "error": str(e)})
    finally:
        redis_store.release_lock(run_id, token)


async def _finalize_completed_state(run_id: str, final_state: dict[str, Any]) -> None:
    """Validates citations, updates coverage, persists final report, and emits completion event."""
    # Check if run was cancelled while workflow was executing
    client = redis_store.get_client()
    if client and client.get(f"research:cancel:{run_id}"):
        logger.info(f"Run {run_id} was cancelled; skipping final report persistence.")
        redis_store.save_run_state(run_id, {"status": RunStatus.CANCELLED, "cancelled": True})
        return

    report: Report | None = final_state.get("final_report")
    findings = final_state.get("findings", [])

    if report:
        # Validate citation grounding
        validated_report, coverage, warnings = validate_citations(
            report=report,
            verified_findings=findings,
        )

        final_status = RunStatus.COMPLETED
        if coverage < settings.citation_coverage_threshold:
            final_status = RunStatus.NEEDS_REVIEW

        validated_report_json = validated_report.model_dump_json()
        redis_store.save_final_report(run_id, validated_report_json)

        redis_store.save_run_state(
            run_id,
            {
                "run_id": run_id,
                "status": final_status,
                "total_tokens": final_state.get("total_tokens", 0),
                "total_usd_cost": final_state.get("total_usd_cost", 0.0),
                "partial": final_state.get("partial", False),
                "degradation_reason": final_state.get("degradation_reason"),
            },
        )
        saved_state = redis_store.get_run_state(run_id) or {}
        record_user_usd_usage(saved_state.get("owner_id"), float(final_state.get("total_usd_cost", 0.0)))

        # Store traces
        for trace in final_state.get("trace_log", []):
            if hasattr(trace, "model_dump"):
                redis_store.append_trace_step(run_id, trace.model_dump())
            elif isinstance(trace, dict):
                redis_store.append_trace_step(run_id, trace)

        event_broker.publish_event(
            run_id,
            "completed",
            {
                "status": final_status,
                "citation_coverage": coverage,
                "warnings": warnings,
            },
        )

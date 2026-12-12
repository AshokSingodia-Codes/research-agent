import json
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import delete, func, select

from app.config import settings
from app.db.models import ReportRecord, Run, TraceStepRecord, User
from app.db.session import get_db_session

TERMINAL_STATUSES = {"completed", "failed", "cancelled", "needs_review"}
ACTIVE_STATUSES = (
    "queued",
    "planning",
    "researching",
    "reviewing",
    "writing",
    "awaiting_approval",
    "in_progress",
    "running",
)
ACTIVE_STATUSES = ("queued", "planning", "researching", "reviewing", "writing", "awaiting_approval", "in_progress", "running")


async def count_active_runs(owner_id: str) -> int:
    """Counts active (non-terminal) runs owned by the given user."""
    async with get_db_session() as s:
        stmt = select(func.count()).select_from(Run).where(Run.owner_id == owner_id, Run.status.in_(ACTIVE_STATUSES))
        return int((await s.execute(stmt)).scalar() or 0)


async def count_active_runs(owner_id: str) -> int:
    """Counts active (non-terminal) runs owned by the given user."""
    async with get_db_session() as s:
        stmt = (
            select(func.count())
            .select_from(Run)
            .where(Run.owner_id == owner_id, Run.status.in_(ACTIVE_STATUSES))
        )
        return int((await s.execute(stmt)).scalar() or 0)


def _status_str(status: Any) -> str:
    return status.value if hasattr(status, "value") else str(status)


async def upsert_run(
    run_id: str,
    owner_id: str | None = None,
    question: str | None = None,
    status: Any | None = None,
    current_node: str | None = None,
    total_tokens: int | None = None,
    total_cost_usd: float | None = None,
    error: str | None = None,
    partial: bool | None = None,
    degradation_reason: str | None = None,
) -> None:
    """Creates or updates a durable Run record in the SQL database."""
    async with get_db_session() as s:
        run = await s.get(Run, run_id)
        now = datetime.now(UTC)
        if run is None:
            resolved_owner = owner_id or "unknown"
            # Ensure owner User row exists for FK integrity when tests seed runs directly
            owner_row = await s.get(User, resolved_owner)
            if owner_row is None:
                s.add(User(id=resolved_owner, is_active=True))
                await s.flush()
            run = Run(
                id=run_id,
                owner_id=resolved_owner,
                question=question or "",
                status=_status_str(status or "queued"),
                current_node=current_node,
                total_tokens=total_tokens or 0,
                total_cost_usd=total_cost_usd or 0.0,
                error=error,
                partial=bool(partial) if partial is not None else False,
                degradation_reason=degradation_reason,
                created_at=now,
                updated_at=now,
            )
            if run.status in TERMINAL_STATUSES:
                run.completed_at = now
            s.add(run)
        else:
            if status is not None:
                run.status = _status_str(status)
                if run.status in TERMINAL_STATUSES and run.completed_at is None:
                    run.completed_at = now
            if current_node is not None:
                run.current_node = current_node
            if total_tokens is not None:
                run.total_tokens = total_tokens
            if total_cost_usd is not None:
                run.total_cost_usd = total_cost_usd
            if error is not None:
                run.error = error
            if partial is not None:
                run.partial = bool(partial)
            if degradation_reason is not None:
                run.degradation_reason = degradation_reason
            run.updated_at = now


async def get_run(run_id: str) -> Run | None:
    async with get_db_session() as s:
        return await s.get(Run, run_id)


async def list_runs(
    owner_id: str | None = None,
    status_filter: str | None = None,
    limit: int = 20,
    offset: int = 0,
) -> tuple[list[Run], int]:
    """Returns paginated Run rows and total count, optionally scoped to owner_id and status."""
    async with get_db_session() as s:
        stmt = select(Run)
        count_stmt = select(func.count()).select_from(Run)
        if owner_id is not None:
            stmt = stmt.where(Run.owner_id == owner_id)
            count_stmt = count_stmt.where(Run.owner_id == owner_id)
        if status_filter:
            stmt = stmt.where(Run.status == status_filter)
            count_stmt = count_stmt.where(Run.status == status_filter)

        total = int((await s.execute(count_stmt)).scalar() or 0)
        stmt = stmt.order_by(Run.created_at.desc()).limit(limit).offset(offset)
        rows = list((await s.execute(stmt)).scalars().all())
        return rows, total


async def save_report(run_id: str, report_json: str) -> None:
    async with get_db_session() as s:
        existing = await s.get(ReportRecord, run_id)
        if existing is None:
            s.add(ReportRecord(run_id=run_id, report_json=report_json))
        else:
            existing.report_json = report_json


async def get_report(run_id: str) -> str | None:
    async with get_db_session() as s:
        row = await s.get(ReportRecord, run_id)
        return row.report_json if row is not None else None


async def append_trace(run_id: str, step_data: dict[str, Any]) -> None:
    step_id = str(step_data.get("step_id") or "")
    if not step_id:
        return
    async with get_db_session() as s:
        exists_stmt = select(TraceStepRecord.id).where(
            TraceStepRecord.run_id == run_id,
            TraceStepRecord.step_id == step_id,
        )
        if (await s.execute(exists_stmt)).first() is not None:
            return
        s.add(
            TraceStepRecord(
                run_id=run_id,
                step_id=step_id,
                agent=str(step_data.get("agent", "")),
                provider=str(step_data.get("provider", "")),
                model=str(step_data.get("model", "")),
                tokens_in=int(step_data.get("tokens_in", 0)),
                tokens_out=int(step_data.get("tokens_out", 0)),
                total_tokens=int(step_data.get("total_tokens", 0)),
                usd_cost=float(step_data.get("usd_cost", 0.0)),
                latency_ms=float(step_data.get("latency_ms", 0.0)),
                error=step_data.get("error"),
                step_json=json.dumps(step_data, default=str),
            )
        )


async def get_traces(run_id: str) -> list[dict[str, Any]]:
    async with get_db_session() as s:
        stmt = select(TraceStepRecord).where(TraceStepRecord.run_id == run_id).order_by(TraceStepRecord.id.asc())
        rows = (await s.execute(stmt)).scalars().all()
        res: list[dict[str, Any]] = []
        for r in rows:
            try:
                res.append(json.loads(r.step_json))
            except Exception:
                pass
        return res


async def delete_run_db(run_id: str) -> bool:
    async with get_db_session() as s:
        run = await s.get(Run, run_id)
        if run is None:
            return False
        await s.delete(run)
        return True


async def purge_expired_runs(retention_days: int | None = None) -> int:
    """Deletes runs (and cascaded reports/traces) older than retention_days. Returns deleted row count."""
    days = retention_days if retention_days is not None else settings.run_retention_days
    cutoff = datetime.now(UTC) - timedelta(days=days)
    async with get_db_session() as s:
        res = await s.execute(delete(Run).where(Run.created_at < cutoff))
        return int(res.rowcount or 0)

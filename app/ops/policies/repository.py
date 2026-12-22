from __future__ import annotations

import logging

from sqlalchemy import func, insert, select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.ops.core.errors import OptimisticLockConflictError, RepositoryNotFoundError
from app.ops.core.outbox import insert_domain_outbox, precheck_body_size, resolve_trace_id
from app.ops.policies.models import PolicyDoc
from app.ops.policies.schemas import PolicyCreateRequest, PolicyResponse
from app.shared.contracts.content import compute_content_hash
from app.shared.contracts.enums import OpType, SourceType
from app.shared.contracts.events import EventMetadata, EventPayload, KnowledgeSyncEvent
from app.shared.runtime.config import today_kst

logger = logging.getLogger(__name__)

# Unbounded-table safety cap for internal list queries (preserves current REST API contract;
# future cursor-based pagination can replace this bound without schema changes).
DEFAULT_LIST_LIMIT = 500


async def list_active_policies(
    session: AsyncSession,
    *,
    limit: int = DEFAULT_LIST_LIMIT,
) -> list[PolicyResponse]:
    """활성 규정 목록을 조회한다(무제한 조회 방지를 위한 내부 안전 상한 `DEFAULT_LIST_LIMIT=500` 적용)."""
    capped_limit = max(1, limit)
    stmt = select(PolicyDoc).where(PolicyDoc.is_active.is_(True)).order_by(PolicyDoc.doc_code.asc()).limit(capped_limit)
    rows = (await session.execute(stmt)).scalars().all()
    if len(rows) >= capped_limit:
        logger.warning(
            "활성 규정 목록 조회가 안전 상한(%d건)에 도달함",
            capped_limit,
            extra={"event": "policies_list_limit_reached", "limit": capped_limit},
        )
    return [PolicyResponse.model_validate(row) for row in rows]


async def create_or_revise_policy(
    session: AsyncSession,
    payload: PolicyCreateRequest,
) -> PolicyResponse:
    """advisory lock으로 직렬화해 신규 규정을 등록하거나 기존 doc_code를 원자적으로 개정한다."""
    precheck_body_size(payload.content_md)
    content_hash = compute_content_hash(payload.content_md)
    effective = payload.effective_date or today_kst()
    trace_id = resolve_trace_id()

    try:
        async with session.begin():
            await session.execute(
                text("SELECT pg_advisory_xact_lock(hashtext('policy_docs:' || :doc_code))"),
                {"doc_code": payload.doc_code},
            )
            max_version = (
                await session.execute(
                    select(func.coalesce(func.max(PolicyDoc.version), 0)).where(PolicyDoc.doc_code == payload.doc_code)
                )
            ).scalar_one()
            next_version = int(max_version) + 1

            await session.execute(
                update(PolicyDoc)
                .where(PolicyDoc.doc_code == payload.doc_code, PolicyDoc.is_active.is_(True))
                .values(is_active=False)
            )

            inserted = (
                await session.execute(
                    insert(PolicyDoc)
                    .values(
                        doc_code=payload.doc_code,
                        title=payload.title,
                        version=next_version,
                        content_md=payload.content_md,
                        effective_date=effective,
                        is_active=True,
                    )
                    .returning(PolicyDoc)
                )
            ).scalar_one_or_none()
            if inserted is None:
                raise RuntimeError("Expected RETURNING row from INSERT")

            event = KnowledgeSyncEvent(
                source_type=SourceType.POLICY_DOC,
                source_key=inserted.doc_code,
                source_record_id=int(inserted.id),
                source_version=int(inserted.version),
                op_type=OpType.UPSERT,
                op_rank=0,
                content_hash=content_hash,
                trace_id=trace_id,
                payload=EventPayload(
                    title=inserted.title,
                    body=inserted.content_md,
                    metadata=EventMetadata(
                        doc_code=inserted.doc_code,
                        effective_date=str(inserted.effective_date),
                    ),
                ),
            )
            await insert_domain_outbox(session, event)
    except IntegrityError as exc:
        if getattr(exc.orig, "sqlstate", None) == "23505":
            raise OptimisticLockConflictError(
                f"Concurrent policy revision conflict for doc_code '{payload.doc_code}'."
            ) from exc
        raise

    return PolicyResponse.model_validate(inserted)


async def delete_policy(session: AsyncSession, doc_code: str) -> None:
    """활성 규정을 비활성화하고 같은 트랜잭션 안에서 비동기 DELETE 이벤트를 적재한다."""
    trace_id = resolve_trace_id()

    async with session.begin():
        await session.execute(
            text("SELECT pg_advisory_xact_lock(hashtext('policy_docs:' || :doc_code))"),
            {"doc_code": doc_code},
        )
        deactivated = (
            await session.execute(
                update(PolicyDoc)
                .where(PolicyDoc.doc_code == doc_code, PolicyDoc.is_active.is_(True))
                .values(is_active=False)
                .returning(PolicyDoc.id, PolicyDoc.version)
            )
        ).one_or_none()
        if deactivated is None:
            raise RepositoryNotFoundError(f"Active policy '{doc_code}' not found.")

        event = KnowledgeSyncEvent(
            source_type=SourceType.POLICY_DOC,
            source_key=doc_code,
            source_record_id=int(deactivated.id),
            source_version=int(deactivated.version),
            op_type=OpType.DELETE,
            op_rank=1,
            content_hash=None,
            trace_id=trace_id,
            payload=None,
        )
        await insert_domain_outbox(session, event)

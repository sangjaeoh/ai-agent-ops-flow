from __future__ import annotations

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.ops.api.core.errors import OptimisticLockConflictError, RepositoryNotFoundError
from app.ops.api.core.outbox import insert_domain_outbox, precheck_body_size, resolve_trace_id
from app.ops.api.policies.repository import (
    DEFAULT_LIST_LIMIT,
    acquire_policy_doc_lock,
    deactivate_active_policies,
    deactivate_active_policy_returning,
    fetch_active_policies,
    get_max_policy_version,
    insert_policy_doc,
)
from app.ops.api.policies.schemas import PolicyCreateRequest, PolicyResponse
from app.shared.contracts.content import compute_content_hash
from app.shared.contracts.enums import OpType, SourceType
from app.shared.contracts.events import EventMetadata, EventPayload, KnowledgeSyncEvent
from app.shared.runtime.config import today_kst


async def list_active_policies(
    session: AsyncSession,
    *,
    limit: int = DEFAULT_LIST_LIMIT,
) -> list[PolicyResponse]:
    rows = await fetch_active_policies(session, limit=limit)
    return [PolicyResponse.model_validate(row) for row in rows]


async def create_or_revise_policy(
    session: AsyncSession,
    payload: PolicyCreateRequest,
) -> PolicyResponse:
    precheck_body_size(payload.content_md)
    content_hash = compute_content_hash(payload.content_md)
    effective = payload.effective_date or today_kst()
    trace_id = resolve_trace_id()

    try:
        async with session.begin():
            await acquire_policy_doc_lock(session, payload.doc_code)
            next_version = await get_max_policy_version(session, payload.doc_code) + 1
            await deactivate_active_policies(session, payload.doc_code)
            inserted = await insert_policy_doc(
                session,
                doc_code=payload.doc_code,
                title=payload.title,
                version=next_version,
                content_md=payload.content_md,
                effective_date=effective,
            )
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
    trace_id = resolve_trace_id()

    async with session.begin():
        await acquire_policy_doc_lock(session, doc_code)
        deactivated = await deactivate_active_policy_returning(session, doc_code)
        if deactivated is None:
            raise RepositoryNotFoundError(f"Active policy '{doc_code}' not found.")

        event = KnowledgeSyncEvent(
            source_type=SourceType.POLICY_DOC,
            source_key=doc_code,
            source_record_id=deactivated.id,
            source_version=deactivated.version,
            op_type=OpType.DELETE,
            op_rank=1,
            content_hash=None,
            trace_id=trace_id,
            payload=None,
        )
        await insert_domain_outbox(session, event)

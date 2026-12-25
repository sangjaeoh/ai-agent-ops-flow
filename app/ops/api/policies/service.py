from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.ops.api.core.errors import OptimisticLockConflictError, RepositoryNotFoundError
from app.ops.api.core.outbox import insert_domain_outbox, precheck_body_size, resolve_trace_id
from app.ops.api.domain.identity import CurrentUser
from app.ops.api.policies.repository import (
    DEFAULT_LIST_LIMIT,
    advance_policy_version,
    deactivate_policy_header,
    fetch_active_policies,
    insert_policy_revision,
    lock_policy_by_code,
    try_insert_initial_policy,
)
from app.ops.api.policies.schemas import PolicyCreateRequest, PolicyResponse
from app.shared.contracts.content import compute_content_hash
from app.shared.contracts.enums import OpType, SourceType
from app.shared.contracts.events import EventMetadata, EventPayload, KnowledgeSyncEvent
from app.shared.contracts.ids import new_uuidv7
from app.shared.runtime.config import today_kst


async def list_active_policies(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    limit: int = DEFAULT_LIST_LIMIT,
) -> list[PolicyResponse]:
    async with session_factory() as session:
        rows = await fetch_active_policies(session, limit=limit)
    return [
        PolicyResponse(
            id=row.id,
            revision_id=row.revision_id,
            doc_code=row.doc_code,
            title=row.title,
            version=row.version,
            content_md=row.content_md,
            effective_date=row.effective_date,
            is_active=row.is_active,
            created_at=row.created_at,
        )
        for row in rows
    ]


async def create_or_revise_policy(
    session_factory: async_sessionmaker[AsyncSession],
    payload: PolicyCreateRequest,
    *,
    actor: CurrentUser,
) -> PolicyResponse:
    precheck_body_size(payload.content_md)
    content_hash = compute_content_hash(payload.content_md)
    effective = payload.effective_date or today_kst()
    trace_id = resolve_trace_id()

    async with session_factory() as session, session.begin():
        locked = await lock_policy_by_code(session, payload.doc_code)
        if locked is not None:
            policy_id = locked.id
            next_version = locked.latest_version + 1
            revision = await insert_policy_revision(
                session,
                revision_id=new_uuidv7(),
                policy_id=policy_id,
                version=next_version,
                title=payload.title,
                content_md=payload.content_md,
                effective_date=effective,
                actor_user_id=actor.id,
            )
            await advance_policy_version(
                session,
                policy_id=policy_id,
                next_version=next_version,
                actor_user_id=actor.id,
            )
        else:
            inserted_policy_id = await try_insert_initial_policy(
                session,
                policy_id=new_uuidv7(),
                doc_code=payload.doc_code,
                actor_user_id=actor.id,
            )
            if inserted_policy_id is None:
                raise OptimisticLockConflictError(
                    f"Concurrent policy creation conflict for doc_code '{payload.doc_code}'."
                )
            policy_id = inserted_policy_id
            next_version = 1
            revision = await insert_policy_revision(
                session,
                revision_id=new_uuidv7(),
                policy_id=policy_id,
                version=1,
                title=payload.title,
                content_md=payload.content_md,
                effective_date=effective,
                actor_user_id=actor.id,
            )

        event = KnowledgeSyncEvent(
            source_type=SourceType.POLICY_DOC,
            source_key=payload.doc_code,
            source_version=next_version,
            op_type=OpType.UPSERT,
            op_rank=0,
            content_hash=content_hash,
            trace_id=trace_id,
            payload=EventPayload(
                title=revision.title,
                body=revision.content_md,
                metadata=EventMetadata(
                    doc_code=payload.doc_code,
                    effective_date=str(revision.effective_date),
                ),
            ),
        )
        await insert_domain_outbox(session, event)

    return PolicyResponse(
        id=policy_id,
        revision_id=revision.id,
        doc_code=payload.doc_code,
        title=revision.title,
        version=int(revision.version),
        content_md=revision.content_md,
        effective_date=revision.effective_date,
        is_active=True,
        created_at=revision.created_at,
    )


async def delete_policy(
    session_factory: async_sessionmaker[AsyncSession],
    doc_code: str,
    *,
    actor: CurrentUser,
) -> None:
    trace_id = resolve_trace_id()

    async with session_factory() as session, session.begin():
        locked = await lock_policy_by_code(session, doc_code)
        if locked is None or locked.current_version is None:
            raise RepositoryNotFoundError(f"Active policy '{doc_code}' not found.")

        prev_current_version = locked.current_version
        await deactivate_policy_header(session, policy_id=locked.id, actor_user_id=actor.id)

        event = KnowledgeSyncEvent(
            source_type=SourceType.POLICY_DOC,
            source_key=doc_code,
            source_version=prev_current_version,
            op_type=OpType.DELETE,
            op_rank=1,
            content_hash=None,
            trace_id=trace_id,
            payload=None,
        )
        await insert_domain_outbox(session, event)

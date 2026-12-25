from __future__ import annotations

from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.ops.api.core.errors import OptimisticLockConflictError, RepositoryNotFoundError
from app.ops.api.core.outbox import insert_domain_outbox, precheck_body_size, resolve_trace_id
from app.ops.api.domain.identity import CurrentUser
from app.ops.api.policies.repository import (
    ActivePolicyRow,
    bump_existing_policy_version,
    bump_policy_if_current_version,
    configure_policies_read_snapshot,
    count_active_policies,
    deactivate_policy_header,
    exists_active_policy_by_code,
    fetch_active_policies,
    fetch_active_policy_by_code,
    insert_policy_revision,
    lock_active_policy_by_code,
    reactivate_inactive_policy_version,
    try_insert_initial_policy,
)
from app.ops.api.policies.schemas import PolicyCreateRequest, PolicyPageResponse, PolicyResponse
from app.shared.contracts.content import compute_content_hash
from app.shared.contracts.enums import OpType, SourceType
from app.shared.contracts.events import EventMetadata, EventPayload, KnowledgeSyncEvent
from app.shared.contracts.ids import new_uuidv7
from app.shared.http.schemas import DEFAULT_PAGE_SIZE, compute_page_meta
from app.shared.runtime.config import today_kst


def _to_policy_response(row: ActivePolicyRow) -> PolicyResponse:
    return PolicyResponse(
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


async def list_active_policies(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    page: int = 1,
    size: int = DEFAULT_PAGE_SIZE,
) -> PolicyPageResponse:
    offset = (page - 1) * size
    async with session_factory() as session, session.begin():
        await configure_policies_read_snapshot(session)
        total_items = await count_active_policies(session)
        if total_items == 0 or offset >= total_items:
            rows: list[ActivePolicyRow] = []
        else:
            rows = await fetch_active_policies(session, limit=size, offset=offset)
    total_pages, has_next, has_prev = compute_page_meta(page=page, size=size, total_items=total_items)
    return PolicyPageResponse(
        items=[_to_policy_response(row) for row in rows],
        page=page,
        size=size,
        total_items=total_items,
        total_pages=total_pages,
        has_next=has_next,
        has_prev=has_prev,
    )


async def get_active_policy(
    session_factory: async_sessionmaker[AsyncSession],
    doc_code: str,
) -> PolicyResponse:
    async with session_factory() as session:
        row = await fetch_active_policy_by_code(session, doc_code)
    if row is None:
        raise RepositoryNotFoundError(f"Active policy '{doc_code}' not found.")
    return _to_policy_response(row)


async def _allocate_policy_version(
    session: AsyncSession,
    *,
    doc_code: str,
    expected_version: int | None,
    actor_user_id: UUID,
) -> tuple[UUID, int]:
    if expected_version is None:
        bumped = await bump_existing_policy_version(session, doc_code=doc_code, actor_user_id=actor_user_id)
        if bumped is not None:
            return bumped.id, bumped.version
        inserted_id = await try_insert_initial_policy(
            session, policy_id=new_uuidv7(), doc_code=doc_code, actor_user_id=actor_user_id
        )
        if inserted_id is None:
            raise OptimisticLockConflictError(f"Concurrent policy creation conflict for doc_code '{doc_code}'.")
        return inserted_id, 1

    if expected_version == 0:
        reactivated = await reactivate_inactive_policy_version(session, doc_code=doc_code, actor_user_id=actor_user_id)
        if reactivated is not None:
            return reactivated.id, reactivated.version
        inserted_id = await try_insert_initial_policy(
            session, policy_id=new_uuidv7(), doc_code=doc_code, actor_user_id=actor_user_id
        )
        if inserted_id is None:
            raise OptimisticLockConflictError(f"Active policy '{doc_code}' already exists.")
        return inserted_id, 1

    bumped = await bump_policy_if_current_version(
        session,
        doc_code=doc_code,
        expected_version=expected_version,
        actor_user_id=actor_user_id,
    )
    if bumped is not None:
        return bumped.id, bumped.version
    if not await exists_active_policy_by_code(session, doc_code):
        raise RepositoryNotFoundError(f"Active policy '{doc_code}' not found.")
    raise OptimisticLockConflictError(f"Version conflict for policy '{doc_code}': expected version {expected_version}.")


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
        policy_id, next_version = await _allocate_policy_version(
            session,
            doc_code=payload.doc_code,
            expected_version=payload.expected_version,
            actor_user_id=actor.id,
        )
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
        locked = await lock_active_policy_by_code(session, doc_code)
        if locked is None:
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

"""Workflow state machine with enforced transitions, audit logging, and idempotency."""

from __future__ import annotations

import hashlib
import json
from datetime import date, datetime, timezone

import structlog
from sqlalchemy.orm import Session

from clips.db.models import (
    ApprovalDecision,
    ApprovalEvent,
    AuditEvent,
    ContentItem,
    ContentStatus,
    DailyRunStats,
)

logger = structlog.get_logger()

VALID_TRANSITIONS: dict[ContentStatus, list[ContentStatus]] = {
    ContentStatus.IDEA_GENERATED: [ContentStatus.SCRIPT_DRAFTED, ContentStatus.FAILED],
    ContentStatus.SCRIPT_DRAFTED: [
        ContentStatus.SCRIPT_APPROVED,
        ContentStatus.SCRIPT_REJECTED,
        ContentStatus.FAILED,
    ],
    ContentStatus.SCRIPT_APPROVED: [ContentStatus.CLIPS_ASSEMBLED, ContentStatus.FAILED],
    ContentStatus.SCRIPT_REJECTED: [ContentStatus.SCRIPT_DRAFTED],
    ContentStatus.CLIPS_ASSEMBLED: [ContentStatus.PREVIEW_APPROVED, ContentStatus.FAILED],
    ContentStatus.PREVIEW_APPROVED: [ContentStatus.LEGAL_REVIEW_PASSED, ContentStatus.POSTED, ContentStatus.FAILED],
    ContentStatus.LEGAL_REVIEW_PASSED: [ContentStatus.PUBLISH_SCHEDULED, ContentStatus.FAILED],
    ContentStatus.PUBLISH_SCHEDULED: [ContentStatus.POSTED, ContentStatus.FAILED],
    ContentStatus.POSTED: [],
    ContentStatus.FAILED: [],
}


def generate_idempotency_key(title: str, concept: str, date_str: str | None = None) -> str:
    if date_str is None:
        date_str = date.today().isoformat()
    raw = f"{title}|{concept}|{date_str}"
    return hashlib.sha256(raw.encode()).hexdigest()[:32]


def transition(session: Session, item: ContentItem, to_status: ContentStatus, details: str = "") -> ContentItem:
    from_status = item.status
    if to_status not in VALID_TRANSITIONS.get(from_status, []):
        raise InvalidTransitionError(
            f"Cannot transition from {from_status.value} to {to_status.value}"
        )

    item.status = to_status
    item.updated_at = datetime.now(timezone.utc)

    audit = AuditEvent(
        content_item_id=item.id,
        event_type="state_transition",
        from_status=from_status.value,
        to_status=to_status.value,
        details=details,
    )
    session.add(audit)
    session.flush()

    logger.info(
        "state_transition",
        content_item_id=item.id,
        from_status=from_status.value,
        to_status=to_status.value,
    )
    return item


def record_approval(
    session: Session,
    item: ContentItem,
    gate: str,
    decision: ApprovalDecision,
    reason: str = "",
    decided_by: str = "",
) -> ApprovalEvent:
    event = ApprovalEvent(
        content_item_id=item.id,
        gate=gate,
        decision=decision,
        reason=reason,
        decided_by=decided_by,
    )
    session.add(event)

    audit = AuditEvent(
        content_item_id=item.id,
        event_type=f"approval_{decision.value}",
        from_status=item.status.value,
        to_status=item.status.value,
        details=json.dumps({"gate": gate, "decision": decision.value, "reason": reason}),
    )
    session.add(audit)
    session.flush()

    logger.info(
        "approval_recorded",
        content_item_id=item.id,
        gate=gate,
        decision=decision.value,
    )
    return event


def create_idea(
    session: Session,
    title: str,
    concept: str,
    source: str = "internal_prompt",
    provenance: str = "",
) -> ContentItem | None:
    key = generate_idempotency_key(title, concept)

    existing = session.query(ContentItem).filter_by(idempotency_key=key).first()
    if existing:
        logger.info("duplicate_idea_skipped", idempotency_key=key, title=title)
        return None

    item = ContentItem(
        idempotency_key=key,
        status=ContentStatus.IDEA_GENERATED,
        idea_title=title,
        idea_concept=concept,
        idea_source=source,
        idea_provenance=provenance,
    )
    session.add(item)

    audit = AuditEvent(
        content_item_id=None,
        event_type="idea_created",
        from_status=None,
        to_status=ContentStatus.IDEA_GENERATED.value,
        details=json.dumps({"title": title, "source": source}),
    )
    session.add(audit)
    session.flush()

    audit.content_item_id = item.id
    session.flush()

    logger.info("idea_created", content_item_id=item.id, title=title)
    return item


def get_approved_backlog_count(session: Session) -> int:
    return (
        session.query(ContentItem)
        .filter(ContentItem.status == ContentStatus.SCRIPT_APPROVED)
        .count()
    )


def get_daily_stats(session: Session, run_date: str | None = None) -> DailyRunStats:
    if run_date is None:
        run_date = date.today().isoformat()

    stats = session.query(DailyRunStats).filter_by(run_date=run_date).first()
    if not stats:
        stats = DailyRunStats(run_date=run_date)
        session.add(stats)
        session.flush()
    return stats


def increment_generated(session: Session, count: int = 1) -> DailyRunStats:
    stats = get_daily_stats(session)
    stats.scripts_generated += count
    session.flush()
    return stats


def increment_approved(session: Session) -> DailyRunStats:
    stats = get_daily_stats(session)
    stats.scripts_approved += 1
    session.flush()
    return stats


def increment_rejected(session: Session) -> DailyRunStats:
    stats = get_daily_stats(session)
    stats.scripts_rejected += 1
    session.flush()
    return stats


def can_generate(session: Session, backlog_target: int, daily_cap: int) -> bool:
    backlog = get_approved_backlog_count(session)
    stats = get_daily_stats(session)
    under_backlog = backlog < backlog_target
    under_cap = stats.scripts_generated < daily_cap
    return under_backlog and under_cap


def get_items_by_status(session: Session, status: ContentStatus) -> list[ContentItem]:
    return (
        session.query(ContentItem)
        .filter(ContentItem.status == status)
        .order_by(ContentItem.created_at.asc())
        .all()
    )


class InvalidTransitionError(Exception):
    pass

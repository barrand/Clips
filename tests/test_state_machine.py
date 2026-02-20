"""Tests for the workflow state machine: transitions, idempotency, caps, and audit trail."""

from __future__ import annotations

import pytest
from sqlalchemy.orm import Session

from clips.db.models import (
    ApprovalDecision,
    AuditEvent,
    ContentItem,
    ContentStatus,
    DailyRunStats,
)
from clips.orchestrator.state_machine import (
    InvalidTransitionError,
    can_generate,
    create_idea,
    generate_idempotency_key,
    get_approved_backlog_count,
    get_daily_stats,
    increment_approved,
    increment_generated,
    increment_rejected,
    record_approval,
    transition,
)


class TestIdempotencyKey:
    def test_same_inputs_produce_same_key(self):
        k1 = generate_idempotency_key("title", "concept", "2026-01-01")
        k2 = generate_idempotency_key("title", "concept", "2026-01-01")
        assert k1 == k2

    def test_different_inputs_produce_different_keys(self):
        k1 = generate_idempotency_key("title A", "concept", "2026-01-01")
        k2 = generate_idempotency_key("title B", "concept", "2026-01-01")
        assert k1 != k2

    def test_key_is_32_chars(self):
        key = generate_idempotency_key("title", "concept", "2026-01-01")
        assert len(key) == 32


class TestCreateIdea:
    def test_creates_idea_with_correct_fields(self, db_session: Session):
        item = create_idea(db_session, "Test Title", "Test concept", "internal_prompt", "")
        db_session.commit()

        assert item is not None
        assert item.idea_title == "Test Title"
        assert item.idea_concept == "Test concept"
        assert item.status == ContentStatus.IDEA_GENERATED
        assert item.idempotency_key is not None

    def test_duplicate_idea_returns_none(self, db_session: Session):
        create_idea(db_session, "Same Title", "Same concept", "internal_prompt", "")
        db_session.commit()

        duplicate = create_idea(db_session, "Same Title", "Same concept", "internal_prompt", "")
        assert duplicate is None

    def test_creates_audit_event(self, db_session: Session):
        item = create_idea(db_session, "Audit Test", "concept", "internal_prompt", "")
        db_session.commit()

        audits = db_session.query(AuditEvent).filter_by(content_item_id=item.id).all()
        assert len(audits) == 1
        assert audits[0].event_type == "idea_created"
        assert audits[0].to_status == "idea_generated"


class TestTransitions:
    def _make_item(self, db_session: Session, status: ContentStatus) -> ContentItem:
        item = create_idea(db_session, f"Item {status.value}", "concept")
        item.status = status
        db_session.flush()
        return item

    def test_valid_transition_idea_to_drafted(self, db_session: Session):
        item = self._make_item(db_session, ContentStatus.IDEA_GENERATED)
        transition(db_session, item, ContentStatus.SCRIPT_DRAFTED)
        assert item.status == ContentStatus.SCRIPT_DRAFTED

    def test_valid_transition_drafted_to_approved(self, db_session: Session):
        item = self._make_item(db_session, ContentStatus.SCRIPT_DRAFTED)
        transition(db_session, item, ContentStatus.SCRIPT_APPROVED)
        assert item.status == ContentStatus.SCRIPT_APPROVED

    def test_valid_transition_drafted_to_rejected(self, db_session: Session):
        item = self._make_item(db_session, ContentStatus.SCRIPT_DRAFTED)
        transition(db_session, item, ContentStatus.SCRIPT_REJECTED)
        assert item.status == ContentStatus.SCRIPT_REJECTED

    def test_valid_transition_rejected_to_drafted(self, db_session: Session):
        item = self._make_item(db_session, ContentStatus.SCRIPT_REJECTED)
        transition(db_session, item, ContentStatus.SCRIPT_DRAFTED)
        assert item.status == ContentStatus.SCRIPT_DRAFTED

    def test_invalid_transition_raises(self, db_session: Session):
        item = self._make_item(db_session, ContentStatus.IDEA_GENERATED)
        with pytest.raises(InvalidTransitionError):
            transition(db_session, item, ContentStatus.POSTED)

    def test_transition_from_terminal_state_raises(self, db_session: Session):
        item = self._make_item(db_session, ContentStatus.POSTED)
        with pytest.raises(InvalidTransitionError):
            transition(db_session, item, ContentStatus.SCRIPT_DRAFTED)

    def test_transition_creates_audit_event(self, db_session: Session):
        item = self._make_item(db_session, ContentStatus.IDEA_GENERATED)
        transition(db_session, item, ContentStatus.SCRIPT_DRAFTED, details="test")
        db_session.commit()

        audits = (
            db_session.query(AuditEvent)
            .filter_by(content_item_id=item.id, event_type="state_transition")
            .all()
        )
        assert len(audits) == 1
        assert audits[0].from_status == "idea_generated"
        assert audits[0].to_status == "script_drafted"
        assert audits[0].details == "test"

    def test_any_state_can_transition_to_failed(self, db_session: Session):
        for status in [
            ContentStatus.IDEA_GENERATED,
            ContentStatus.SCRIPT_DRAFTED,
            ContentStatus.SCRIPT_APPROVED,
            ContentStatus.CLIPS_ASSEMBLED,
            ContentStatus.PREVIEW_APPROVED,
            ContentStatus.LEGAL_REVIEW_PASSED,
            ContentStatus.PUBLISH_SCHEDULED,
        ]:
            item = self._make_item(db_session, status)
            transition(db_session, item, ContentStatus.FAILED)
            assert item.status == ContentStatus.FAILED


class TestApprovalRecording:
    def test_records_approval_event(self, db_session: Session):
        item = create_idea(db_session, "Approval Test", "concept")
        db_session.flush()

        event = record_approval(
            db_session, item, "gate1_script",
            ApprovalDecision.APPROVED, reason="looks good", decided_by="user123",
        )
        db_session.commit()

        assert event.gate == "gate1_script"
        assert event.decision == ApprovalDecision.APPROVED
        assert event.reason == "looks good"
        assert event.decided_by == "user123"

    def test_records_audit_event_on_approval(self, db_session: Session):
        item = create_idea(db_session, "Audit Approval", "concept")
        db_session.flush()

        record_approval(db_session, item, "gate1_script", ApprovalDecision.REJECTED, reason="bad")
        db_session.commit()

        audits = (
            db_session.query(AuditEvent)
            .filter_by(content_item_id=item.id, event_type="approval_rejected")
            .all()
        )
        assert len(audits) == 1


class TestDailyStats:
    def test_get_or_create_stats(self, db_session: Session):
        stats = get_daily_stats(db_session, "2026-02-17")
        assert stats.scripts_generated == 0
        assert stats.scripts_approved == 0

    def test_increment_generated(self, db_session: Session):
        increment_generated(db_session, count=3)
        stats = get_daily_stats(db_session)
        assert stats.scripts_generated == 3

    def test_increment_approved(self, db_session: Session):
        increment_approved(db_session)
        increment_approved(db_session)
        stats = get_daily_stats(db_session)
        assert stats.scripts_approved == 2

    def test_increment_rejected(self, db_session: Session):
        increment_rejected(db_session)
        stats = get_daily_stats(db_session)
        assert stats.scripts_rejected == 1


class TestBacklogAndCap:
    def test_empty_backlog_returns_zero(self, db_session: Session):
        assert get_approved_backlog_count(db_session) == 0

    def test_counts_only_approved_items(self, db_session: Session):
        for i in range(3):
            item = create_idea(db_session, f"Approved {i}", "concept")
            item.status = ContentStatus.SCRIPT_APPROVED
        for i in range(2):
            item = create_idea(db_session, f"Drafted {i}", "concept")
            item.status = ContentStatus.SCRIPT_DRAFTED
        db_session.flush()

        assert get_approved_backlog_count(db_session) == 3

    def test_can_generate_when_backlog_low_and_under_cap(self, db_session: Session):
        assert can_generate(db_session, backlog_target=5, daily_cap=15) is True

    def test_cannot_generate_when_backlog_full(self, db_session: Session):
        for i in range(5):
            item = create_idea(db_session, f"Full {i}", f"concept {i}")
            item.status = ContentStatus.SCRIPT_APPROVED
        db_session.flush()

        assert can_generate(db_session, backlog_target=5, daily_cap=15) is False

    def test_cannot_generate_when_cap_reached(self, db_session: Session):
        stats = get_daily_stats(db_session)
        stats.scripts_generated = 15
        db_session.flush()

        assert can_generate(db_session, backlog_target=5, daily_cap=15) is False

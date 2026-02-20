"""Integration test: full generation cycle with mocked LLM, verifying end-to-end flow."""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy.orm import Session

from clips.db.models import AuditEvent, ContentItem, ContentStatus, DailyRunStats
from clips.orchestrator.scheduler import run_generation_cycle
from clips.orchestrator.state_machine import (
    get_approved_backlog_count,
    get_daily_stats,
    record_approval,
    transition,
)
from clips.db.models import ApprovalDecision

from .conftest import MOCK_IDEAS_RESPONSE, MOCK_SCRIPT_RESPONSE


class TestFullGenerationCycle:
    """Test the complete idea -> script -> review flow."""

    @pytest.fixture
    def mock_settings(self, settings):
        return settings

    @patch("clips.agents.idea_scout.generate_json")
    @patch("clips.agents.script_agent.generate_json")
    @pytest.mark.asyncio
    async def test_full_cycle_generates_and_sends(
        self, mock_script_gemini, mock_idea_gemini, session_factory, mock_settings,
    ):
        mock_idea_gemini.return_value = MOCK_IDEAS_RESPONSE
        mock_script_gemini.return_value = MOCK_SCRIPT_RESPONSE
        mock_send = AsyncMock()

        await run_generation_cycle(
            session_factory=session_factory,
            settings=mock_settings,
            send_for_review_fn=mock_send,
        )

        assert mock_send.call_count == 5

        with session_factory() as session:
            items = session.query(ContentItem).all()
            assert len(items) == 5
            assert all(i.status == ContentStatus.SCRIPT_DRAFTED for i in items)

            stats = get_daily_stats(session)
            assert stats.scripts_generated == 5

    @patch("clips.agents.idea_scout.generate_json")
    @patch("clips.agents.script_agent.generate_json")
    @pytest.mark.asyncio
    async def test_cycle_skips_when_backlog_full(
        self, mock_script_gemini, mock_idea_gemini, session_factory, mock_settings,
    ):
        with session_factory() as session:
            from clips.orchestrator.state_machine import create_idea
            for i in range(5):
                item = create_idea(session, f"Pre-approved {i}", f"concept {i}")
                item.status = ContentStatus.SCRIPT_APPROVED
            session.commit()

        mock_send = AsyncMock()

        await run_generation_cycle(
            session_factory=session_factory,
            settings=mock_settings,
            send_for_review_fn=mock_send,
        )

        mock_send.assert_not_called()
        mock_idea_gemini.assert_not_called()

    @patch("clips.agents.idea_scout.generate_json")
    @patch("clips.agents.script_agent.generate_json")
    @pytest.mark.asyncio
    async def test_cycle_skips_when_cap_reached(
        self, mock_script_gemini, mock_idea_gemini, session_factory, mock_settings,
    ):
        with session_factory() as session:
            stats = get_daily_stats(session)
            stats.scripts_generated = 15
            session.commit()

        mock_send = AsyncMock()

        await run_generation_cycle(
            session_factory=session_factory,
            settings=mock_settings,
            send_for_review_fn=mock_send,
        )

        mock_send.assert_not_called()


class TestApprovalFlow:
    """Test approve/reject transitions and their effects on backlog."""

    def test_approve_moves_to_script_approved(self, db_session: Session):
        from clips.orchestrator.state_machine import create_idea, increment_approved

        item = create_idea(db_session, "Approve Me", "concept")
        transition(db_session, item, ContentStatus.SCRIPT_DRAFTED)
        record_approval(
            db_session, item, "gate1_script", ApprovalDecision.APPROVED, decided_by="tester",
        )
        transition(db_session, item, ContentStatus.SCRIPT_APPROVED)
        increment_approved(db_session)
        db_session.commit()

        assert item.status == ContentStatus.SCRIPT_APPROVED
        assert get_approved_backlog_count(db_session) == 1

    def test_reject_stores_reason_and_transitions(self, db_session: Session):
        from clips.orchestrator.state_machine import create_idea, increment_rejected

        item = create_idea(db_session, "Reject Me", "concept")
        transition(db_session, item, ContentStatus.SCRIPT_DRAFTED)

        item.rejection_reasons = "[Gate 1] Not funny enough"
        record_approval(
            db_session, item, "gate1_script",
            ApprovalDecision.REJECTED, reason="Not funny enough", decided_by="tester",
        )
        transition(db_session, item, ContentStatus.SCRIPT_REJECTED)
        increment_rejected(db_session)
        db_session.commit()

        assert item.status == ContentStatus.SCRIPT_REJECTED
        assert "Not funny enough" in item.rejection_reasons

    def test_full_pipeline_state_progression(self, db_session: Session):
        """Walk a content item through the entire happy path."""
        from clips.orchestrator.state_machine import create_idea

        item = create_idea(db_session, "Full Path", "concept")
        transitions = [
            ContentStatus.SCRIPT_DRAFTED,
            ContentStatus.SCRIPT_APPROVED,
            ContentStatus.CLIPS_ASSEMBLED,
            ContentStatus.PREVIEW_APPROVED,
            ContentStatus.LEGAL_REVIEW_PASSED,
            ContentStatus.PUBLISH_SCHEDULED,
            ContentStatus.POSTED,
        ]

        for to_status in transitions:
            transition(db_session, item, to_status, details=f"to {to_status.value}")

        db_session.commit()

        assert item.status == ContentStatus.POSTED

        audits = (
            db_session.query(AuditEvent)
            .filter_by(content_item_id=item.id, event_type="state_transition")
            .all()
        )
        assert len(audits) == len(transitions)

    def test_reject_and_redraft_cycle(self, db_session: Session):
        """Test the rejection -> re-draft loop."""
        from clips.orchestrator.state_machine import create_idea

        item = create_idea(db_session, "Reject Cycle", "concept")

        transition(db_session, item, ContentStatus.SCRIPT_DRAFTED)
        transition(db_session, item, ContentStatus.SCRIPT_REJECTED, details="bad script")

        transition(db_session, item, ContentStatus.SCRIPT_DRAFTED, details="re-draft")

        transition(db_session, item, ContentStatus.SCRIPT_APPROVED, details="good now")
        db_session.commit()

        assert item.status == ContentStatus.SCRIPT_APPROVED


class TestAuditTrail:
    def test_all_transitions_are_audited(self, db_session: Session):
        from clips.orchestrator.state_machine import create_idea

        item = create_idea(db_session, "Audit All", "concept")
        transition(db_session, item, ContentStatus.SCRIPT_DRAFTED)
        transition(db_session, item, ContentStatus.SCRIPT_APPROVED)
        db_session.commit()

        audits = (
            db_session.query(AuditEvent)
            .filter_by(content_item_id=item.id)
            .order_by(AuditEvent.created_at)
            .all()
        )

        assert len(audits) >= 3
        event_types = [a.event_type for a in audits]
        assert "idea_created" in event_types
        assert "state_transition" in event_types

    def test_approval_events_are_audited(self, db_session: Session):
        from clips.orchestrator.state_machine import create_idea

        item = create_idea(db_session, "Approval Audit", "concept")
        record_approval(
            db_session, item, "gate1_script",
            ApprovalDecision.APPROVED, reason="great", decided_by="reviewer",
        )
        db_session.commit()

        audits = (
            db_session.query(AuditEvent)
            .filter_by(content_item_id=item.id, event_type="approval_approved")
            .all()
        )
        assert len(audits) == 1
        assert '"gate": "gate1_script"' in audits[0].details

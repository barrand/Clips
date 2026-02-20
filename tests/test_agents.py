"""Tests for IdeaScoutAgent and ScriptAgent with mocked Gemini responses."""

from __future__ import annotations

from unittest.mock import patch

import pytest
from sqlalchemy.orm import Session

from clips.agents import idea_scout, script_agent
from clips.db.models import ContentItem, ContentStatus
from clips.orchestrator.state_machine import create_idea, get_daily_stats

from .conftest import MOCK_IDEAS_RESPONSE, MOCK_SCRIPT_RESPONSE


class TestIdeaScoutAgent:
    @patch("clips.agents.idea_scout.generate_json")
    def test_generates_batch_of_ideas(self, mock_gemini, db_session: Session):
        mock_gemini.return_value = MOCK_IDEAS_RESPONSE

        items = idea_scout.run(
            session=db_session,
            api_key="test-key",
            model="gemini-2.0-flash",
            batch_size=5,
            media_library_path="./media_library",
        )

        assert len(items) == 5
        assert all(item.status == ContentStatus.IDEA_GENERATED for item in items)
        assert items[0].idea_title == "Top 5 George Costanza Meltdowns"

    @patch("clips.agents.idea_scout.generate_json")
    def test_skips_duplicates(self, mock_gemini, db_session: Session):
        mock_gemini.return_value = MOCK_IDEAS_RESPONSE

        first_run = idea_scout.run(
            session=db_session, api_key="k", model="m", batch_size=5,
            media_library_path="./media_library",
        )
        assert len(first_run) == 5

        second_run = idea_scout.run(
            session=db_session, api_key="k", model="m", batch_size=5,
            media_library_path="./media_library",
        )
        assert len(second_run) == 0

    @patch("clips.agents.idea_scout.generate_json")
    def test_respects_daily_cap(self, mock_gemini, db_session: Session):
        mock_gemini.return_value = MOCK_IDEAS_RESPONSE

        stats = get_daily_stats(db_session)
        stats.scripts_generated = 13
        db_session.flush()

        items = idea_scout.run(
            session=db_session, api_key="k", model="m", batch_size=5,
            media_library_path="./media_library",
        )

        assert len(items) <= 2

    @patch("clips.agents.idea_scout.generate_json")
    def test_returns_empty_when_cap_reached(self, mock_gemini, db_session: Session):
        stats = get_daily_stats(db_session)
        stats.scripts_generated = 15
        db_session.flush()

        items = idea_scout.run(
            session=db_session, api_key="k", model="m", batch_size=5,
            media_library_path="./media_library",
        )

        assert len(items) == 0
        mock_gemini.assert_not_called()

    @patch("clips.agents.idea_scout.generate_json")
    def test_handles_malformed_response(self, mock_gemini, db_session: Session):
        mock_gemini.return_value = {"error": "not a list"}

        items = idea_scout.run(
            session=db_session, api_key="k", model="m", batch_size=5,
            media_library_path="./media_library",
        )

        assert len(items) == 0


class TestScriptAgent:
    @patch("clips.agents.script_agent.generate_json")
    def test_drafts_script_for_idea(self, mock_gemini, db_session: Session):
        mock_gemini.return_value = MOCK_SCRIPT_RESPONSE

        item = create_idea(db_session, "Test Idea", "A test concept")
        db_session.commit()

        drafted = script_agent.run(
            session=db_session,
            items=[item],
            api_key="test-key",
            model="gemini-2.0-flash",
            media_library_path="./media_library",
        )

        assert len(drafted) == 1
        assert drafted[0].status == ContentStatus.SCRIPT_DRAFTED
        assert drafted[0].script_hook is not None  # title_card
        assert drafted[0].script_caption is not None
        assert drafted[0].script_hashtags is not None
        assert drafted[0].script_shot_list is not None

    @patch("clips.agents.script_agent.generate_json")
    def test_script_contains_expected_fields(self, mock_gemini, db_session: Session):
        mock_gemini.return_value = MOCK_SCRIPT_RESPONSE

        item = create_idea(db_session, "Field Test", "concept")
        db_session.commit()

        drafted = script_agent.run(
            session=db_session, items=[item], api_key="k", model="m",
            media_library_path="./media_library",
        )

        script = drafted[0]
        assert "Kramer" in script.script_hook  # title_card
        assert "#seinfeld" in script.script_hashtags
        assert script.script_shot_list is not None

    @patch("clips.agents.script_agent.generate_json")
    def test_skips_items_in_wrong_status(self, mock_gemini, db_session: Session):
        mock_gemini.return_value = MOCK_SCRIPT_RESPONSE

        item = create_idea(db_session, "Wrong Status", "concept")
        item.status = ContentStatus.SCRIPT_APPROVED
        db_session.commit()

        drafted = script_agent.run(
            session=db_session, items=[item], api_key="k", model="m",
            media_library_path="./media_library",
        )

        assert len(drafted) == 0

    @patch("clips.agents.script_agent.generate_json")
    def test_handles_gemini_failure_gracefully(self, mock_gemini, db_session: Session):
        mock_gemini.side_effect = Exception("API Error")

        item = create_idea(db_session, "Fail Test", "concept")
        db_session.commit()

        drafted = script_agent.run(
            session=db_session, items=[item], api_key="k", model="m",
            media_library_path="./media_library",
        )

        assert len(drafted) == 0

    @patch("clips.agents.script_agent.generate_json")
    def test_increments_daily_generated_count(self, mock_gemini, db_session: Session):
        mock_gemini.return_value = MOCK_SCRIPT_RESPONSE

        items = []
        for i in range(3):
            item = create_idea(db_session, f"Count Test {i}", f"concept {i}")
            items.append(item)
        db_session.commit()

        script_agent.run(
            session=db_session, items=items, api_key="k", model="m",
            media_library_path="./media_library",
        )

        stats = get_daily_stats(db_session)
        assert stats.scripts_generated == 3

    @patch("clips.agents.script_agent.generate_json")
    def test_handles_missing_fields(self, mock_gemini, db_session: Session):
        mock_gemini.return_value = {
            "edit_notes": "",
            "title_card": "",
            "script_caption": "",
            "script_hashtags": "",
            "script_shot_list": [],
        }

        item = create_idea(db_session, "Empty Plan", "concept")
        db_session.commit()

        drafted = script_agent.run(
            session=db_session, items=[item], api_key="k", model="m",
            media_library_path="./media_library",
        )

        assert len(drafted) == 0

    @patch("clips.agents.script_agent.generate_json")
    def test_rejects_plan_with_no_shots(self, mock_gemini, db_session: Session):
        mock_gemini.return_value = {
            "edit_notes": "some notes",
            "title_card": "Title Here",
            "script_caption": "Caption",
            "script_hashtags": "#test",
            "script_shot_list": [],
        }

        item = create_idea(db_session, "No Shots", "concept")
        db_session.commit()

        drafted = script_agent.run(
            session=db_session, items=[item], api_key="k", model="m",
            media_library_path="./media_library",
        )

        assert len(drafted) == 0

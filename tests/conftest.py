"""Shared test fixtures: in-memory database, settings, and mock helpers."""

from __future__ import annotations

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from clips.config import Settings
from clips.db.models import Base


@pytest.fixture
def db_session() -> Session:
    """Fresh in-memory SQLite database for each test."""
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine)
    session = factory()
    yield session
    session.close()


@pytest.fixture
def session_factory() -> sessionmaker[Session]:
    """Session factory for tests that need to create multiple sessions."""
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine)


@pytest.fixture
def settings() -> Settings:
    return Settings(
        google_api_key="test-key",
        gemini_model="gemini-2.0-flash",
        telegram_bot_token="test-token",
        telegram_chat_id="12345",
        database_url="sqlite:///:memory:",
        script_backlog_target=5,
        script_batch_size=5,
        script_daily_cap=15,
    )


MOCK_IDEAS_RESPONSE = [
    {
        "title": "Top 5 George Costanza Meltdowns",
        "concept": "A countdown of George's most dramatic overreactions.",
        "source": "internal_prompt",
        "provenance": "",
        "format_type": "ranking",
    },
    {
        "title": "Kramer's Best Apartment Entrances",
        "concept": "Compilation of Kramer's most iconic sliding door moments.",
        "source": "internal_prompt",
        "provenance": "",
        "format_type": "compilation",
    },
    {
        "title": "Elaine's Worst Dating Decisions",
        "concept": "Ranking Elaine's most questionable romantic choices.",
        "source": "internal_prompt",
        "provenance": "",
        "format_type": "ranking",
    },
    {
        "title": "The Soup Nazi: Every Customer Rejected",
        "concept": "Every time the Soup Nazi refused service, ranked by drama.",
        "source": "internal_prompt",
        "provenance": "",
        "format_type": "best_of",
    },
    {
        "title": "Jerry vs Newman: The Ultimate Rivalry",
        "concept": "Side-by-side comparison of Jerry and Newman's best feuds.",
        "source": "internal_prompt",
        "provenance": "",
        "format_type": "comparison",
    },
]


MOCK_SCRIPT_RESPONSE = {
    "edit_notes": "Fast cuts between entrances, building from funny to unhinged. Let Kramer's physical comedy do all the work.",
    "title_card": "Kramer's Top 5 Entrances",
    "script_caption": "Kramer's entrances are a whole mood. Which one is YOUR favorite? #Seinfeld",
    "script_hashtags": "#seinfeld,#kramer,#cosmo,#sitcom,#fyp,#90s,#comedy,#tv",
    "script_shot_list": [
        {
            "shot_number": 1,
            "episode": "S05E01",
            "season": 5,
            "episode_number": 1,
            "episode_title": "The Mango",
            "timestamp_start": "00:02:15",
            "timestamp_end": "00:02:22",
            "description": "Kramer slides through Jerry's door with exaggerated momentum",
            "text_overlay": "#5",
            "transition": "cut",
        },
        {
            "shot_number": 2,
            "episode": "S03E17",
            "season": 3,
            "episode_number": 17,
            "episode_title": "The Boyfriend",
            "timestamp_start": "00:08:44",
            "timestamp_end": "00:08:51",
            "description": "Kramer bursts in mid-conversation, completely derailing the scene",
            "text_overlay": "#4",
            "transition": "swipe",
        },
    ],
}

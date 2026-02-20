from pathlib import Path

from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    model_config = {"env_file": ".env", "env_file_encoding": "utf-8"}

    google_api_key: str
    gemini_model: str = "gemini-2.0-flash"
    telegram_bot_token: str
    telegram_chat_id: str

    media_library_path: Path = Path("./media_library")
    output_path: Path = Path("./output")
    database_url: str = "sqlite:///./clips.db"

    script_backlog_target: int = 5
    script_batch_size: int = 5
    script_daily_cap: int = 15
    scheduler_check_interval_hours: int = 2

    log_level: str = "INFO"


def get_settings() -> Settings:
    return Settings()

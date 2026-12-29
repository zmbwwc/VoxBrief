from pathlib import Path

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore", hide_input_in_errors=True)

    database_url: str
    storage_root: Path = Path("data")
    deepseek_api_key: SecretStr
    deepseek_model: str = "deepseek-flash"
    deepseek_base_url: str = "https://api.deepseek.com"
    llm_timeout_seconds: float = Field(45, gt=0)
    worker_concurrency: int = Field(3, ge=1, le=32)
    poll_interval_seconds: float = Field(0.5, gt=0)
    log_level: str = "INFO"

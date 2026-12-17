"""Runtime configuration loaded from environment or the local .env file."""

from __future__ import annotations

from functools import lru_cache

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8-sig",
        extra="ignore",
    )

    spark_base_url: str = Field(
        default="https://maas-api.cn-huabei-1.xf-yun.com/v1",
        validation_alias="SPARK_BASE_URL",
    )
    spark_model: str = Field(default="spark-x2.6-4b", validation_alias="SPARK_MODEL")
    spark_api_key: SecretStr | None = Field(default=None, validation_alias="SPARK_API_KEY")
    llm_enabled: bool = Field(default=True, validation_alias="LLM_ENABLED")
    # SQLite file for the simulated database. Empty string keeps everything in memory.
    db_path: str = Field(default="data/runtime/agent.db", validation_alias="IRRIGATION_DB_PATH")
    # Reload the previous database at start-up instead of re-seeding it.
    resume_db: bool = Field(default=False, validation_alias="IRRIGATION_RESUME")
    # JSON-lines run log (audit events). Empty string logs to stderr only.
    log_file: str = Field(default="data/runtime/run.log.jsonl", validation_alias="IRRIGATION_LOG_FILE")

    @field_validator("spark_base_url")
    @classmethod
    def normalize_base_url(cls, value: str) -> str:
        return value.rstrip("/")

    def require_api_key(self) -> str:
        if self.spark_api_key is None or not self.spark_api_key.get_secret_value():
            raise RuntimeError("SPARK_API_KEY is not configured")
        return self.spark_api_key.get_secret_value()


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()

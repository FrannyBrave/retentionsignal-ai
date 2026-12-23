"""Application settings loaded from environment variables (and optional .env file).

Secrets use SecretStr so they print as '**********' in logs, reprs, and tracebacks.
DEMO_MODE forces every credential and live write switch off unconditionally.
"""

from functools import lru_cache
from pathlib import Path
import tempfile

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    app_name: str = "RetentionSignal AI"
    log_level: str = "INFO"

    # HubSpot CRM API (2026-09 date-versioned CRM endpoints)
    hubspot_access_token: SecretStr | None = None
    hubspot_base_url: str = "https://api.hubapi.com"
    hubspot_api_version: str = "2026-09"
    hubspot_timeout_seconds: float = Field(default=10.0, gt=0, le=60)
    hubspot_allow_writes: bool = False
    hubspot_max_attempts: int = Field(default=3, ge=1, le=5)

    # Storage & synthetic datasets
    database_path: str = "data/retentionsignal.db"
    synthetic_data_dir: str = "data/synthetic"
    sql_models_dir: str = "sql/models"

    # Claude call transcript analytics (paid API — disabled by default)
    anthropic_api_key: SecretStr | None = None
    claude_analysis_enabled: bool = False
    claude_model: str = "claude-sonnet-5-5"
    claude_effort: str = "medium"
    claude_max_tokens: int = Field(default=4000, ge=1000, le=16000)
    claude_run_budget_usd: float = Field(default=0.50, gt=0, le=10)
    claude_timeout_seconds: float = Field(default=120.0, gt=0, le=600)

    # Security, webhooks & CRM workflow automation
    webhook_secret: SecretStr | None = None
    webhook_max_skew_seconds: int = Field(default=300, ge=30, le=3600)
    admin_api_key: SecretStr | None = None
    routing_default_csm_owner_id: str | None = None
    routing_default_ae_owner_id: str | None = None
    crm_action_max_attempts: int = Field(default=3, ge=1, le=10)

    # Public read-only demo mode
    demo_mode: bool = False
    demo_snapshot_path: str = "data/demo/demo_snapshot.sql"
    demo_database_path: str = str(Path(tempfile.gettempdir()) / "retentionsignal-demo.db")

    @model_validator(mode="after")
    def _apply_demo_mode(self) -> "Settings":
        if self.demo_mode:
            self.hubspot_access_token = None
            self.hubspot_allow_writes = False
            self.anthropic_api_key = None
            self.claude_analysis_enabled = False
            self.webhook_secret = None
            self.admin_api_key = None
            self.database_path = self.demo_database_path
        return self

    @field_validator("routing_default_csm_owner_id", "routing_default_ae_owner_id", mode="before")
    @classmethod
    def _blank_is_none(cls, v: object) -> object:
        return None if isinstance(v, str) and not v.strip() else v


@lru_cache
def get_settings() -> Settings:
    return Settings()

"""Application settings loaded from environment variables."""

from functools import lru_cache
from typing import Literal

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Central configuration for FastAPI, PostgreSQL, Redis, Email, and LangGraph/Groq agents."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    database_url: str = (
        "postgresql+asyncpg://order_user:order_pass@localhost:5432/order_automation"
    )
    sync_database_url: str = (
        "postgresql+psycopg2://order_user:order_pass@localhost:5432/order_automation"
    )
    redis_url: str = "redis://localhost:6379/0"

    groq_api_key: str = ""
    groq_model: str = "openai/gpt-oss-120b"
    groq_triage_model: str = "openai/gpt-oss-20b"

    # Alternative generic LLM_* env vars (used as fallback when GROQ_* are unset)
    llm_api_key: str = ""
    llm_model: str = ""
    llm_base_url: str = ""

    @property
    def effective_groq_api_key(self) -> str:
        key = (self.groq_api_key or self.llm_api_key).strip()
        if key == "your_groq_api_key_here":
            return ""
        return key

    @property
    def effective_groq_model(self) -> str:
        return (self.llm_model or self.groq_model or "openai/gpt-oss-120b").strip()

    @property
    def effective_groq_triage_model(self) -> str:
        return (self.groq_triage_model or "openai/gpt-oss-20b").strip()

    @property
    def effective_groq_base_url(self) -> str | None:
        raw = self.llm_base_url.strip().rstrip("/")
        if not raw:
            return None
        # groq.Groq appends /openai/v1 internally; strip it if user provided an OpenAI-compat URL
        if raw.endswith("/openai/v1"):
            raw = raw[: -len("/openai/v1")]
        return raw or None

    api_base_url: str = "http://localhost:8000"

    # Email Ingestion (Gmail OAuth / IMAP / Simulated)
    email_provider: Literal["simulated", "imap", "gmail_api"] = "simulated"
    email_poll_interval_seconds: float = 10.0

    imap_host: str = "imap.gmail.com"
    imap_port: int = 993
    imap_username: str = ""
    imap_password: str = ""
    imap_mailbox: str = "INBOX"

    google_client_id: str = ""
    google_client_secret: str = ""
    google_redirect_uri: str = "http://localhost:8000/api/auth/gmail/callback"
    gmail_poll_interval_seconds: float = 15.0

    gmail_client_id: str = ""
    gmail_client_secret: str = ""
    gmail_refresh_token: str = ""
    gmail_user_id: str = "me"

    @property
    def effective_google_client_id(self) -> str:
        return (self.google_client_id or self.gmail_client_id).strip()

    @property
    def effective_google_client_secret(self) -> str:
        return (self.google_client_secret or self.gmail_client_secret).strip()

    llm_concurrency_limit: int = 2
    llm_pacing_seconds: float = 0.5
    docling_do_ocr: bool = True
    start_workers_in_app: bool = True
    agent_max_iterations: int = 5
    supervisor_order_timeout_seconds: float = 45.0
    supervisor_max_retries: int = 2


@lru_cache
def get_settings() -> Settings:
    """Return cached application settings."""
    return Settings()

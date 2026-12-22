"""All configuration comes from environment variables (or backend/.env).

Nothing secret is hard-coded; see .env.example for every setting.
"""

from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

BACKEND_DIR = Path(__file__).resolve().parent.parent


def is_unset(value: str) -> bool:
    """Empty, or still the template placeholder (e.g. "<your-key>", "https://<your-resource>...")."""
    return not value.strip() or "<" in value or ">" in value


AZURE_REQUIRED = (
    "azure_openai_endpoint",
    "azure_openai_api_key",
    "azure_openai_chat_deployment",
    "azure_openai_embedding_deployment",
)


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=BACKEND_DIR / ".env", extra="ignore", hide_input_in_errors=True)

    # --- database ---
    database_url: str = "postgresql+psycopg://books:books@localhost:5433/books"

    # --- auth ---
    jwt_secret: str = Field(min_length=32)
    jwt_expire_minutes: int = 60 * 24

    # --- web ---
    cors_origins: str = "http://localhost:3000"  # comma-separated

    # --- uploads (must be the SAME directory for the API and the worker) ---
    upload_dir: Path = BACKEND_DIR / "data" / "uploads"
    max_upload_mb: int = 50

    # --- AI provider ---
    # "azure" = Azure OpenAI (real). "fake" = deterministic offline stand-in for
    # local development and automated checks; it is NOT a summarizer.
    ai_provider: Literal["azure", "fake"] = "azure"
    azure_openai_endpoint: str = ""
    azure_openai_api_key: str = ""
    azure_openai_api_version: str = "2024-10-21"
    azure_openai_chat_deployment: str = ""
    azure_openai_embedding_deployment: str = ""
    azure_openai_max_retries: int = 6        # SDK retries 429/5xx, honouring Retry-After
    azure_openai_timeout_seconds: int = 120
    embedding_dim: int = 1536  # must match vector(1536) in migrations/001_init.sql

    # --- summarization ---
    # Upper bound on the estimated prompt size of ANY summarization call. Sections
    # and reduce stages are sized to stay under it, however long the book is.
    summary_max_input_tokens: int = Field(default=12000, ge=2000)

    # --- legacy Word .doc conversion (LibreOffice, run by the worker) ---
    soffice_path: str = ""          # empty = auto-detect (PATH, then the macOS app bundle)
    doc_convert_timeout_seconds: int = 180

    # --- worker ---
    worker_poll_seconds: float = 2.0
    job_stale_minutes: int = 15  # a "running" job older than this is assumed dead and retried

    log_level: str = "INFO"

    @model_validator(mode="after")
    def _check_azure(self):
        if self.ai_provider == "azure":
            missing = [
                name
                for name in AZURE_REQUIRED
                if is_unset(getattr(self, name))
            ]
            if missing:
                raise ValueError(f"AI_PROVIDER=azure but these are not set (or still placeholders): {', '.join(m.upper() for m in missing)}")
        # A relative UPLOAD_DIR means "relative to backend/", never to the current
        # shell directory, so the API and the worker always agree on it.
        if not self.upload_dir.is_absolute():
            self.upload_dir = (BACKEND_DIR / self.upload_dir).resolve()
        if self.embedding_dim != 1536:
            raise ValueError("EMBEDDING_DIM must be 1536 to match the chunks.embedding column")
        return self

    @property
    def cors_origin_list(self) -> list[str]:
        return [o.strip() for o in self.cors_origins.split(",") if o.strip()]


@lru_cache
def get_settings() -> Settings:
    return Settings()

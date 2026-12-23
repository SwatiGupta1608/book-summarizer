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
GROQ_REQUIRED = ("groq_api_key", "groq_base_url", "groq_chat_model", "local_embedding_model")


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=BACKEND_DIR / ".env", extra="ignore", hide_input_in_errors=True)

    # --- database ---
    database_url: str = "postgresql+psycopg://books:books@localhost:5433/books"

    # --- auth ---
    jwt_secret: str = Field(min_length=32)
    jwt_expire_minutes: int = 60 * 24
    # False on a public demo: only accounts created by an operator can log in
    # (deploy/create-demo-account.py). Login and every other route are unchanged.
    allow_signup: bool = True

    # --- web ---
    cors_origins: str = "http://localhost:3000"  # comma-separated

    # --- uploads (must be the SAME directory for the API and the worker) ---
    upload_dir: Path = BACKEND_DIR / "data" / "uploads"
    max_upload_mb: int = 50
    # Abuse / free-quota protection for a public demo (0 = unlimited). Rolling 24 h, per user.
    max_uploads_per_user_per_day: int = Field(default=10, ge=0)
    max_questions_per_user_per_day: int = Field(default=100, ge=0)
    max_book_pages: int = Field(default=1500, ge=1)  # longer documents fail with a clear message

    # --- AI provider ---
    #   azure: Azure OpenAI chat + Azure OpenAI embeddings (1536 dims)
    #   groq:  Groq chat (OpenAI-compatible API) + a LOCAL embedding model (fastembed/ONNX)
    #   fake:  deterministic offline stand-in for local development and automated
    #          checks; it is NOT a summarizer. Never used as a fallback.
    ai_provider: Literal["azure", "groq", "fake"] = "azure"
    azure_openai_endpoint: str = ""
    azure_openai_api_key: str = ""
    azure_openai_api_version: str = "2024-10-21"
    azure_openai_chat_deployment: str = ""
    azure_openai_embedding_deployment: str = ""
    azure_openai_max_retries: int = 6        # SDK retries 429/5xx, honouring Retry-After
    azure_openai_timeout_seconds: int = 120
    # Dimension of Azure (and fake) embeddings. chunks.embedding has no fixed size
    # since migration 002; each book records the model + dimension it was indexed with.
    embedding_dim: int = 1536

    # --- Groq (chat only; Groq offers no embedding models) ---
    groq_api_key: str = ""
    groq_base_url: str = "https://api.groq.com/openai/v1"
    groq_chat_model: str = "openai/gpt-oss-20b"
    groq_reasoning_effort: Literal["low", "medium", "high"] = "low"  # gpt-oss models only
    # Extra completion budget for hidden reasoning (billed as completion tokens, and
    # Groq reserves the whole budget against GROQ_TPM). Measured at effort "low":
    # answers <=160 and section summaries ~250 completion tokens in total; the
    # exact-100-word calls get 4x this (they used up to ~1,400).
    groq_reasoning_tokens: int = Field(default=512, ge=0)
    groq_max_retries: int = Field(default=3, ge=0)  # SDK retries 429/5xx with backoff, honours Retry-After
    groq_timeout_seconds: int = 60
    # Free-tier limits (per model). RPD and TPM are reported in Groq's response
    # headers; RPM and TPD are not, so these are conservative defaults: check
    # https://console.groq.com/settings/limits and adjust.
    groq_rpm: int = 30
    groq_tpm: int = 8000
    groq_rpd: int = 100
    groq_tpd: int = 200000
    # Largest estimated prompt for one call. Must leave room under GROQ_TPM for the
    # completion + reasoning budget (a single request larger than TPM is rejected).
    groq_max_input_tokens: int = Field(default=6000, ge=2000)

    # --- local embeddings (used with AI_PROVIDER=groq) ---
    embedding_threads: int = Field(default=0, ge=0)  # ONNX Runtime threads for local embeddings; 0 = all cores
    local_embedding_model: str = "BAAI/bge-small-en-v1.5"
    embedding_cache_dir: Path = BACKEND_DIR / "data" / "models"  # downloaded once, then reused offline

    # --- summarization ---
    # Upper bound on the estimated prompt size of ANY summarization call. Sections
    # and reduce stages are sized to stay under it, however long the book is.
    summary_max_input_tokens: int = Field(default=12000, ge=2000)
    # full:   every page goes to the chat model (map-reduce). Best coverage, ~1.3 tokens
    #         per word of book: fine for Azure, far beyond Groq's free tier for 500 pages.
    # hybrid: extractive-abstractive. All text is still indexed for Q&A, but each section
    #         sends only representative excerpts (chosen locally from the embeddings).
    # auto:   hybrid for groq, full for azure and fake.
    summary_strategy: Literal["auto", "full", "hybrid"] = "auto"
    summary_max_sections: int = Field(default=12, ge=1, le=40)
    summary_min_section_words: int = Field(default=3000, ge=200)  # short books get fewer sections
    summary_evidence_words: int = Field(default=18000, ge=1000)   # total excerpt budget per book (hybrid)
    summary_min_section_evidence_words: int = Field(default=400, ge=50)

    # --- legacy Word .doc conversion (LibreOffice, run by the worker) ---
    soffice_path: str = ""          # empty = auto-detect (PATH, then the macOS app bundle)
    doc_convert_timeout_seconds: int = 180

    # --- worker ---
    worker_poll_seconds: float = 2.0
    job_stale_minutes: int = 15  # unused since 003 (see JOB_LEASE_SECONDS); kept so old .env files load
    # A running job's worker renews its lease every JOB_HEARTBEAT_SECONDS; another worker
    # may reclaim it only after JOB_LEASE_SECONDS without a heartbeat (crash recovery).
    job_heartbeat_seconds: int = Field(default=20, ge=1)
    job_lease_seconds: int = Field(default=90, ge=5)
    job_max_deferrals: int = Field(default=12, ge=1)  # postponements for AI quota before giving up

    # --- shared AI quota (Groq), coordinated through PostgreSQL across API + workers ---
    # Headroom background ingestion must leave for interactive Q&A:
    quota_interactive_reserve_tokens: int = 3500   # per minute (about one answer)
    quota_interactive_reserve_requests: int = 10   # per day
    quota_interactive_reserve_day_tokens: int = 30000
    quota_max_wait_interactive_seconds: int = 30   # a question waits at most this long, then 503
    quota_max_wait_background_seconds: int = 300   # longer waits defer the job instead

    log_level: str = "INFO"

    @model_validator(mode="after")
    def _check_azure(self):
        # The example value is public, and long enough to pass min_length: refuse it.
        weak = self.jwt_secret.lower()
        if is_unset(self.jwt_secret) or "change-me" in weak or len(set(self.jwt_secret)) < 8:
            raise ValueError("JWT_SECRET is a placeholder or too weak. Generate one with: "
                             "python3 -c \"import secrets; print(secrets.token_urlsafe(48))\"")
        if self.ai_provider == "azure":
            missing = [
                name
                for name in AZURE_REQUIRED
                if is_unset(getattr(self, name))
            ]
            if missing:
                raise ValueError(f"AI_PROVIDER=azure but these are not set (or still placeholders): {', '.join(m.upper() for m in missing)}")
        if self.ai_provider == "groq":
            missing = [name for name in GROQ_REQUIRED if is_unset(str(getattr(self, name)))]
            if missing:
                raise ValueError(f"AI_PROVIDER=groq but these are not set (or still placeholders): {', '.join(m.upper() for m in missing)}")
        # A relative UPLOAD_DIR means "relative to backend/", never to the current
        # shell directory, so the API and the worker always agree on it.
        if not self.upload_dir.is_absolute():
            self.upload_dir = (BACKEND_DIR / self.upload_dir).resolve()
        if not self.embedding_cache_dir.is_absolute():
            self.embedding_cache_dir = (BACKEND_DIR / self.embedding_cache_dir).resolve()
        return self

    @property
    def effective_summary_strategy(self) -> str:
        if self.summary_strategy != "auto":
            return self.summary_strategy
        return "hybrid" if self.ai_provider == "groq" else "full"

    @property
    def chat_max_input_tokens(self) -> int:
        """Prompt budget for one summarization call with the ACTIVE chat provider."""
        if self.ai_provider == "groq":
            return min(self.summary_max_input_tokens, self.groq_max_input_tokens)
        return self.summary_max_input_tokens

    @property
    def cors_origin_list(self) -> list[str]:
        return [o.strip() for o in self.cors_origins.split(",") if o.strip()]


@lru_cache
def get_settings() -> Settings:
    return Settings()

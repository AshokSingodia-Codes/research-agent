from typing import Any

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # API Keys & Auth
    anthropic_api_key: str = ""
    groq_api_key: str = ""
    gemini_api_key: str = ""
    openrouter_api_key: str = ""
    grok_api_key: str = ""
    tavily_api_key: str = ""
    api_key: str = ""  # Deprecated: retained only for migration/tests; use per-user DB keys
    api_key_pepper: str = ""  # Required in production for hashing per-user API keys
    admin_api_key: str = ""  # Optional ops/admin key
    metrics_token: str = ""  # Optional bearer token for /metrics
    stream_token_secret: str = ""  # Secret for signing short-lived stream tokens
    env: str = "production"  # "development", "staging", "production"
    cors_origins: list[str] = ["http://localhost:8000", "http://127.0.0.1:8000"]

    # Database & Quotas
    database_url: str = "sqlite+aiosqlite:///./research_agent.db"
    daily_run_limit: int = 50
    daily_usd_cap: float = 10.0
    max_request_body_bytes: int = 65536
    run_retention_days: int = 30
    worker_max_delivery_attempts: int = 3

    @field_validator("cors_origins", mode="before")
    @classmethod
    def parse_cors_origins(cls, v: Any) -> list[str]:
        if isinstance(v, str):
            import json

            v_stripped = v.strip()
            if v_stripped.startswith("[") and v_stripped.endswith("]"):
                try:
                    return json.loads(v_stripped)
                except Exception:
                    pass
            return [origin.strip() for origin in v.split(",") if origin.strip()]
        return v

    # Security & Integrity
    checkpoint_hmac_key: str = ""

    # Global LLM Model Defaults
    groq_model: str = "llama-3.3-70b-versatile"
    anthropic_model: str = "claude-sonnet-4-20250514"
    gemini_model: str = "gemini-2.0-flash"
    openrouter_model: str = "meta-llama/llama-3.3-70b-instruct:free"
    grok_model: str = "grok-beta"
    llm_timeout_seconds: float = 30.0
    llm_max_retries: int = 2

    # Per-Agent Providers & Models ("groq", "anthropic", "fake")
    planner_provider: str = "groq"
    planner_model: str = "llama-3.3-70b-versatile"

    researcher_provider: str = "groq"
    researcher_model: str = "llama-3.3-70b-versatile"

    writer_provider: str = "groq"
    writer_model: str = "llama-3.3-70b-versatile"

    supervisor_provider: str = "groq"
    supervisor_model: str = "llama-3.3-70b-versatile"

    critic_provider: str = "groq"
    critic_model: str = "llama-3.3-70b-versatile"

    # Redis Persistence
    redis_url: str = "redis://localhost:6379/0"
    use_fake_redis: bool = True
    redis_ttl_seconds: int = 86400  # 24 hours

    # Concurrency & Networking
    concurrency_limit: int = 3
    max_parallel_researchers: int = 3
    max_concurrent_runs: int = 5
    max_active_runs_per_user: int = 3
    worker_visibility_timeout: float = 300.0
    run_worker_inprocess: bool = True
    request_timeout_seconds: float = 30.0

    # Hard Budgets
    max_subquestions: int = 5
    max_searches_per_subquestion: int = 3
    max_total_tokens: int = 50000
    max_usd_cost: float = 1.00
    wall_clock_timeout_seconds: float = 600.0
    max_repair_attempts: int = 2
    max_revision_loops: int = 1
    max_results_per_domain: int = 2
    extracted_token_cap: int = 2500

    # Citation Thresholds
    citation_coverage_threshold: float = 0.80
    support_threshold: float = 0.80

    # Academic Search & Vector Settings
    openalex_api_key: str = ""
    openalex_mailto: str = ""
    enable_academic_search: bool = True
    embedder: str = "hash"  # "hash" (deterministic offline/fast) or "bge"

    # Observability
    sentry_dsn: str = ""

    # Mock Overrides for Tests ("true", "false", "auto")
    mock_search: str = "auto"
    mock_llm: str = "auto"

    @property
    def is_mock_llm(self) -> bool:
        val = str(self.mock_llm).lower()
        if val in ("true", "1", "yes"):
            return True
        if val in ("false", "0", "no"):
            return False
        # auto: mock if no LLM keys are provided
        return not bool(
            self.anthropic_api_key
            or self.groq_api_key
            or self.gemini_api_key
            or self.openrouter_api_key
            or self.grok_api_key
        )

    @property
    def is_mock_search(self) -> bool:
        val = str(self.mock_search).lower()
        if val in ("true", "1", "yes"):
            return True
        if val in ("false", "0", "no"):
            return False
        return False  # Real search enabled (Tavily with DuckDuckGo fallback)


settings = Settings()

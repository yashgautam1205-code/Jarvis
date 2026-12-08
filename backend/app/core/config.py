"""
Application configuration using Pydantic Settings.
All environment variables are loaded here.
"""

import os
import ipaddress
from pathlib import Path
from typing import Optional

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


_repository_root = Path(__file__).resolve().parents[3]
_backend_root = Path(__file__).resolve().parents[2]
_env_files = [
    _repository_root / ".env",
    _backend_root / ".env",
    _repository_root / "backend.env",
]
if os.environ.get("JARVIS_ENV_FILE"):
    _env_files.append(Path(os.environ["JARVIS_ENV_FILE"]))

# Later files override earlier files. Avoid loading the same path twice when
# JARVIS_ENV_FILE points to one of the standard files.
_unique_env_files = []
_seen_env_files = set()
for _env_file in _env_files:
    _normalized_env_file = os.path.normcase(str(_env_file.resolve()))
    if _normalized_env_file not in _seen_env_files:
        _seen_env_files.add(_normalized_env_file)
        _unique_env_files.append(_env_file)
_env_files = _unique_env_files


class Settings(BaseSettings):
    """Application settings loaded from environment variables."""

    model_config = SettingsConfigDict(
        env_file=tuple(_env_files),
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    # Application
    app_name: str = "JARVIS AI Desktop Assistant"
    app_version: str = "1.0.0"
    debug: bool = False

    @field_validator("debug", mode="before")
    @classmethod
    def parse_debug(cls, v):
        if isinstance(v, str):
            return v.lower() in ("true", "1", "yes", "on", "debug")
        return bool(v)
    host: str = "127.0.0.1"
    port: int = 8000

    # CORS
    cors_origins: str = "http://localhost:3000,http://localhost:5173,http://127.0.0.1:3000,http://127.0.0.1:5173"

    # Gemini is the active cloud AI provider. Ollama/OpenAI settings remain
    # readable for backward-compatible local configuration, but are not routed.
    ai_provider: str = "gemini"

    gemini_enabled: bool = True
    gemini_api_key: Optional[SecretStr] = None
    gemini_primary_model: str = Field(default="gemini-3.5-flash-lite", min_length=1, max_length=100)
    gemini_fallback_model: str = Field(default="gemini-3.8-flash", min_length=1, max_length=100)
    gemini_request_timeout: float = Field(default=60.0, gt=0, le=300)
    gemini_max_retries: int = Field(default=2, ge=0, le=5)
    gemini_streaming_enabled: bool = True

    # Legacy OpenAI settings are retained for configuration compatibility only.
    openai_api_key: Optional[str] = None
    openai_model: str = "gpt-4o-mini"
    openai_max_tokens: int = 4096
    openai_temperature: float = 0.7

    # Ollama (Local AI - 'gemma:2b' for instant ms replies, 'qwen3:8b' for heavy reasoning)
    ollama_base_url: str = "http://localhost:11434/v1"
    ollama_model: str = "qwen3:8b"

    # Keyless HTML search. Use {query} in the URL for engines with custom paths.
    search_provider: str = "duckduckgo"
    search_engine_url: str = "https://html.duckduckgo.com/html/?q={query}"
    search_timeout_seconds: float = Field(default=10.0, gt=0, le=60)

    # Olostep is opt-in. Credentials are only read by the backend.
    olostep_enabled: bool = False
    olostep_api_key: Optional[str] = None
    olostep_timeout_seconds: float = Field(default=60.0, gt=0, le=180)
    olostep_max_queries_per_task: int = Field(default=3, ge=1, le=10)
    olostep_max_pages_per_task: int = Field(default=12, ge=1, le=100)
    olostep_task_timeout_seconds: int = Field(default=180, ge=10, le=600)
    olostep_global_credit_budget: int = Field(default=1000, ge=1)
    olostep_task_credit_budget: int = Field(default=50, ge=1)
    olostep_global_budget_period_days: int = Field(default=30, ge=1, le=365)
    olostep_cache_ttl_seconds: int = Field(default=900, ge=0, le=86400)

    # Database
    database_url: str = "sqlite+aiosqlite:///./data/jarvis.db"
    database_path: str = str(Path(__file__).resolve().parent.parent.parent / "data" / "jarvis.db")

    # Voice
    whisper_model: str = "base"
    tts_enabled: bool = False
    voice_speed: float = Field(default=1.0, ge=0.5, le=2.0)
    piper_executable: str = "piper"
    piper_model_path: str = "models/en_US-lessac-medium.onnx"
    wake_word_enabled: bool = False
    wake_word_model: str = "hey_jarvis"
    wake_word_threshold: float = Field(default=0.5, ge=0.1, le=1)
    wake_word_cooldown_seconds: float = Field(default=5.0, ge=1, le=60)

    # Google OAuth integrations (credentials are required per installation).
    google_client_id: Optional[str] = None
    google_client_secret: Optional[str] = None
    google_redirect_uri: str = "http://127.0.0.1:8000/api/integrations/google/callback"
    google_token_encryption_key: Optional[str] = None
    stripe_secret_key: Optional[str] = None
    stripe_webhook_secret: Optional[str] = None
    saucedemo_username: Optional[SecretStr] = None
    saucedemo_password: Optional[SecretStr] = None
    payment_currency: str = "USD"
    stripe_reconciliation_interval_seconds: int = Field(default=10, ge=1, le=300)
    stripe_reconciliation_max_attempts: int = Field(default=8, ge=1, le=20)

    # Security
    jarvis_desktop_token: Optional[SecretStr] = None
    allowed_directories: str = str(Path.home())
    max_file_size_mb: int = 50

    # Logging
    log_level: str = "INFO"
    log_file: str = str(Path(__file__).resolve().parent.parent.parent / "data" / "jarvis.log")

    @property
    def cors_origin_list(self) -> list[str]:
        """Parse CORS origins from comma-separated string."""
        return [origin.strip() for origin in self.cors_origins.split(",") if origin.strip()]

    @property
    def allowed_directory_list(self) -> list[Path]:
        """Parse allowed directories from comma-separated string."""
        return [Path(d.strip()) for d in self.allowed_directories.split(",") if d.strip()]

    @property
    def has_openai_key(self) -> bool:
        """Check if OpenAI API key is configured and not a placeholder."""
        if not self.openai_api_key or not self.openai_api_key.strip():
            return False
        key = self.openai_api_key.strip()
        if "your-key" in key or "your-openai" in key or key.startswith("sk-your"):
            return False
        return True

    @property
    def has_gemini_key(self) -> bool:
        """Check whether a non-placeholder Gemini API key is configured."""
        if not self.gemini_api_key:
            return False
        key = self.gemini_api_key.get_secret_value().strip().lower()
        return key not in {"", "your-key", "your-gemini-api-key", "changeme"}

    @property
    def has_olostep_key(self) -> bool:
        """Check whether a non-placeholder Olostep API key is configured."""
        if not self.olostep_api_key or not self.olostep_api_key.strip():
            return False
        key = self.olostep_api_key.strip().lower()
        return key not in {"your-key", "your-olostep-api-key", "changeme"}

    @field_validator("search_provider")
    @classmethod
    def validate_search_provider(cls, value: str) -> str:
        normalized = value.strip().lower()
        if normalized in {"none", "serper"}:
            return "duckduckgo"
        if normalized not in {"duckduckgo", "custom"}:
            raise ValueError("SEARCH_PROVIDER must be either 'duckduckgo' or 'custom'.")
        return normalized

    @field_validator("host")
    @classmethod
    def require_loopback_backend(cls, value: str) -> str:
        normalized = value.strip().lower()
        if normalized == "localhost":
            return normalized
        try:
            if ipaddress.ip_address(normalized).is_loopback:
                return normalized
        except ValueError:
            pass
        raise ValueError("JARVIS backend must bind to a loopback address for local authentication")


# Singleton settings instance
settings = Settings()

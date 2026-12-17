from functools import lru_cache

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        # Unknown env vars are fine — don't error on them
        extra="ignore",
    )

    # GitHub App credentials
    github_app_id: str = ""
    github_private_key: str = ""     # Full PEM string (newlines as \n)
    github_webhook_secret: str = ""

    # Groq
    groq_api_key: str = ""
    groq_model: str = "qwen/qwen3.8-27b"

    # Redis (queue + token cache)
    redis_url: str = "redis://localhost:6379"

    # PostgreSQL (audit log — optional)
    database_url: str = ""

    # Worker
    worker_concurrency: int = Field(default=3, gt=0, le=64)
    worker_metrics_port: int = Field(default=8001, ge=0, le=65535)
    dedup_ttl_seconds: int = Field(default=3600, gt=0, le=604800)
    max_job_attempts: int = Field(default=3, gt=0, le=10)
    retry_backoff_seconds: int = Field(default=30, gt=0, le=3600)
    job_visibility_timeout_seconds: int = Field(default=1200, gt=60, le=86400)

    # Behaviour
    max_files_per_review: int = Field(default=50, gt=0, le=300)
    max_patch_chars: int = Field(default=80_000, gt=0, le=1_000_000)
    max_queue_depth: int = Field(default=100, gt=0, le=100_000)
    allow_inprocess_fallback: bool = True
    log_level: str = "INFO"

    # Per-agent timeouts (seconds)
    specialist_timeout_seconds: int = Field(default=180, gt=0, le=3600)
    coordinator_timeout_seconds: int = Field(default=120, gt=0, le=3600)

    # Files/extensions to never review
    ignored_patterns: list[str] = [
        # Dependency lock files
        "package-lock.json",
        "yarn.lock",
        "pnpm-lock.yaml",
        "poetry.lock",
        "Pipfile.lock",
        "Gemfile.lock",
        "composer.lock",
        "Cargo.lock",
        "go.sum",
        "*.lock",

        # Minified / bundled assets
        "*.min.js",
        "*.min.css",
        "*.bundle.js",
        "*.chunk.js",

        # Source maps
        "*.map",

        # Generated / auto code
        "*.generated.*",
        "*.auto.*",
        "*.g.dart",
        "*.pb.go",
        "*.pb.swift",
        "*.pb.cc",
        "*.pb.h",
        "*.pb",

        # Build output directories
        "dist/",
        "build/",
        "out/",
        ".next/",
        ".nuxt/",
        ".svelte-kit/",
        "target/",
        "bin/",
        "obj/",
        "__pycache__/",

        # Dependency directories
        "node_modules/",
        "vendor/",
        ".venv/",
        "venv/",
        "env/",

        # Compiled bytecode
        "*.pyc",
        "*.pyo",
        "*.class",
        "*.o",
        "*.a",
        "*.so",
        "*.dll",
        "*.exe",

        # Database migrations (auto-generated)
        "migrations/",
        "alembic/versions/",

        # Test snapshots and fixtures
        "*.snap",
        "__snapshots__/",

        # Documentation and config that doesn't need code review
        "*.md",
        "*.rst",
        "*.txt",
        "*.csv",
        "*.json",
        "*.yaml",
        "*.yml",
        "*.toml",
        "*.ini",
        "*.cfg",
        "*.env*",

        # Assets
        "*.svg",
        "*.png",
        "*.jpg",
        "*.jpeg",
        "*.gif",
        "*.ico",
        "*.woff",
        "*.woff2",
        "*.ttf",
        "*.eot",
    ]

    @field_validator("log_level")
    @classmethod
    def _validate_log_level(cls, value: str) -> str:
        level = str(value).strip().upper()
        if level not in {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}:
            raise ValueError("LOG_LEVEL must be DEBUG, INFO, WARNING, ERROR or CRITICAL")
        return level

    def validate_runtime_config(self) -> list[str]:
        """Return human-readable configuration errors without exposing secrets."""
        errors: list[str] = []
        required = {
            "GITHUB_APP_ID": self.github_app_id,
            "GITHUB_PRIVATE_KEY": self.github_private_key,
            "GITHUB_WEBHOOK_SECRET": self.github_webhook_secret,
            "GROQ_API_KEY": self.groq_api_key,
        }
        placeholders = {"your_app_id_here", "your_webhook_secret_here", "your_groq_api_key_here"}
        for name, value in required.items():
            if not str(value).strip() or str(value).strip().lower() in placeholders:
                errors.append(f"{name} is missing or still set to a placeholder")
        if self.github_app_id and not str(self.github_app_id).strip().isdigit():
            errors.append("GITHUB_APP_ID must be numeric")
        if self.github_private_key and "PRIVATE KEY" not in self.github_private_key:
            errors.append("GITHUB_PRIVATE_KEY does not look like a PEM private key")
        return errors

    def is_configured(self) -> bool:
        """Return True only when all required credentials are present and plausible."""
        return not self.validate_runtime_config()


@lru_cache
def get_settings() -> Settings:
    return Settings()

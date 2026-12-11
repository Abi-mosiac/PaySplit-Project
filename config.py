"""Environment and production configuration validation for PaySplit."""
from __future__ import annotations

import os
from collections.abc import Mapping
from urllib.parse import urlsplit, urlunsplit


PLACEHOLDERS = {
    "change-me", "changeme", "replace-me", "replace-with-a-random-secret-at-least-32-characters",
    "replace-with-a-different-random-secret-of-at-least-32-characters",
    "secret", "password", "test", "development", "demo",
}


def app_env(environ: Mapping[str, str] | None = None) -> str:
    values = os.environ if environ is None else environ
    return values.get("APP_ENV", "development").strip().lower() or "development"


def demo_enabled(environ: Mapping[str, str] | None = None) -> bool:
    values = os.environ if environ is None else environ
    return values.get("DEMO_MODE", "false").strip().lower() in {"1", "true", "yes", "on"}


def configured_database_url(environ: Mapping[str, str] | None = None) -> str:
    values = os.environ if environ is None else environ
    raw = values.get("DATABASE_URL", "").strip()
    if app_env(values) == "production":
        if not raw:
            raise RuntimeError("DATABASE_URL must be explicitly configured in production")
        parsed = urlsplit(raw)
        if parsed.scheme in {"sqlite", "sqlite+pysqlite"}:
            raise RuntimeError("Production DATABASE_URL must use PostgreSQL with the psycopg 3 driver")
        if parsed.scheme in {"postgres", "postgresql"}:
            parsed = parsed._replace(scheme="postgresql+psycopg")
            raw = urlunsplit(parsed)
        elif parsed.scheme != "postgresql+psycopg":
            raise RuntimeError("Production DATABASE_URL must use PostgreSQL with the psycopg 3 driver")
        return raw
    return raw or "sqlite:///./paysplit.db"


def _valid_secret(value: str) -> bool:
    normalized = value.strip().lower()
    return len(value.strip()) >= 32 and normalized not in PLACEHOLDERS and not any(
        marker in normalized for marker in (
            "replace-with", "change-me", "your-secret", "placeholder", "local-demo",
            "unit-test", "never-use-in-production",
        )
    ) and len(set(value.strip())) >= 12


def validate_environment(environ: Mapping[str, str] | None = None) -> None:
    values = os.environ if environ is None else environ
    environment = app_env(values)
    if environment != "production":
        return
    if demo_enabled(values):
        raise RuntimeError("DEMO_MODE must be disabled in production")
    configured_database_url(values)
    for name in ("JWT_SECRET", "KYC_ID_PEPPER"):
        if not _valid_secret(values.get(name, "")):
            raise RuntimeError(f"{name} must be configured with a strong, non-placeholder value in production")


def validate_worker_environment(environ: Mapping[str, str] | None = None) -> None:
    """Worker guard kept separate from API startup validation."""
    validate_environment(environ)
    if demo_enabled(environ):
        raise RuntimeError("The provider worker must not run with DEMO_MODE enabled")

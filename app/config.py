from __future__ import annotations

import os


def database_path() -> str:
    return os.getenv("TOMATO_DATABASE_PATH", "data/tomato.sqlite3")


def database_url() -> str | None:
    return (
        os.getenv("TOMATO_DATABASE_URL")
        or os.getenv("DATABASE_URL")
        or os.getenv("POSTGRES_URL")
    )


def jwt_secret() -> str:
    secret = os.getenv("TOMATO_JWT_SECRET")
    if not secret:
        raise RuntimeError("TOMATO_JWT_SECRET must be set.")
    return secret


def webhook_secret() -> str:
    secret = os.getenv("TOMATO_WEBHOOK_SECRET")
    if not secret:
        raise RuntimeError("TOMATO_WEBHOOK_SECRET must be set.")
    return secret


def eval_enabled() -> bool:
    value = os.getenv("TOMATO_ENABLE_EVAL", os.getenv("ENABLE_EVAL_HOOKS", "false"))
    return value.lower() in {"1", "true", "yes", "on"}


def worker_enabled() -> bool:
    return os.getenv("TOMATO_WORKER_ENABLED", "true").lower() in {"1", "true", "yes", "on"}


def dispatch_backend() -> str:
    configured = os.getenv("TOMATO_DISPATCH_BACKEND")
    if configured:
        return configured.lower()
    return "vercel" if os.getenv("VERCEL") == "1" else "local"


def cron_secret() -> str | None:
    return os.getenv("CRON_SECRET")

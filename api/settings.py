"""Load and validate configuration for the FastAPI service."""

from __future__ import annotations

import os
from dataclasses import dataclass
from functools import lru_cache
from typing import Mapping

from einthusan_dl import load_config


MAX_DOWNLOAD_WORKERS = 4


def download_workers_from_env(environ: Mapping[str, str] | None = None) -> int:
    """How many downloads may run at once (DOWNLOAD_WORKERS, default 1).

    Fails fast on a bad value rather than silently falling back, so a typo can't
    quietly leave downloads serial (or start far too many against the NAS)."""
    raw = (environ if environ is not None else os.environ).get("DOWNLOAD_WORKERS", "").strip()
    if not raw:
        return 1
    try:
        workers = int(raw)
    except ValueError:
        workers = 0
    if not 1 <= workers <= MAX_DOWNLOAD_WORKERS:
        raise RuntimeError(
            f"DOWNLOAD_WORKERS must be an integer from 1 to {MAX_DOWNLOAD_WORKERS}, got {raw!r}."
        )
    return workers


@dataclass(frozen=True)
class Settings:
    api_key: str
    core_config: dict


def load_settings(core_config: dict | None = None) -> Settings:
    """Build Settings for the API.

    `core_config` is injectable so tests don't need a real .env file;
    production callers omit it and it's loaded from einthusan_dl.load_config().
    """
    resolved_config = core_config if core_config is not None else load_config()
    api_key = os.environ.get("EINTHUSAN_API_KEY", "")
    if not api_key:
        raise RuntimeError(
            "EINTHUSAN_API_KEY is not set. Set it in .env or the environment "
            "before starting the API server."
        )
    download_workers_from_env()  # validate now so a typo fails at boot; the pool reads it lazily
    return Settings(api_key=api_key, core_config=resolved_config)


@lru_cache
def get_settings() -> Settings:
    """Cached settings accessor for production use (api/__main__.py)."""
    return load_settings()

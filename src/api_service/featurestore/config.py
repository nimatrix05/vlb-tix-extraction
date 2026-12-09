"""Settings from environment variables only (no secrets in files)."""
from __future__ import annotations

import os
from dataclasses import dataclass


@dataclass(frozen=True)
class Config:
    database_url: str
    max_batch: int = 1000
    max_page: int = 1000

    @classmethod
    def from_env(cls) -> "Config":
        url = os.environ.get("DATABASE_URL", "")
        if not url:
            raise RuntimeError("DATABASE_URL ist nicht gesetzt (z. B. postgresql://user:password@db:5432/featurestore)")
        return cls(database_url=url, max_batch=int(os.environ.get("FS_MAX_BATCH", "1000")),
                   max_page=int(os.environ.get("FS_MAX_PAGE", "1000")))

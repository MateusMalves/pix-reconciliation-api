from __future__ import annotations

import os
from dataclasses import dataclass


@dataclass(frozen=True)
class Settings:
    # SQLite by default so the project runs/tests without Docker.
    # Docker Compose sets DATABASE_URL to PostgreSQL.
    database_url: str = os.getenv("DATABASE_URL", "sqlite:///./pix_reconciliation.db")


settings = Settings()

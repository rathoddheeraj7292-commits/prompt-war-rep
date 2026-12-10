"""Shared pytest fixtures providing isolated temporary SQLite databases and TestClient."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend.database import clear_static_caches, init_db
from backend.main import app
from backend.security import rate_limiter


@pytest.fixture()
def temp_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    """Provide an isolated temporary SQLite database path per test."""
    db_file = str(tmp_path / "isolated_test.db")
    monkeypatch.setenv("DB_PATH", db_file)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.setenv("CUSTODIAN_ADMIN_TOKEN", "custodian-secret-key")
    clear_static_caches()
    rate_limiter.reset()
    init_db(db_file)
    return db_file


@pytest.fixture()
def client(temp_db: str) -> TestClient:
    """Provide a FastAPI TestClient wired to an isolated temporary SQLite DB."""
    with TestClient(app) as test_client:
        yield test_client

"""Phase 1 unit tests: database schema, foreign keys, indexes, seeds, RBAC, rate limiter, and image compression."""

from __future__ import annotations

import io
import sqlite3
from pathlib import Path

import pytest
from fastapi import HTTPException
from PIL import Image

from backend.database import (
    CAMPUS_ZONES_SEED,
    REWARDS_CATALOG_SEED,
    compute_rank_title,
    compute_streak_multiplier,
    get_cached_rewards_catalog,
    get_cached_zones,
    get_connection,
    get_db_path,
    get_upload_dir,
)
from backend.security import (
    SlidingWindowRateLimiter,
    sanitize_item_for_viewer,
    validate_and_compress_image,
    verify_custodian_admin,
)


def _make_png_bytes(width: int = 1200, height: int = 900, color: tuple[int, int, int] = (40, 140, 220)) -> bytes:
    img = Image.new("RGB", (width, height), color)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def test_schema_tables_indexes_and_seeds(temp_db: str) -> None:
    conn = get_connection(temp_db)
    try:
        tables = {
            row["name"]
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        expected_tables = {
            "campus_zones",
            "users",
            "items",
            "match_candidates",
            "interrogation_sessions",
            "recoveries",
            "rewards_catalog",
            "redeemed_vouchers",
            "agent_logs",
        }
        assert expected_tables.issubset(tables)

        indexes = {
            row["name"]
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()
        }
        assert {
            "idx_items_type_status",
            "idx_items_zone",
            "idx_matches_status_score",
            "idx_agent_logs_created",
            "idx_redeemed_vouchers_user",
            "idx_users_coins",
        }.issubset(indexes)

        zones_count = conn.execute("SELECT COUNT(*) AS c FROM campus_zones").fetchone()["c"]
        rewards_count = conn.execute("SELECT COUNT(*) AS c FROM rewards_catalog").fetchone()["c"]
        assert zones_count == len(CAMPUS_ZONES_SEED) == 7
        assert rewards_count == len(REWARDS_CATALOG_SEED) == 6
        assert conn.execute("PRAGMA journal_mode;").fetchone()[0].lower() == "wal"
        assert len(get_cached_zones(temp_db)) == 7
        assert len(get_cached_rewards_catalog(temp_db)) == 6
    finally:
        conn.close()


def test_foreign_key_enforcement(temp_db: str) -> None:
    conn = get_connection(temp_db)
    try:
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                """
                INSERT INTO items (id, reporter_id, item_type, title, description, zone_id, event_timestamp, category, created_at)
                VALUES ('item_bad', 'nonexistent_user', 'lost', 'Keys', 'Silver keys', 'main_library', '2026-12-10T10:00:00Z', 'Keys', '2026-12-10T10:00:00Z')
                """
            )
    finally:
        conn.close()


def test_vercel_readonly_db_path_resolution(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("DB_PATH", raising=False)
    monkeypatch.setenv("VERCEL", "1")
    resolved = get_db_path()
    assert resolved.endswith("lost_and_found.db")
    assert Path(resolved).parent.exists()
    upload_dir = get_upload_dir()
    assert upload_dir.name == "uploads" and upload_dir.exists()

    monkeypatch.setenv("DB_PATH", "/custom/override.db")
    assert get_db_path() == "/custom/override.db"


def test_gamification_rank_and_streak_math() -> None:
    assert compute_rank_title(0) == "Rookie Scout"
    assert compute_rank_title(250) == "Field Agent"
    assert compute_rank_title(550) == "Lead Detective"
    assert compute_rank_title(1000) == "Campus Sherlock"
    assert compute_streak_multiplier(1) == 1.0
    assert compute_streak_multiplier(7) == 2.0
    assert compute_streak_multiplier(12) == 2.0


def test_rate_limiter_sliding_window() -> None:
    limiter = SlidingWindowRateLimiter()
    for _ in range(3):
        limiter.enforce("detective:user1", max_requests=3, window_seconds=60)
    with pytest.raises(HTTPException) as exc:
        limiter.enforce("detective:user1", max_requests=3, window_seconds=60)
    assert exc.value.status_code == 429
    # Independent bucket should still succeed
    limiter.enforce("detective:user2", max_requests=3, window_seconds=60)


def test_image_validation_and_compression() -> None:
    raw_png = _make_png_bytes(1600, 1200)
    data_uri, compressed = validate_and_compress_image(raw_png)
    assert data_uri.startswith("data:image/jpeg;base64,")
    assert len(compressed) < 150 * 1024

    with pytest.raises(HTTPException) as bad_fmt:
        validate_and_compress_image(b"not-an-image-at-all")
    assert bad_fmt.value.status_code == 400

    oversized = b"x" * (2 * 1024 * 1024 + 10)
    with pytest.raises(HTTPException) as too_big:
        validate_and_compress_image(oversized)
    assert too_big.value.status_code == 413


def test_rbac_and_dto_sanitization(temp_db: str) -> None:
    conn = get_connection(temp_db)
    try:
        # Student cannot access custodian admin
        with pytest.raises(HTTPException) as exc_student:
            verify_custodian_admin(conn, x_user_id="student_aria", x_admin_token="custodian-secret-key")
        assert exc_student.value.status_code == 403

        # Admin without valid token rejected
        with pytest.raises(HTTPException) as exc_bad_token:
            verify_custodian_admin(conn, x_user_id="custodian_1", x_admin_token="wrong-token")
        assert exc_bad_token.value.status_code == 403

        # Admin with valid token succeeds
        admin = verify_custodian_admin(conn, x_user_id="custodian_1", x_admin_token="custodian-secret-key")
        assert admin["id"] == "custodian_1"

        # Sanitization hides hidden_traits and embedding and blurs PII for non-owners
        sample_item = {
            "id": "item_1",
            "reporter_id": "student_rohan",
            "public_traits_json": '["Silver bezel", "USB-C port"]',
            "hidden_traits_json": '["Engraved initials RM", "Sticker on back"]',
            "embedding_json": "[0.1, 0.2]",
            "has_sensitive_pii": 1,
            "ocr_text": "ID 2026-99182",
        }
        public_view = sanitize_item_for_viewer(sample_item, viewer_id="student_aria", viewer_role="student")
        assert "hidden_traits_json" not in public_view
        assert "embedding_json" not in public_view
        assert public_view["pii_blurred"] is True
        assert public_view["ocr_text"] == "[REDACTED UNTIL VERIFIED]"

        admin_view = sanitize_item_for_viewer(
            sample_item,
            viewer_id="custodian_1",
            viewer_role="custodian_admin",
            admin_token_verified=True,
        )
        assert admin_view["pii_blurred"] is False
        assert admin_view["ocr_text"] == "ID 2026-99182"

        # Admin persona without verified token must NOT bypass PII redaction
        unverified_admin_view = sanitize_item_for_viewer(
            sample_item,
            viewer_id="custodian_1",
            viewer_role="custodian_admin",
            admin_token_verified=False,
        )
        assert unverified_admin_view["pii_blurred"] is True
        assert unverified_admin_view["ocr_text"] == "[REDACTED UNTIL VERIFIED]"
    finally:
        conn.close()

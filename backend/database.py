"""SQLite database schema, connection management, cached lookups, and seed data."""

from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from typing import Any, Iterator

BASE_DIR = Path(__file__).resolve().parent.parent
DEFAULT_DB_PATH = "lost_and_found.db"
RANK_SHERLOCK_COINS = 1000
RANK_LEAD_COINS = 550
RANK_FIELD_COINS = 250
MAX_STREAK_DAYS = 7

CAMPUS_ZONES_SEED: tuple[dict[str, Any], ...] = (
    {
        "id": "main_library",
        "name": "Main Library",
        "lat": 28.5450,
        "lon": 77.1926,
        "custodian_desk": "Library Ground Desk A",
        "locker_prefix": "LIB",
    },
    {
        "id": "student_union",
        "name": "Student Union",
        "lat": 28.5462,
        "lon": 77.1938,
        "custodian_desk": "Union Welcome Hub",
        "locker_prefix": "UNI",
    },
    {
        "id": "cafeteria",
        "name": "Cafeteria",
        "lat": 28.5457,
        "lon": 77.1945,
        "custodian_desk": "Central Cafe Counter",
        "locker_prefix": "CAF",
    },
    {
        "id": "lecture_hall",
        "name": "Lecture Hall Complex",
        "lat": 28.5444,
        "lon": 77.1912,
        "custodian_desk": "LHC Security Booth",
        "locker_prefix": "LHC",
    },
    {
        "id": "auditorium",
        "name": "Auditorium",
        "lat": 28.5435,
        "lon": 77.1934,
        "custodian_desk": "Auditorium Foyer Desk",
        "locker_prefix": "AUD",
    },
    {
        "id": "sports_complex",
        "name": "Sports Complex",
        "lat": 28.5476,
        "lon": 77.1904,
        "custodian_desk": "Arena Equipment Desk",
        "locker_prefix": "SPT",
    },
    {
        "id": "main_gate",
        "name": "Main Gate",
        "lat": 28.5422,
        "lon": 77.1955,
        "custodian_desk": "Main Gate Desk",
        "locker_prefix": "MGT",
    },
)

REWARDS_CATALOG_SEED: tuple[dict[str, Any], ...] = (
    {
        "id": "perk_cafe_coffee",
        "partner_name": "Campus Cafeteria",
        "title": "Free Cold Coffee / 25% Off",
        "description": "Redeemable at the Central Campus Cafe counter.",
        "coin_cost": 150,
        "promo_prefix": "CAFE",
        "badge_color": "amber",
        "stock": 100,
    },
    {
        "id": "perk_print_hub",
        "partner_name": "Print Hub",
        "title": "20 Free Laser Prints",
        "description": "Valid for B&W printing or report binding at Print Hub.",
        "coin_cost": 100,
        "promo_prefix": "PRINT",
        "badge_color": "navy",
        "stock": 150,
    },
    {
        "id": "perk_library_waiver",
        "partner_name": "Main Library",
        "title": "1-Time Late Fee Waiver",
        "description": "Clears one overdue book penalty up to 7 days.",
        "coin_cost": 200,
        "promo_prefix": "LIB",
        "badge_color": "emerald",
        "stock": 80,
    },
    {
        "id": "perk_food_delivery",
        "partner_name": "Zomato / Swiggy",
        "title": "₹100 Off Campus Order",
        "description": "Discount voucher for campus gate food deliveries.",
        "coin_cost": 300,
        "promo_prefix": "FEAST",
        "badge_color": "amber",
        "stock": 60,
    },
    {
        "id": "perk_bms_tickets",
        "partner_name": "BookMyShow",
        "title": "20% Off Movie Tickets",
        "description": "Weekend cinema discount for verified campus contributors.",
        "coin_cost": 350,
        "promo_prefix": "BMS",
        "badge_color": "navy",
        "stock": 50,
    },
    {
        "id": "perk_fest_vip",
        "partner_name": "Campus Fest",
        "title": "Campus Fest Priority Pass",
        "description": "Priority entry pass for the annual university festival.",
        "coin_cost": 500,
        "promo_prefix": "FESTVIP",
        "badge_color": "emerald",
        "stock": 25,
    },
)

DEFAULT_USERS_SEED: tuple[dict[str, Any], ...] = (
    {
        "id": "student_aria",
        "handle": "aria_vance",
        "display_name": "Aria Vance",
        "role": "student",
        "squad": "AI & ML Squad",
        "coins": 420,
        "streak_days": 3,
        "rank_title": "Field Agent",
        "verified_returns": 2,
        "reports_count": 3,
    },
    {
        "id": "student_rohan",
        "handle": "rohan_mehta",
        "display_name": "Rohan Mehta",
        "role": "student",
        "squad": "CSE Dept",
        "coins": 680,
        "streak_days": 5,
        "rank_title": "Lead Detective",
        "verified_returns": 4,
        "reports_count": 5,
    },
    {
        "id": "student_maya",
        "handle": "maya_lin",
        "display_name": "Maya Lin",
        "role": "student",
        "squad": "Robotics Club",
        "coins": 310,
        "streak_days": 2,
        "rank_title": "Field Agent",
        "verified_returns": 1,
        "reports_count": 2,
    },
    {
        "id": "student_kabir",
        "handle": "kabir_nair",
        "display_name": "Kabir Nair",
        "role": "student",
        "squad": "Hostel Block A",
        "coins": 195,
        "streak_days": 1,
        "rank_title": "Rookie Scout",
        "verified_returns": 1,
        "reports_count": 1,
    },
    {
        "id": "custodian_1",
        "handle": "vikram_rao",
        "display_name": "Officer Vikram Rao",
        "role": "custodian_admin",
        "squad": "Campus Security",
        "coins": 0,
        "streak_days": 1,
        "rank_title": "Custodian Chief",
        "verified_returns": 0,
        "reports_count": 0,
    },
)

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS campus_zones (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL UNIQUE,
    lat REAL NOT NULL,
    lon REAL NOT NULL,
    custodian_desk TEXT NOT NULL,
    locker_prefix TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS users (
    id TEXT PRIMARY KEY,
    handle TEXT NOT NULL UNIQUE,
    display_name TEXT NOT NULL,
    role TEXT NOT NULL CHECK(role IN ('student', 'custodian_admin')),
    squad TEXT NOT NULL,
    coins INTEGER NOT NULL DEFAULT 0 CHECK(coins >= 0),
    streak_days INTEGER NOT NULL DEFAULT 1 CHECK(streak_days >= 0),
    last_checkin_date TEXT,
    rank_title TEXT NOT NULL DEFAULT 'Rookie Scout',
    verified_returns INTEGER NOT NULL DEFAULT 0,
    reports_count INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS items (
    id TEXT PRIMARY KEY,
    reporter_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    item_type TEXT NOT NULL CHECK(item_type IN ('lost', 'found')),
    title TEXT NOT NULL,
    description TEXT NOT NULL,
    zone_id TEXT NOT NULL REFERENCES campus_zones(id),
    event_timestamp TEXT NOT NULL,
    image_b64 TEXT,
    category TEXT NOT NULL,
    brand TEXT NOT NULL DEFAULT '',
    primary_color TEXT NOT NULL DEFAULT '',
    secondary_color TEXT NOT NULL DEFAULT '',
    ocr_text TEXT NOT NULL DEFAULT '',
    condition TEXT NOT NULL DEFAULT 'Good',
    public_traits_json TEXT NOT NULL DEFAULT '[]',
    hidden_traits_json TEXT NOT NULL DEFAULT '[]',
    has_sensitive_pii INTEGER NOT NULL DEFAULT 0 CHECK(has_sensitive_pii IN (0, 1)),
    embedding_json TEXT NOT NULL DEFAULT '[]',
    bounty_coins INTEGER NOT NULL DEFAULT 0 CHECK(bounty_coins >= 0),
    bounty_tag TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'OPEN' CHECK(status IN ('OPEN', 'MATCHED', 'VERIFIED_READY_FOR_PICKUP', 'RECOVERED', 'LOCKED_REVIEW')),
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS match_candidates (
    id TEXT PRIMARY KEY,
    lost_item_id TEXT NOT NULL REFERENCES items(id) ON DELETE CASCADE,
    found_item_id TEXT NOT NULL REFERENCES items(id) ON DELETE CASCADE,
    semantic_score REAL NOT NULL,
    spatial_score REAL NOT NULL,
    temporal_score REAL NOT NULL,
    hybrid_score REAL NOT NULL,
    status TEXT NOT NULL DEFAULT 'PENDING_VERIFICATION' CHECK(status IN ('PENDING_VERIFICATION', 'INTERROGATING', 'APPROVED', 'LOCKED', 'COMPLETED')),
    created_at TEXT NOT NULL,
    UNIQUE(lost_item_id, found_item_id)
);

CREATE TABLE IF NOT EXISTS interrogation_sessions (
    id TEXT PRIMARY KEY,
    match_id TEXT NOT NULL REFERENCES match_candidates(id) ON DELETE CASCADE,
    claimant_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    attempts INTEGER NOT NULL DEFAULT 0,
    confidence_score REAL NOT NULL DEFAULT 0.0,
    status TEXT NOT NULL DEFAULT 'ACTIVE' CHECK(status IN ('ACTIVE', 'APPROVED', 'LOCKED')),
    messages_json TEXT NOT NULL DEFAULT '[]',
    asked_traits_json TEXT NOT NULL DEFAULT '[]',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS recoveries (
    id TEXT PRIMARY KEY,
    match_id TEXT NOT NULL UNIQUE REFERENCES match_candidates(id) ON DELETE CASCADE,
    handover_pin TEXT NOT NULL,
    custodian_desk TEXT NOT NULL,
    locker_code TEXT NOT NULL,
    mystery_perk_code TEXT NOT NULL,
    mystery_perk_title TEXT NOT NULL,
    mystery_revealed INTEGER NOT NULL DEFAULT 0 CHECK(mystery_revealed IN (0, 1)),
    verified_by_admin TEXT REFERENCES users(id),
    created_at TEXT NOT NULL,
    completed_at TEXT
);

CREATE TABLE IF NOT EXISTS rewards_catalog (
    id TEXT PRIMARY KEY,
    partner_name TEXT NOT NULL,
    title TEXT NOT NULL,
    description TEXT NOT NULL,
    coin_cost INTEGER NOT NULL CHECK(coin_cost > 0),
    promo_prefix TEXT NOT NULL,
    badge_color TEXT NOT NULL,
    stock INTEGER NOT NULL DEFAULT 100 CHECK(stock >= 0)
);

CREATE TABLE IF NOT EXISTS redeemed_vouchers (
    id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    reward_id TEXT NOT NULL REFERENCES rewards_catalog(id) ON DELETE CASCADE,
    voucher_code TEXT NOT NULL UNIQUE,
    redeemed_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS agent_logs (
    id TEXT PRIMARY KEY,
    agent_name TEXT NOT NULL,
    item_id TEXT REFERENCES items(id) ON DELETE SET NULL,
    match_id TEXT REFERENCES match_candidates(id) ON DELETE SET NULL,
    status TEXT NOT NULL,
    summary TEXT NOT NULL,
    payload_json TEXT NOT NULL DEFAULT '{}',
    latency_ms INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_items_type_status ON items(item_type, status);
CREATE INDEX IF NOT EXISTS idx_items_zone ON items(zone_id);
CREATE INDEX IF NOT EXISTS idx_matches_status_score ON match_candidates(status, hybrid_score DESC);
CREATE INDEX IF NOT EXISTS idx_agent_logs_created ON agent_logs(created_at DESC);
CREATE INDEX IF NOT EXISTS idx_redeemed_vouchers_user ON redeemed_vouchers(user_id);
CREATE INDEX IF NOT EXISTS idx_users_coins ON users(coins DESC);
"""


def utc_now_iso() -> str:
    """Return the current UTC timestamp in ISO-8601 format."""
    return datetime.now(timezone.utc).isoformat()


def get_db_path() -> str:
    """Resolve the active SQLite database path, using temp storage on read-only serverless hosts.

    Uses ``DB_PATH`` if explicitly configured. Otherwise routes to the OS temp directory
    (e.g., ``/tmp/lost_and_found.db``) when running on Vercel/Lambda or when ``BASE_DIR``
    is read-only.

    Returns:
        Filesystem path to the SQLite database file.
    """
    configured = os.getenv("DB_PATH", "").strip()
    if configured:
        return configured
    is_serverless = bool(
        os.environ.get("VERCEL")
        or os.environ.get("VERCEL_ENV")
        or os.environ.get("AWS_LAMBDA_FUNCTION_NAME")
    )
    if is_serverless or not os.access(BASE_DIR, os.W_OK):
        return str(Path(tempfile.gettempdir()) / DEFAULT_DB_PATH)
    return str(BASE_DIR / DEFAULT_DB_PATH)


def get_upload_dir() -> Path:
    """Return a guaranteed writable directory for temporary image uploads.

    Returns:
        Path to ``/tmp/uploads`` (on serverless/read-only hosts) or ``BASE_DIR / 'uploads'``.
    """
    is_serverless = bool(
        os.environ.get("VERCEL")
        or os.environ.get("VERCEL_ENV")
        or os.environ.get("AWS_LAMBDA_FUNCTION_NAME")
    )
    target = (
        Path(tempfile.gettempdir()) / "uploads"
        if (is_serverless or not os.access(BASE_DIR, os.W_OK))
        else BASE_DIR / "uploads"
    )
    target.mkdir(parents=True, exist_ok=True)
    return target


def compute_rank_title(coins: int) -> str:
    """Map Detective Coin balance to contributor rank title.

    Args:
        coins: Current Detective Coin balance.

    Returns:
        Rank title string.
    """
    if coins >= RANK_SHERLOCK_COINS:
        return "Campus Sherlock"
    if coins >= RANK_LEAD_COINS:
        return "Lead Detective"
    if coins >= RANK_FIELD_COINS:
        return "Field Agent"
    return "Rookie Scout"


def compute_streak_multiplier(streak_days: int) -> float:
    """Compute linear streak multiplier from Day 1 (1.0x) to Day 7+ (2.0x).

    Args:
        streak_days: Consecutive active days.

    Returns:
        Multiplier rounded to two decimal places.
    """
    clamped = max(1, min(streak_days, MAX_STREAK_DAYS))
    return round(1.0 + ((clamped - 1) / float(MAX_STREAK_DAYS - 1)), 2)


def get_connection(db_path: str | None = None) -> sqlite3.Connection:
    """Open a SQLite connection configured with foreign keys and WAL (with DELETE fallback).

    Args:
        db_path: Optional override path for the SQLite database.

    Returns:
        Configured ``sqlite3.Connection`` instance.
    """
    target_path = db_path or get_db_path()
    if target_path != ":memory:":
        Path(target_path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(target_path, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    try:
        conn.execute("PRAGMA journal_mode = WAL;")
    except sqlite3.OperationalError:
        conn.execute("PRAGMA journal_mode = DELETE;")
    return conn


@contextmanager
def db_session(db_path: str | None = None) -> Iterator[sqlite3.Connection]:
    """Yield a transactional SQLite connection, committing on exit or rolling back on error.

    Args:
        db_path: Optional override path for the SQLite database.

    Yields:
        Active ``sqlite3.Connection``.
    """
    conn = get_connection(db_path)
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


@lru_cache(maxsize=8)
def get_cached_zones(db_path: str) -> tuple[dict[str, Any], ...]:
    """Return cached campus zones for the given database path.

    Args:
        db_path: Resolved SQLite database path used as cache key.

    Returns:
        Immutable tuple of campus zone dictionaries sorted by name.
    """
    with db_session(db_path) as conn:
        rows = conn.execute("SELECT * FROM campus_zones ORDER BY name").fetchall()
        return tuple(dict(r) for r in rows)


@lru_cache(maxsize=8)
def get_cached_rewards_catalog(db_path: str) -> tuple[dict[str, Any], ...]:
    """Return cached partner rewards catalog for the given database path.

    Args:
        db_path: Resolved SQLite database path used as cache key.

    Returns:
        Immutable tuple of reward catalog dictionaries ordered by coin cost.
    """
    with db_session(db_path) as conn:
        rows = conn.execute("SELECT * FROM rewards_catalog ORDER BY coin_cost ASC").fetchall()
        return tuple(dict(r) for r in rows)


def clear_static_caches() -> None:
    """Invalidate in-memory caches for campus zones and rewards catalog."""
    get_cached_zones.cache_clear()
    get_cached_rewards_catalog.cache_clear()


def init_db(db_path: str | None = None) -> None:
    """Create schema tables, indexes, and idempotent seed rows.

    Args:
        db_path: Optional override path for the SQLite database.
    """
    with db_session(db_path) as conn:
        conn.executescript(SCHEMA_SQL)

        for zone in CAMPUS_ZONES_SEED:
            conn.execute(
                """
                INSERT OR IGNORE INTO campus_zones (id, name, lat, lon, custodian_desk, locker_prefix)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    zone["id"],
                    zone["name"],
                    zone["lat"],
                    zone["lon"],
                    zone["custodian_desk"],
                    zone["locker_prefix"],
                ),
            )

        for reward in REWARDS_CATALOG_SEED:
            conn.execute(
                """
                INSERT OR IGNORE INTO rewards_catalog
                (id, partner_name, title, description, coin_cost, promo_prefix, badge_color, stock)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    reward["id"],
                    reward["partner_name"],
                    reward["title"],
                    reward["description"],
                    reward["coin_cost"],
                    reward["promo_prefix"],
                    reward["badge_color"],
                    reward["stock"],
                ),
            )

        now_iso = utc_now_iso()
        for user in DEFAULT_USERS_SEED:
            conn.execute(
                """
                INSERT OR IGNORE INTO users
                (id, handle, display_name, role, squad, coins, streak_days, rank_title, verified_returns, reports_count, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    user["id"],
                    user["handle"],
                    user["display_name"],
                    user["role"],
                    user["squad"],
                    user["coins"],
                    user["streak_days"],
                    user["rank_title"],
                    user["verified_returns"],
                    user["reports_count"],
                    now_iso,
                ),
            )

    clear_static_caches()


def log_agent_trace(
    conn: sqlite3.Connection,
    agent_name: str,
    status: str,
    summary: str,
    payload: dict[str, Any] | None = None,
    item_id: str | None = None,
    match_id: str | None = None,
    latency_ms: int = 0,
) -> str:
    """Persist an AI pipeline trace event into ``agent_logs``.

    Args:
        conn: Open SQLite connection.
        agent_name: Identifier of the agent emitting the trace.
        status: Execution status label (e.g., ``GEMINI_LIVE``, ``OFFLINE_FALLBACK``).
        summary: Human-readable summary of the event.
        payload: Optional structured metadata dictionary.
        item_id: Optional associated item ID.
        match_id: Optional associated match ID.
        latency_ms: Execution latency in milliseconds.

    Returns:
        Generated log record ID.
    """
    log_id = f"log_{uuid.uuid4().hex[:12]}"
    conn.execute(
        """
        INSERT INTO agent_logs
        (id, agent_name, item_id, match_id, status, summary, payload_json, latency_ms, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            log_id,
            agent_name,
            item_id,
            match_id,
            status,
            summary,
            json.dumps(payload or {}),
            int(latency_ms),
            utc_now_iso(),
        ),
    )
    return log_id

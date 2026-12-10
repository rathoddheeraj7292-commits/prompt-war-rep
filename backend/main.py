"""FastAPI application: REST endpoints, RBAC, security headers, caching, and gamification."""

from __future__ import annotations

import io
import json
import os
import secrets
import threading
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from dotenv import load_dotenv
from fastapi import FastAPI, Header, HTTPException, Query, Request, Response, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse, HTMLResponse
from fastapi.staticfiles import StaticFiles
from PIL import Image, ImageDraw

from backend.agents import (
    build_embedding_text,
    generate_detective_opening_question,
    generate_embedding,
    run_coordinator_agent,
    run_detective_evaluation,
    run_intake_agent,
    run_matchmaker_agent,
)
from backend.database import (
    clear_static_caches,
    compute_rank_title,
    compute_streak_multiplier,
    db_session,
    get_cached_rewards_catalog,
    get_cached_zones,
    get_db_path,
    init_db,
    log_agent_trace,
    utc_now_iso,
)
from backend.schemas import (
    AdminResolveLockedRequest,
    AdminVerifyPinRequest,
    InterrogationAnswerRequest,
    InterrogationStartRequest,
    ItemCreateJSON,
    RedeemRewardRequest,
)
from backend.security import (
    decode_base64_image_data,
    fetch_user_or_401,
    is_valid_admin_session,
    rate_limiter,
    sanitize_item_for_viewer,
    validate_and_compress_image,
    verify_custodian_admin,
)

load_dotenv()

STATIC_DIR = Path(__file__).resolve().parent.parent / "static"
FOUND_REPORT_BASE_COINS = 50
DAILY_CHECKIN_BASE_COINS = 15
DEFAULT_USER_ID = "student_aria"
GZIP_MIN_BYTES = 500

RATE_LIMIT_INTAKE = (20, 60)
RATE_LIMIT_VERIFY_START = (10, 60)
RATE_LIMIT_VERIFY_ANSWER = (5, 60)
RATE_LIMIT_CHECKIN = (5, 60)
RATE_LIMIT_REDEEM = (10, 60)


_ready_db_paths: set[str] = set()
_db_init_lock = threading.Lock()


def _ensure_db_ready() -> None:
    """Ensure SQLite schema and auto-seeded demo items exist on serverless cold starts."""
    db_path = get_db_path()
    if db_path in _ready_db_paths and (db_path == ":memory:" or Path(db_path).exists()):
        return
    with _db_init_lock:
        if db_path in _ready_db_paths and (db_path == ":memory:" or Path(db_path).exists()):
            return
        init_db(db_path)
        with db_session(db_path) as conn:
            item_count = conn.execute("SELECT COUNT(*) FROM items").fetchone()[0]
        if item_count == 0:
            seed_realistic_scenarios()
        _ready_db_paths.add(db_path)


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
    """Initialize SQLite schema, seed reference data, and auto-seed sample items if empty."""
    _ensure_db_ready()
    yield


app = FastAPI(
    title="University Lost & Found API",
    version="1.1.0",
    lifespan=lifespan,
)

app.add_middleware(GZipMiddleware, minimum_size=GZIP_MIN_BYTES)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.middleware("http")
async def add_security_and_cache_headers(request: Request, call_next) -> Response:
    """Attach HTTP security headers, Cache-Control directives, and cold-start DB guard."""
    if request.url.path.startswith("/api/") and request.url.path != "/api/health":
        _ensure_db_ready()
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    if request.url.path.startswith("/static/"):
        response.headers.setdefault("Cache-Control", "public, max-age=60")
    elif request.url.path.startswith("/api/"):
        response.headers.setdefault("Cache-Control", "no-store")
    return response


if STATIC_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


def _render_synthetic_photo(
    label: str,
    bg: tuple[int, int, int],
    accent: tuple[int, int, int],
) -> str:
    """Create a compressed synthetic sample thumbnail (<15 KB) for demo seeding."""
    img = Image.new("RGB", (480, 320), bg)
    draw = ImageDraw.Draw(img)
    draw.rounded_rectangle([32, 32, 448, 288], radius=20, outline=accent, width=4)
    draw.ellipse([175, 80, 305, 210], fill=accent)
    draw.text((120, 235), label[:28], fill=(248, 249, 250))
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=75)
    data_uri, _ = validate_and_compress_image(buf.getvalue())
    return data_uri


@app.get("/", response_class=HTMLResponse)
def serve_root() -> Response:
    """Serve the single-page web application."""
    index_path = STATIC_DIR / "index.html"
    if index_path.exists():
        return FileResponse(str(index_path))
    return HTMLResponse(
        "<html><body><h1>University Lost &amp; Found</h1><p>Static UI pending.</p></body></html>"
    )


@app.get("/api/health")
def health_check() -> dict[str, str]:
    """Return service health and active AI operating mode."""
    ai_mode = "gemini_live" if os.getenv("GEMINI_API_KEY", "").strip() else "offline_fallback"
    return {"status": "ok", "ai_mode": ai_mode}


@app.get("/api/bootstrap")
def bootstrap_state(
    user_id: str | None = Query(default=None),
    x_user_id: str | None = Header(default=None, alias="X-User-Id"),
    x_admin_token: str | None = Header(default=None, alias="X-Admin-Token"),
) -> dict[str, Any]:
    """Hydrate dashboard state with sanitized items, matches, logs, perks, and leaderboards.

    Args:
        user_id: Optional query override for user persona.
        x_user_id: Optional header user identifier.
        x_admin_token: Optional Custodian Admin token for privileged views.

    Returns:
        Complete sanitized workspace payload for the active user.
    """
    effective_user_id = x_user_id or user_id or DEFAULT_USER_ID
    _ensure_db_ready()
    db_path = get_db_path()
    with db_session(db_path) as conn:
        active_user_row = fetch_user_or_401(conn, effective_user_id)
        active_user = dict(active_user_row)
        active_user["streak_multiplier"] = compute_streak_multiplier(active_user["streak_days"])
        admin_verified = is_valid_admin_session(active_user["role"], x_admin_token)

        verified_rows = conn.execute(
            """
            SELECT m.id AS match_id, m.lost_item_id, m.found_item_id
            FROM match_candidates m
            LEFT JOIN interrogation_sessions s ON s.match_id = m.id
            WHERE m.status IN ('APPROVED', 'COMPLETED')
              AND (s.claimant_id = ? OR EXISTS (
                    SELECT 1 FROM items i WHERE i.id = m.lost_item_id AND i.reporter_id = ?
              ))
            """,
            (effective_user_id, effective_user_id),
        ).fetchall()
        verified_item_ids: set[str] = set()
        verified_match_ids: set[str] = set()
        for row in verified_rows:
            verified_match_ids.add(row["match_id"])
            verified_item_ids.add(row["lost_item_id"])
            verified_item_ids.add(row["found_item_id"])

        users = [
            {
                **dict(u),
                "streak_multiplier": compute_streak_multiplier(u["streak_days"]),
            }
            for u in conn.execute(
                """
                SELECT id, handle, display_name, role, squad, coins, streak_days,
                       last_checkin_date, rank_title, verified_returns, reports_count
                FROM users
                ORDER BY role DESC, coins DESC
                """
            ).fetchall()
        ]

        zones = list(get_cached_zones(db_path))
        if not zones:
            zones = [dict(z) for z in conn.execute("SELECT * FROM campus_zones ORDER BY name").fetchall()]

        raw_items = conn.execute(
            """
            SELECT i.*, z.name AS zone_name, u.display_name AS reporter_name, u.squad AS reporter_squad
            FROM items i
            JOIN campus_zones z ON z.id = i.zone_id
            JOIN users u ON u.id = i.reporter_id
            ORDER BY i.bounty_coins DESC, i.created_at DESC
            """
        ).fetchall()
        items = [
            sanitize_item_for_viewer(
                row,
                viewer_id=effective_user_id,
                viewer_role=active_user["role"],
                verified_item_ids=verified_item_ids,
                admin_token_verified=admin_verified,
            )
            for row in raw_items
        ]

        match_rows = conn.execute(
            """
            SELECT m.*,
                   l.title AS lost_title, l.reporter_id AS lost_reporter_id, l.bounty_coins, l.bounty_tag,
                   lz.name AS lost_zone_name,
                   f.title AS found_title, f.reporter_id AS found_reporter_id,
                   fz.name AS found_zone_name,
                   r.id AS recovery_id, r.handover_pin, r.custodian_desk, r.locker_code,
                   r.mystery_perk_code, r.mystery_perk_title, r.mystery_revealed, r.completed_at
            FROM match_candidates m
            JOIN items l ON l.id = m.lost_item_id
            JOIN items f ON f.id = m.found_item_id
            JOIN campus_zones lz ON lz.id = l.zone_id
            JOIN campus_zones fz ON fz.id = f.zone_id
            LEFT JOIN recoveries r ON r.match_id = m.id
            ORDER BY m.hybrid_score DESC, m.created_at DESC
            """
        ).fetchall()

        matches: list[dict[str, Any]] = []
        for row in match_rows:
            md = dict(row)
            can_see_pin = (
                admin_verified
                or effective_user_id == md["lost_reporter_id"]
                or md["id"] in verified_match_ids
            )
            if not can_see_pin:
                md.pop("handover_pin", None)
                md.pop("mystery_perk_code", None)
            matches.append(md)

        agent_logs: list[dict[str, Any]] = []
        for log in conn.execute("SELECT * FROM agent_logs ORDER BY created_at DESC LIMIT 40").fetchall():
            ld = dict(log)
            ld["payload"] = json.loads(ld.pop("payload_json", "{}") or "{}")
            agent_logs.append(ld)

        rewards_catalog = list(get_cached_rewards_catalog(db_path))
        if not rewards_catalog:
            rewards_catalog = [
                dict(r) for r in conn.execute("SELECT * FROM rewards_catalog ORDER BY coin_cost ASC").fetchall()
            ]

        redeemed_vouchers = [
            dict(v)
            for v in conn.execute(
                """
                SELECT rv.*, rc.partner_name, rc.title AS reward_title, rc.badge_color
                FROM redeemed_vouchers rv
                JOIN rewards_catalog rc ON rc.id = rv.reward_id
                WHERE rv.user_id = ?
                ORDER BY rv.redeemed_at DESC
                """,
                (effective_user_id,),
            ).fetchall()
        ]

        leaderboard_users = [
            dict(u)
            for u in conn.execute(
                """
                SELECT id, handle, display_name, squad, coins, streak_days, rank_title, verified_returns
                FROM users
                WHERE role = 'student'
                ORDER BY coins DESC, verified_returns DESC
                """
            ).fetchall()
        ]

        squad_leaderboard = [
            dict(s)
            for s in conn.execute(
                """
                SELECT squad,
                       SUM(coins) AS total_coins,
                       SUM(verified_returns) AS total_returns,
                       COUNT(*) AS members_count
                FROM users
                WHERE role = 'student'
                GROUP BY squad
                ORDER BY total_coins DESC, total_returns DESC
                """
            ).fetchall()
        ]

        return {
            "active_user": active_user,
            "users": users,
            "zones": zones,
            "items": items,
            "matches": matches,
            "agent_logs": agent_logs,
            "rewards_catalog": rewards_catalog,
            "redeemed_vouchers": redeemed_vouchers,
            "leaderboard_users": leaderboard_users,
            "squad_leaderboard": squad_leaderboard,
        }


@app.post("/api/items", status_code=status.HTTP_201_CREATED)
def create_item(
    payload: ItemCreateJSON,
    x_user_id: str | None = Header(default=None, alias="X-User-Id"),
) -> dict[str, Any]:
    """Submit a Lost or Found item, compress image, run Intake + Matchmaker, and credit Finder coins.

    Args:
        payload: Validated item creation payload.
        x_user_id: Authenticated user ID header.

    Returns:
        Created sanitized item, candidate matches, coins awarded, and updated user state.
    """
    effective_user_id = x_user_id or DEFAULT_USER_ID
    rate_limiter.enforce(f"intake:{effective_user_id}", *RATE_LIMIT_INTAKE)

    raw_image_bytes = decode_base64_image_data(payload.image_base64) if payload.image_base64 else None
    event_ts = payload.event_timestamp or utc_now_iso()

    compressed_uri: str | None = None
    compressed_bytes: bytes | None = None
    if raw_image_bytes is not None:
        compressed_uri, compressed_bytes = validate_and_compress_image(raw_image_bytes)

    with db_session() as conn:
        user = fetch_user_or_401(conn, effective_user_id)
        zone = conn.execute("SELECT * FROM campus_zones WHERE id = ?", (payload.zone_id,)).fetchone()
        if zone is None:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Invalid campus zone '{payload.zone_id}'.",
            )

        bounty_coins = payload.bounty_coins if payload.item_type == "lost" else 0
        bounty_tag = payload.bounty_tag.strip() if payload.item_type == "lost" else ""
        if bounty_coins > 0:
            if int(user["coins"]) < bounty_coins:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"Insufficient Detective Coins ({user['coins']}) for +{bounty_coins} bounty.",
                )
            conn.execute("UPDATE users SET coins = coins - ? WHERE id = ?", (bounty_coins, effective_user_id))

        item_id = f"item_{uuid.uuid4().hex[:10]}"
        conn.execute(
            """
            INSERT INTO items
            (id, reporter_id, item_type, title, description, zone_id, event_timestamp, image_b64,
             category, bounty_coins, bounty_tag, status, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'Pending', ?, ?, 'OPEN', ?)
            """,
            (
                item_id,
                effective_user_id,
                payload.item_type,
                payload.title.strip(),
                payload.description.strip(),
                payload.zone_id,
                event_ts,
                compressed_uri,
                bounty_coins,
                bounty_tag,
                utc_now_iso(),
            ),
        )

        intake = run_intake_agent(
            conn=conn,
            item_id=item_id,
            title=payload.title.strip(),
            description=payload.description.strip(),
            zone_name=zone["name"],
            event_timestamp=event_ts,
            image_bytes=compressed_bytes,
            hidden_clue=payload.hidden_clue,
        )

        item_snapshot = {
            "title": payload.title.strip(),
            "category": intake.category,
            "brand": intake.brand,
            "primary_color": intake.primary_color,
            "secondary_color": intake.secondary_color,
            "description": payload.description.strip(),
            "public_traits_json": json.dumps(intake.public_traits),
        }
        embedding_vec, _ = generate_embedding(build_embedding_text(item_snapshot), conn=conn, item_id=item_id)

        conn.execute(
            """
            UPDATE items
            SET category = ?, brand = ?, primary_color = ?, secondary_color = ?,
                ocr_text = ?, condition = ?, public_traits_json = ?, hidden_traits_json = ?,
                has_sensitive_pii = ?, embedding_json = ?
            WHERE id = ?
            """,
            (
                intake.category,
                intake.brand,
                intake.primary_color,
                intake.secondary_color,
                intake.ocr_text,
                intake.condition,
                json.dumps(intake.public_traits),
                json.dumps(intake.hidden_traits),
                int(intake.has_sensitive_pii),
                json.dumps(embedding_vec),
                item_id,
            ),
        )

        matches = run_matchmaker_agent(conn, item_id)

        coins_awarded = 0
        if payload.item_type == "found":
            multiplier = compute_streak_multiplier(int(user["streak_days"]))
            coins_awarded = int(round(FOUND_REPORT_BASE_COINS * multiplier))
            new_coins = int(user["coins"]) + coins_awarded
            new_rank = compute_rank_title(new_coins)
            conn.execute(
                "UPDATE users SET coins = ?, rank_title = ?, reports_count = reports_count + 1 WHERE id = ?",
                (new_coins, new_rank, effective_user_id),
            )
        else:
            conn.execute("UPDATE users SET reports_count = reports_count + 1 WHERE id = ?", (effective_user_id,))

        updated_user = dict(conn.execute("SELECT * FROM users WHERE id = ?", (effective_user_id,)).fetchone())
        updated_user["streak_multiplier"] = compute_streak_multiplier(updated_user["streak_days"])

        stored_item = conn.execute(
            """
            SELECT i.*, z.name AS zone_name, u.display_name AS reporter_name
            FROM items i
            JOIN campus_zones z ON z.id = i.zone_id
            JOIN users u ON u.id = i.reporter_id
            WHERE i.id = ?
            """,
            (item_id,),
        ).fetchone()

        return {
            "item": sanitize_item_for_viewer(
                stored_item,
                viewer_id=effective_user_id,
                viewer_role=updated_user["role"],
            ),
            "matches": matches,
            "coins_awarded": coins_awarded,
            "user": updated_user,
        }


@app.post("/api/interrogations/start")
def start_interrogation(
    body: InterrogationStartRequest,
    x_user_id: str | None = Header(default=None, alias="X-User-Id"),
) -> dict[str, Any]:
    """Initiate or resume an ownership verification session for a match candidate.

    Args:
        body: Request payload containing ``match_id``.
        x_user_id: Authenticated claimant user ID.

    Returns:
        Active verification session payload.
    """
    effective_user_id = x_user_id or DEFAULT_USER_ID
    rate_limiter.enforce(f"detective_start:{effective_user_id}", *RATE_LIMIT_VERIFY_START)

    with db_session() as conn:
        fetch_user_or_401(conn, effective_user_id)
        match_row = conn.execute(
            """
            SELECT m.*, f.title AS found_title, f.category AS found_category,
                   f.reporter_id AS found_reporter_id, f.hidden_traits_json, f.status AS found_status
            FROM match_candidates m
            JOIN items f ON f.id = m.found_item_id
            WHERE m.id = ?
            """,
            (body.match_id,),
        ).fetchone()
        if match_row is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Match candidate not found.")
        if match_row["status"] in ("COMPLETED", "APPROVED") or match_row["found_status"] == "RECOVERED":
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="This match has already been verified or recovered.",
            )
        if match_row["status"] == "LOCKED":
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Claim is locked for Custodian Desk review.",
            )
        if effective_user_id == match_row["found_reporter_id"]:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Finder cannot verify ownership of their own found item.",
            )

        existing = conn.execute(
            "SELECT * FROM interrogation_sessions WHERE match_id = ? AND claimant_id = ? AND status = 'ACTIVE'",
            (body.match_id, effective_user_id),
        ).fetchone()
        if existing is not None:
            sess = dict(existing)
            sess["messages"] = json.loads(sess.pop("messages_json", "[]"))
            return {"session": sess}

        hidden_traits = json.loads(match_row["hidden_traits_json"] or "[]")
        opening_q = generate_detective_opening_question(
            item_title=match_row["found_title"],
            category=match_row["found_category"],
            hidden_traits=hidden_traits,
        )
        messages = [{"role": "verifier", "text": opening_q, "timestamp": utc_now_iso()}]
        session_id = f"sess_{uuid.uuid4().hex[:10]}"
        conn.execute(
            """
            INSERT INTO interrogation_sessions
            (id, match_id, claimant_id, attempts, confidence_score, status, messages_json, asked_traits_json, created_at)
            VALUES (?, ?, ?, 0, 0.0, 'ACTIVE', ?, '[]', ?)
            """,
            (session_id, body.match_id, effective_user_id, json.dumps(messages), utc_now_iso()),
        )
        conn.execute("UPDATE match_candidates SET status = 'INTERROGATING' WHERE id = ?", (body.match_id,))

        return {
            "session": {
                "id": session_id,
                "match_id": body.match_id,
                "claimant_id": effective_user_id,
                "attempts": 0,
                "confidence_score": 0.0,
                "status": "ACTIVE",
                "messages": messages,
            }
        }


@app.post("/api/interrogations/{session_id}/answer")
def submit_interrogation_answer(
    session_id: str,
    body: InterrogationAnswerRequest,
    x_user_id: str | None = Header(default=None, alias="X-User-Id"),
) -> dict[str, Any]:
    """Evaluate a claimant's verification answer under rate limiting.

    Args:
        session_id: Active verification session ID.
        body: Answer text payload.
        x_user_id: Authenticated claimant user ID.

    Returns:
        Updated session state and optional recovery handover details on approval.
    """
    effective_user_id = x_user_id or DEFAULT_USER_ID
    rate_limiter.enforce(f"detective_answer:{effective_user_id}", *RATE_LIMIT_VERIFY_ANSWER)

    with db_session() as conn:
        fetch_user_or_401(conn, effective_user_id)
        sess = conn.execute("SELECT * FROM interrogation_sessions WHERE id = ?", (session_id,)).fetchone()
        if sess is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Verification session not found.")
        if sess["claimant_id"] != effective_user_id:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Not your verification session.")
        if sess["status"] != "ACTIVE":
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Verification session is already {sess['status']}.",
            )

        match_row = conn.execute(
            """
            SELECT m.*, f.title AS found_title, f.hidden_traits_json, l.id AS lost_id, f.id AS found_id
            FROM match_candidates m
            JOIN items f ON f.id = m.found_item_id
            JOIN items l ON l.id = m.lost_item_id
            WHERE m.id = ?
            """,
            (sess["match_id"],),
        ).fetchone()
        if match_row is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Associated match not found.")

        hidden_traits = json.loads(match_row["hidden_traits_json"] or "[]")
        attempt_num = int(sess["attempts"]) + 1
        messages = json.loads(sess["messages_json"] or "[]")
        messages.append({"role": "claimant", "text": body.answer.strip(), "timestamp": utc_now_iso()})

        evaluation = run_detective_evaluation(
            conn=conn,
            match_id=sess["match_id"],
            session_id=session_id,
            claimant_answer=body.answer.strip(),
            hidden_traits=hidden_traits,
            attempt_number=attempt_num,
            item_title=match_row["found_title"],
        )

        messages.append({"role": "verifier", "text": evaluation["reply_message"], "timestamp": utc_now_iso()})
        new_status = "ACTIVE"
        recovery_payload = None

        if evaluation["decision"] == "APPROVED":
            new_status = "APPROVED"
            recovery_payload = run_coordinator_agent(conn, sess["match_id"])
        elif evaluation["decision"] == "LOCKED":
            new_status = "LOCKED"
            conn.execute("UPDATE match_candidates SET status = 'LOCKED' WHERE id = ?", (sess["match_id"],))
            conn.execute(
                "UPDATE items SET status = 'LOCKED_REVIEW' WHERE id IN (?, ?)",
                (match_row["lost_id"], match_row["found_id"]),
            )

        conn.execute(
            """
            UPDATE interrogation_sessions
            SET attempts = ?, confidence_score = ?, status = ?, messages_json = ?
            WHERE id = ?
            """,
            (
                attempt_num,
                evaluation["confidence_score"],
                new_status,
                json.dumps(messages),
                session_id,
            ),
        )

        return {
            "session": {
                "id": session_id,
                "match_id": sess["match_id"],
                "attempts": attempt_num,
                "confidence_score": evaluation["confidence_score"],
                "status": new_status,
                "decision": evaluation["decision"],
                "messages": messages,
            },
            "recovery": recovery_payload,
        }


@app.post("/api/recoveries/{recovery_id}/reveal")
def reveal_mystery_perk(
    recovery_id: str,
    x_user_id: str | None = Header(default=None, alias="X-User-Id"),
    x_admin_token: str | None = Header(default=None, alias="X-Admin-Token"),
) -> dict[str, Any]:
    """Unlock the partner reward code associated with a verified recovery.

    Args:
        recovery_id: Recovery record identifier.
        x_user_id: Authenticated owner, finder, or custodian user ID.
        x_admin_token: Optional Custodian Admin security token.

    Returns:
        Revealed partner reward code and title.
    """
    effective_user_id = x_user_id or DEFAULT_USER_ID
    with db_session() as conn:
        user = fetch_user_or_401(conn, effective_user_id)
        rec = conn.execute(
            """
            SELECT r.*, l.reporter_id AS lost_owner_id, f.reporter_id AS finder_id
            FROM recoveries r
            JOIN match_candidates m ON m.id = r.match_id
            JOIN items l ON l.id = m.lost_item_id
            JOIN items f ON f.id = m.found_item_id
            WHERE r.id = ?
            """,
            (recovery_id,),
        ).fetchone()
        if rec is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Recovery record not found.")
        admin_ok = is_valid_admin_session(user["role"], x_admin_token)
        if not admin_ok and effective_user_id not in (rec["lost_owner_id"], rec["finder_id"]):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Not authorized to reveal this perk.")

        conn.execute("UPDATE recoveries SET mystery_revealed = 1 WHERE id = ?", (recovery_id,))
        return {
            "recovery_id": recovery_id,
            "mystery_perk_code": rec["mystery_perk_code"],
            "mystery_perk_title": rec["mystery_perk_title"],
            "mystery_revealed": True,
        }


@app.post("/api/rewards/checkin")
def daily_radar_checkin(
    x_user_id: str | None = Header(default=None, alias="X-User-Id"),
) -> dict[str, Any]:
    """Claim once-daily check-in coins and increment consecutive streak.

    Args:
        x_user_id: Authenticated student user ID.

    Returns:
        Coins earned, total balance, streak count, multiplier, and rank.
    """
    effective_user_id = x_user_id or DEFAULT_USER_ID
    rate_limiter.enforce(f"checkin:{effective_user_id}", *RATE_LIMIT_CHECKIN)

    today_str = datetime.now(timezone.utc).date().isoformat()
    with db_session() as conn:
        user = fetch_user_or_401(conn, effective_user_id)
        if user["last_checkin_date"] == today_str:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Daily check-in already claimed today.",
            )

        yesterday_str = (datetime.now(timezone.utc).date() - timedelta(days=1)).isoformat()
        if user["last_checkin_date"] == yesterday_str or user["last_checkin_date"] is None:
            new_streak = int(user["streak_days"]) + (1 if user["last_checkin_date"] == yesterday_str else 0)
        else:
            new_streak = 1

        multiplier = compute_streak_multiplier(new_streak)
        coins_earned = int(round(DAILY_CHECKIN_BASE_COINS * multiplier))
        new_coins = int(user["coins"]) + coins_earned
        new_rank = compute_rank_title(new_coins)

        conn.execute(
            """
            UPDATE users
            SET coins = ?, streak_days = ?, last_checkin_date = ?, rank_title = ?
            WHERE id = ?
            """,
            (new_coins, new_streak, today_str, new_rank, effective_user_id),
        )
        return {
            "coins_earned": coins_earned,
            "coins": new_coins,
            "streak_days": new_streak,
            "streak_multiplier": multiplier,
            "rank_title": new_rank,
        }


@app.post("/api/rewards/redeem")
def redeem_partner_reward(
    body: RedeemRewardRequest,
    x_user_id: str | None = Header(default=None, alias="X-User-Id"),
) -> dict[str, Any]:
    """Redeem a partner perk atomically and issue a unique promo voucher code.

    Args:
        body: Request containing ``reward_id``.
        x_user_id: Authenticated user ID.

    Returns:
        Issued voucher details, remaining coin balance, and rank title.
    """
    effective_user_id = x_user_id or DEFAULT_USER_ID
    rate_limiter.enforce(f"redeem:{effective_user_id}", *RATE_LIMIT_REDEEM)

    with db_session() as conn:
        user = fetch_user_or_401(conn, effective_user_id)
        reward = conn.execute("SELECT * FROM rewards_catalog WHERE id = ?", (body.reward_id,)).fetchone()
        if reward is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Partner reward not found.")
        if int(reward["stock"]) <= 0:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Partner reward is out of stock.")
        if int(user["coins"]) < int(reward["coin_cost"]):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Need {reward['coin_cost']} coins (you have {user['coins']}).",
            )

        new_coins = int(user["coins"]) - int(reward["coin_cost"])
        new_rank = compute_rank_title(new_coins)
        voucher_code = f"DETECTIVE-{reward['promo_prefix']}-{secrets.randbelow(9000) + 1000}"
        voucher_id = f"vouch_{uuid.uuid4().hex[:10]}"
        now_iso = utc_now_iso()

        conn.execute("UPDATE users SET coins = ?, rank_title = ? WHERE id = ?", (new_coins, new_rank, effective_user_id))
        conn.execute("UPDATE rewards_catalog SET stock = stock - 1 WHERE id = ?", (reward["id"],))
        conn.execute(
            """
            INSERT INTO redeemed_vouchers (id, user_id, reward_id, voucher_code, redeemed_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (voucher_id, effective_user_id, reward["id"], voucher_code, now_iso),
        )

    clear_static_caches()
    return {
        "voucher": {
            "id": voucher_id,
            "reward_id": reward["id"],
            "partner_name": reward["partner_name"],
            "reward_title": reward["title"],
            "voucher_code": voucher_code,
            "redeemed_at": now_iso,
        },
        "remaining_coins": new_coins,
        "rank_title": new_rank,
    }


@app.get("/api/admin/queue")
def admin_queue(
    x_user_id: str | None = Header(default=None, alias="X-User-Id"),
    x_admin_token: str | None = Header(default=None, alias="X-Admin-Token"),
) -> dict[str, Any]:
    """Fetch locked verification claims and pending locker pickups for Custodian Admin.

    Args:
        x_user_id: Custodian Admin user ID header.
        x_admin_token: Custodian Admin secret token header.

    Returns:
        Dictionary containing ``locked_claims`` and ``pending_pickups``.
    """
    with db_session() as conn:
        verify_custodian_admin(conn, x_user_id=x_user_id, x_admin_token=x_admin_token)

        locked_claims: list[dict[str, Any]] = []
        rows = conn.execute(
            """
            SELECT m.*, l.title AS lost_title, f.title AS found_title,
                   f.hidden_traits_json, s.id AS session_id, s.confidence_score,
                   s.attempts, s.messages_json, u.display_name AS claimant_name
            FROM match_candidates m
            JOIN items l ON l.id = m.lost_item_id
            JOIN items f ON f.id = m.found_item_id
            LEFT JOIN interrogation_sessions s ON s.match_id = m.id AND s.status = 'LOCKED'
            LEFT JOIN users u ON u.id = s.claimant_id
            WHERE m.status = 'LOCKED'
            ORDER BY m.created_at DESC
            """
        ).fetchall()
        for r in rows:
            rd = dict(r)
            rd["hidden_traits"] = json.loads(rd.pop("hidden_traits_json", "[]") or "[]")
            rd["messages"] = json.loads(rd.pop("messages_json", "[]") or "[]")
            locked_claims.append(rd)

        pending_pickups = [
            dict(p)
            for p in conn.execute(
                """
                SELECT r.*, m.lost_item_id, m.found_item_id,
                       l.title AS lost_title, f.title AS found_title,
                       lu.display_name AS owner_name, fu.display_name AS finder_name
                FROM recoveries r
                JOIN match_candidates m ON m.id = r.match_id
                JOIN items l ON l.id = m.lost_item_id
                JOIN items f ON f.id = m.found_item_id
                JOIN users lu ON lu.id = l.reporter_id
                JOIN users fu ON fu.id = f.reporter_id
                ORDER BY (r.completed_at IS NOT NULL) ASC, r.created_at DESC
                """
            ).fetchall()
        ]

        return {"locked_claims": locked_claims, "pending_pickups": pending_pickups}


@app.post("/api/admin/verify-pin")
def admin_verify_pin(
    body: AdminVerifyPinRequest,
    x_user_id: str | None = Header(default=None, alias="X-User-Id"),
    x_admin_token: str | None = Header(default=None, alias="X-Admin-Token"),
) -> dict[str, str]:
    """Confirm a 6-digit pickup PIN at the Custodian Desk and close the case as RECOVERED.

    Args:
        body: Recovery ID and 6-digit PIN payload.
        x_user_id: Custodian Admin user ID header.
        x_admin_token: Custodian Admin secret token header.

    Returns:
        Confirmation status, recovery ID, and completion timestamp.
    """
    with db_session() as conn:
        admin = verify_custodian_admin(conn, x_user_id=x_user_id, x_admin_token=x_admin_token)
        rec = conn.execute(
            """
            SELECT r.*, m.lost_item_id, m.found_item_id
            FROM recoveries r
            JOIN match_candidates m ON m.id = r.match_id
            WHERE r.id = ?
            """,
            (body.recovery_id,),
        ).fetchone()
        if rec is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Recovery handover record not found.")
        if rec["completed_at"] is not None:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Handover PIN already verified.")
        if rec["handover_pin"] != body.pin:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid 6-digit Handover PIN.")

        now_iso = utc_now_iso()
        conn.execute(
            "UPDATE recoveries SET verified_by_admin = ?, completed_at = ? WHERE id = ?",
            (admin["id"], now_iso, body.recovery_id),
        )
        conn.execute("UPDATE match_candidates SET status = 'COMPLETED' WHERE id = ?", (rec["match_id"],))
        conn.execute(
            "UPDATE items SET status = 'RECOVERED' WHERE id IN (?, ?)",
            (rec["lost_item_id"], rec["found_item_id"]),
        )
        log_agent_trace(
            conn,
            agent_name="coordinator_agent",
            match_id=rec["match_id"],
            status="HANDOVER_COMPLETE",
            summary=f"Custodian {admin['display_name']} verified PIN for Locker {rec['locker_code']}. Item marked RECOVERED.",
            payload={"recovery_id": body.recovery_id, "admin_id": admin["id"]},
        )

        return {"status": "RECOVERED", "recovery_id": body.recovery_id, "completed_at": now_iso}


@app.post("/api/admin/resolve-locked")
def admin_resolve_locked_claim(
    body: AdminResolveLockedRequest,
    x_user_id: str | None = Header(default=None, alias="X-User-Id"),
    x_admin_token: str | None = Header(default=None, alias="X-Admin-Token"),
) -> dict[str, Any]:
    """Manually approve or reject a locked claim after in-person verification.

    Args:
        body: Match ID and action (``approve`` or ``reject``).
        x_user_id: Custodian Admin user ID header.
        x_admin_token: Custodian Admin secret token header.

    Returns:
        Resolution status and recovery payload if approved.
    """
    with db_session() as conn:
        admin = verify_custodian_admin(conn, x_user_id=x_user_id, x_admin_token=x_admin_token)
        match_row = conn.execute("SELECT * FROM match_candidates WHERE id = ?", (body.match_id,)).fetchone()
        if match_row is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Match not found.")
        if match_row["status"] != "LOCKED":
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Match is not in LOCKED state.")

        if body.action == "approve":
            recovery = run_coordinator_agent(conn, body.match_id)
            conn.execute("UPDATE interrogation_sessions SET status = 'APPROVED' WHERE match_id = ?", (body.match_id,))
            log_agent_trace(
                conn,
                agent_name="detective_agent",
                match_id=body.match_id,
                status="ADMIN_OVERRIDE_APPROVED",
                summary=f"Custodian {admin['display_name']} manually approved claim after in-person check.",
            )
            return {"status": "APPROVED", "recovery": recovery}

        conn.execute(
            "UPDATE items SET status = 'OPEN' WHERE id IN (?, ?)",
            (match_row["lost_item_id"], match_row["found_item_id"]),
        )
        conn.execute("DELETE FROM match_candidates WHERE id = ?", (body.match_id,))
        log_agent_trace(
            conn,
            agent_name="detective_agent",
            status="ADMIN_REJECTED_CLAIM",
            summary=f"Custodian {admin['display_name']} rejected disputed claim and reopened items.",
        )
        return {"status": "REJECTED_REOPENED"}


@app.post("/api/demo/seed")
def seed_realistic_scenarios(
    reset: bool = Query(default=False),
    x_user_id: str | None = Header(default=None, alias="X-User-Id"),
) -> dict[str, Any]:
    """Idempotently load realistic campus scenarios and leaderboard activity.

    Args:
        reset: When True, clears existing items, matches, logs, and restores demo state.
        x_user_id: Optional caller identifier for rate limiting.

    Returns:
        Seed summary including status, scenario count, and triggered matches.
    """
    if reset:
        rate_limiter.enforce(f"demo_reset:{x_user_id or DEFAULT_USER_ID}", 10, 60)
    with db_session() as conn:
        if reset:
            conn.execute("DELETE FROM agent_logs")
            conn.execute("DELETE FROM recoveries")
            conn.execute("DELETE FROM interrogation_sessions")
            conn.execute("DELETE FROM match_candidates")
            conn.execute("DELETE FROM items")

        existing_demo = conn.execute("SELECT 1 FROM items WHERE id = 'demo_lost_airpods'").fetchone()
        if existing_demo is not None:
            return {"status": "already_seeded", "scenarios_created": 0}

        now = datetime.now(timezone.utc)
        scenarios = [
            {
                "id": "demo_lost_airpods",
                "reporter_id": "student_aria",
                "item_type": "lost",
                "title": "Apple AirPods Pro (2nd Gen)",
                "description": "White wireless earbuds charging case lost near Student Union coffee tables. Has neon lightning sticker on back.",
                "zone_id": "student_union",
                "event_timestamp": (now - timedelta(hours=3)).isoformat(),
                "image_b64": _render_synthetic_photo("AIRPODS PRO", (30, 41, 59), (30, 58, 138)),
                "hidden_clue": "neon lightning sticker, engraved initials AV",
                "bounty_coins": 150,
                "bounty_tag": "Coffee Bounty",
            },
            {
                "id": "demo_found_airpods",
                "reporter_id": "student_rohan",
                "item_type": "found",
                "title": "White Apple AirPods Pro Case",
                "description": "Found white Apple wireless earbuds case near Student Union kiosk with small sticker on rear.",
                "zone_id": "student_union",
                "event_timestamp": (now - timedelta(hours=1)).isoformat(),
                "image_b64": _render_synthetic_photo("FOUND EARBUDS", (30, 41, 59), (5, 150, 105)),
                "hidden_clue": "neon lightning sticker, engraved initials AV",
                "bounty_coins": 0,
                "bounty_tag": "",
            },
            {
                "id": "demo_found_idcard",
                "reporter_id": "student_maya",
                "item_type": "found",
                "title": "Campus Student ID Card",
                "description": "Blue university student id card with photo face and roll number 2026CS104 found on Library 2nd floor.",
                "zone_id": "main_library",
                "event_timestamp": (now - timedelta(hours=2)).isoformat(),
                "image_b64": _render_synthetic_photo("STUDENT ID [PII]", (55, 65, 81), (217, 119, 6)),
                "hidden_clue": "hologram corner, silver lanyard clip",
                "bounty_coins": 0,
                "bounty_tag": "",
            },
            {
                "id": "demo_found_calculator",
                "reporter_id": "student_rohan",
                "item_type": "found",
                "title": "Casio fx-991EX Scientific Calculator",
                "description": "Black Casio scientific calculator left in Lecture Hall Complex auditorium row D.",
                "zone_id": "lecture_hall",
                "event_timestamp": (now - timedelta(hours=2)).isoformat(),
                "image_b64": _render_synthetic_photo("CASIO FX-991EX", (31, 41, 55), (30, 58, 138)),
                "hidden_clue": "name tape inside slide cover",
                "bounty_coins": 0,
                "bounty_tag": "",
            },
            {
                "id": "demo_lost_backpack",
                "reporter_id": "student_kabir",
                "item_type": "lost",
                "title": "Navy Herschel Campus Backpack",
                "description": "Dark navy canvas backpack with padded laptop sleeve left near Sports Complex bleachers.",
                "zone_id": "sports_complex",
                "event_timestamp": (now - timedelta(hours=4)).isoformat(),
                "image_b64": _render_synthetic_photo("NAVY BACKPACK", (30, 58, 138), (217, 119, 6)),
                "hidden_clue": "enamel robotics pin on front pocket",
                "bounty_coins": 100,
                "bounty_tag": "Priority Return",
            },
            {
                "id": "demo_lost_keys",
                "reporter_id": "student_aria",
                "item_type": "lost",
                "title": "Brass Keychain & Hostel Fob",
                "description": "Set of two silver keys on a blue paracord keychain with brass library token lost at Cafeteria.",
                "zone_id": "cafeteria",
                "event_timestamp": (now - timedelta(hours=6)).isoformat(),
                "image_b64": _render_synthetic_photo("KEYCHAIN FOB", (30, 58, 138), (229, 231, 235)),
                "hidden_clue": "brass token stamped 42, blue paracord knot",
                "bounty_coins": 0,
                "bounty_tag": "",
            },
            {
                "id": "demo_found_keys",
                "reporter_id": "student_maya",
                "item_type": "found",
                "title": "Silver Keys on Blue Keychain",
                "description": "Found two silver keys with blue paracord lanyard and brass token near Cafeteria counter.",
                "zone_id": "cafeteria",
                "event_timestamp": (now - timedelta(hours=5)).isoformat(),
                "image_b64": _render_synthetic_photo("FOUND KEYS", (5, 150, 105), (229, 231, 235)),
                "hidden_clue": "brass token stamped 42, blue paracord knot",
                "bounty_coins": 0,
                "bounty_tag": "",
            },
        ]

        created_match_ids: list[str] = []
        for sc in scenarios:
            zone = conn.execute("SELECT name FROM campus_zones WHERE id = ?", (sc["zone_id"],)).fetchone()
            conn.execute(
                """
                INSERT INTO items
                (id, reporter_id, item_type, title, description, zone_id, event_timestamp, image_b64,
                 category, bounty_coins, bounty_tag, status, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'Pending', ?, ?, 'OPEN', ?)
                """,
                (
                    sc["id"],
                    sc["reporter_id"],
                    sc["item_type"],
                    sc["title"],
                    sc["description"],
                    sc["zone_id"],
                    sc["event_timestamp"],
                    sc["image_b64"],
                    sc["bounty_coins"],
                    sc["bounty_tag"],
                    utc_now_iso(),
                ),
            )
            intake = run_intake_agent(
                conn=conn,
                item_id=sc["id"],
                title=sc["title"],
                description=sc["description"],
                zone_name=zone["name"],
                event_timestamp=sc["event_timestamp"],
                hidden_clue=sc["hidden_clue"],
            )
            snapshot = {
                "title": sc["title"],
                "category": intake.category,
                "brand": intake.brand,
                "primary_color": intake.primary_color,
                "secondary_color": intake.secondary_color,
                "description": sc["description"],
                "public_traits_json": json.dumps(intake.public_traits),
            }
            vec, _ = generate_embedding(build_embedding_text(snapshot), conn=conn, item_id=sc["id"])
            conn.execute(
                """
                UPDATE items
                SET category = ?, brand = ?, primary_color = ?, secondary_color = ?,
                    ocr_text = ?, condition = ?, public_traits_json = ?, hidden_traits_json = ?,
                    has_sensitive_pii = ?, embedding_json = ?
                WHERE id = ?
                """,
                (
                    intake.category,
                    intake.brand,
                    intake.primary_color,
                    intake.secondary_color,
                    intake.ocr_text,
                    intake.condition,
                    json.dumps(intake.public_traits),
                    json.dumps(intake.hidden_traits),
                    int(intake.has_sensitive_pii),
                    json.dumps(vec),
                    sc["id"],
                ),
            )
            matches = run_matchmaker_agent(conn, sc["id"])
            for m in matches:
                created_match_ids.append(m["id"])

        key_match = conn.execute(
            "SELECT id FROM match_candidates WHERE lost_item_id = 'demo_lost_keys' AND found_item_id = 'demo_found_keys'"
        ).fetchone()
        if key_match is not None:
            run_coordinator_agent(conn, key_match["id"])

        return {"status": "seeded", "scenarios_created": 4, "matches_triggered": len(created_match_ids)}

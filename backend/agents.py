"""Four-agent AI pipeline (Intake, Matchmaker, Ownership Verification, Recovery Coordinator)
with Gemini structured outputs and deterministic offline fallbacks.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import secrets
import sqlite3
import time
import uuid
from datetime import datetime, timezone
from typing import Any

import httpx
from google import genai
from google.genai import errors as genai_errors
from google.genai import types
from pydantic import ValidationError

from backend.database import (
    compute_rank_title,
    compute_streak_multiplier,
    get_cached_zones,
    get_db_path,
    log_agent_trace,
    utc_now_iso,
)
from backend.schemas import DetectiveEvalOutput, IntakeForensicOutput

INTAKE_MODEL = "gemini-3.5-flash-lite"
EMBEDDING_MODEL = "gemini-embedding-001"
DETECTIVE_MODEL = "gemini-3.8-flash"

SEMANTIC_WEIGHT = 0.60
SPATIAL_WEIGHT = 0.25
TEMPORAL_WEIGHT = 0.15

EARTH_RADIUS_KM = 6371.0
SPATIAL_DECAY_KM = 0.6
IMPOSSIBLE_TIMELINE_SKEW_HOURS = -0.5
RECOVERY_WINDOW_HOURS = 48.0
TEMPORAL_DECAY_HOURS = 72.0
BRAND_ALIGNMENT_BOOST = 0.12

MATCH_THRESHOLD_PCT = 65.0
APPROVAL_THRESHOLD_PCT = 80.0
FOLLOWUP_THRESHOLD_PCT = 50.0
MAX_VERIFICATION_ATTEMPTS = 2
VERIFIED_RETURN_BASE_COINS = 250
EMBEDDING_DIMS = 128

GEMINI_RECOVERABLE_ERRORS = (
    genai_errors.APIError,
    httpx.HTTPError,
    ValidationError,
    OSError,
    TimeoutError,
    RuntimeError,
    ValueError,
    TypeError,
    KeyError,
)

MYSTERY_PERK_POOL: tuple[tuple[str, str], ...] = (
    ("CAFE", "Free Cold Coffee @ Campus Cafe"),
    ("PRINT", "25 Free Laser Prints @ Print Hub"),
    ("ZOMATO", "₹100 Instant Meal Drop"),
    ("BMS", "20% Off Weekend Movie Ticket"),
    ("LIB", "Priority Study Pod Pass"),
)

BRAND_KEYWORDS: tuple[str, ...] = (
    "apple", "airpods", "iphone", "macbook", "ipad", "sony", "samsung", "hydroflask",
    "stanley", "dell", "hp", "lenovo", "logitech", "casio", "nike", "adidas", "jbl",
    "bose", "anker", "yeti", "fossil", "rayban", "kindle", "nintendo", "asus",
)

COLOR_KEYWORDS: tuple[str, ...] = (
    "black", "matte black", "white", "silver", "space gray", "grey", "gray", "blue",
    "navy", "red", "crimson", "green", "olive", "gold", "rose gold", "yellow",
    "purple", "orange", "brown", "tan", "transparent", "clear",
)

PII_KEYWORDS: tuple[str, ...] = (
    "id card", "student id", "campus id", "passport", "license", "driver", "aadhaar",
    "pan card", "ssn", "credit card", "debit card", "bank card", "face", "photo id",
    "roll number", "phone number",
)

CATEGORY_RULES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("Electronics", ("airpod", "earbud", "headphone", "laptop", "phone", "iphone", "charger", "cable", "ipad", "tablet", "watch", "kindle", "mouse", "usb", "camera", "speaker")),
    ("ID & Cards", ("id card", "student id", "wallet", "card", "license", "passport", "badge", "metro card")),
    ("Drinkware", ("bottle", "flask", "hydroflask", "tumbler", "mug", "thermos", "stanley")),
    ("Keys & Access", ("key", "keychain", "fob", "lanyard", "lock")),
    ("Bags & Apparel", ("backpack", "bag", "jacket", "hoodie", "cap", "glasses", "sunglasses", "umbrella")),
    ("Books & Notes", ("notebook", "book", "textbook", "binder", "folder", "diary", "pen")),
)

STOPWORDS: frozenset[str] = frozenset({
    "a", "an", "the", "is", "are", "was", "were", "in", "on", "at", "of", "with", "and",
    "or", "to", "for", "from", "by", "my", "this", "that", "it", "near", "around", "i",
    "found", "lost", "left", "dropped", "item", "has", "have", "had", "very", "looks",
})


def _get_genai_client() -> genai.Client | None:
    """Build a Gemini SDK client when ``GEMINI_API_KEY`` is configured."""
    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    if not api_key:
        return None
    try:
        return genai.Client(api_key=api_key)
    except GEMINI_RECOVERABLE_ERRORS:
        return None


def _parse_iso_datetime(ts_str: str) -> datetime:
    """Parse an ISO-8601 timestamp string into a timezone-aware UTC datetime."""
    cleaned = (ts_str or "").strip()
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1] + "+00:00"
    dt = datetime.fromisoformat(cleaned)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def cosine_similarity(vec_a: list[float], vec_b: list[float]) -> float:
    """Compute bounded cosine similarity in ``[0.0, 1.0]`` between two dense vectors.

    Args:
        vec_a: First embedding vector.
        vec_b: Second embedding vector.

    Returns:
        Cosine similarity clamped to ``[0.0, 1.0]``.
    """
    if not vec_a or not vec_b or len(vec_a) != len(vec_b):
        return 0.0
    dot = sum(a * b for a, b in zip(vec_a, vec_b))
    norm_a = math.sqrt(sum(a * a for a in vec_a))
    norm_b = math.sqrt(sum(b * b for b in vec_b))
    if norm_a == 0.0 or norm_b == 0.0:
        return 0.0
    return max(0.0, min(1.0, dot / (norm_a * norm_b)))


def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Compute great-circle Haversine distance in kilometers between two coordinates.

    Args:
        lat1: Origin latitude in degrees.
        lon1: Origin longitude in degrees.
        lat2: Destination latitude in degrees.
        lon2: Destination longitude in degrees.

    Returns:
        Distance in kilometers.
    """
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    d_phi = math.radians(lat2 - lat1)
    d_lam = math.radians(lon2 - lon1)
    a = math.sin(d_phi / 2) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(d_lam / 2) ** 2
    return 2.0 * EARTH_RADIUS_KM * math.atan2(math.sqrt(a), math.sqrt(1.0 - a))


def spatial_proximity_score(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Compute exponential spatial decay score in ``[0.0, 1.0]`` across campus zones.

    Args:
        lat1: Lost zone latitude.
        lon1: Lost zone longitude.
        lat2: Found zone latitude.
        lon2: Found zone longitude.

    Returns:
        Spatial proximity score in ``[0.0, 1.0]``.
    """
    dist_km = haversine_km(lat1, lon1, lat2, lon2)
    return max(0.0, min(1.0, math.exp(-dist_km / SPATIAL_DECAY_KM)))


def temporal_plausibility_score(lost_ts_iso: str, found_ts_iso: str) -> float:
    """Score timeline plausibility in ``[0.0, 1.0]``.

    Penalizes impossible timelines (found more than 30 minutes before lost -> 0.0)
    and rewards matches within a 48-hour recovery window.

    Args:
        lost_ts_iso: ISO-8601 timestamp when item was lost.
        found_ts_iso: ISO-8601 timestamp when item was found.

    Returns:
        Temporal plausibility score in ``[0.0, 1.0]``.
    """
    try:
        lost_dt = _parse_iso_datetime(lost_ts_iso)
        found_dt = _parse_iso_datetime(found_ts_iso)
    except ValueError:
        return 0.5

    delta_hours = (found_dt - lost_dt).total_seconds() / 3600.0
    if delta_hours < IMPOSSIBLE_TIMELINE_SKEW_HOURS:
        return 0.0
    if delta_hours <= 0.0:
        return 0.95
    if delta_hours <= RECOVERY_WINDOW_HOURS:
        return round(1.0 - 0.15 * (delta_hours / RECOVERY_WINDOW_HOURS), 4)
    return round(max(0.05, 0.85 * math.exp(-(delta_hours - RECOVERY_WINDOW_HOURS) / TEMPORAL_DECAY_HOURS)), 4)


def compute_hybrid_match_score(
    semantic_sim: float,
    spatial_score: float,
    temporal_score: float,
) -> dict[str, float]:
    """Combine weighted semantic (60%), spatial (25%), and temporal (15%) scores.

    Args:
        semantic_sim: Cosine similarity in ``[0.0, 1.0]``.
        spatial_score: Spatial proximity score in ``[0.0, 1.0]``.
        temporal_score: Temporal plausibility score in ``[0.0, 1.0]``.

    Returns:
        Dictionary of component percentages and bounded ``hybrid_score``.
    """
    hybrid = (
        SEMANTIC_WEIGHT * semantic_sim
        + SPATIAL_WEIGHT * spatial_score
        + TEMPORAL_WEIGHT * temporal_score
    ) * 100.0
    return {
        "semantic_score": round(semantic_sim * 100.0, 2),
        "spatial_score": round(spatial_score * 100.0, 2),
        "temporal_score": round(temporal_score * 100.0, 2),
        "hybrid_score": round(max(0.0, min(100.0, hybrid)), 2),
    }


def _deterministic_embedding(text: str, dims: int = EMBEDDING_DIMS) -> list[float]:
    """Generate a deterministic L2-normalized hashed token and trigram embedding."""
    vec = [0.0] * dims
    cleaned = re.sub(r"[^a-z0-9\s]", " ", text.lower())
    tokens = [t for t in cleaned.split() if t and t not in STOPWORDS]
    features: list[tuple[str, float]] = []
    for tok in tokens:
        features.append((f"w:{tok}", 2.0))
        if len(tok) >= 3:
            for i in range(len(tok) - 2):
                features.append((f"g:{tok[i:i + 3]}", 0.6))
    for feat, weight in features:
        digest = hashlib.sha256(feat.encode("utf-8")).digest()
        idx = int.from_bytes(digest[:2], "big") % dims
        sign = 1.0 if (digest[2] % 2 == 0) else -1.0
        vec[idx] += sign * weight
    norm = math.sqrt(sum(v * v for v in vec))
    if norm == 0.0:
        return vec
    return [round(v / norm, 6) for v in vec]


def generate_embedding(
    text: str,
    conn: sqlite3.Connection | None = None,
    item_id: str | None = None,
) -> tuple[list[float], str]:
    """Generate an embedding via ``gemini-embedding-001`` or deterministic offline fallback.

    Args:
        text: Canonical item text to embed.
        conn: Optional SQLite connection for trace logging on fallback.
        item_id: Optional associated item ID for trace logging.

    Returns:
        Tuple of ``(embedding_vector, execution_mode)``.
    """
    client = _get_genai_client()
    if client is not None:
        try:
            resp = client.models.embed_content(model=EMBEDDING_MODEL, contents=text)
            return list(resp.embeddings[0].values), "GEMINI_LIVE"
        except GEMINI_RECOVERABLE_ERRORS as exc:
            if conn is not None:
                log_agent_trace(
                    conn,
                    agent_name="matchmaker_agent",
                    item_id=item_id,
                    status="FALLBACK",
                    summary=f"Embedding API fallback triggered: {type(exc).__name__}",
                    payload={"error": str(exc)},
                )
    return _deterministic_embedding(text), "OFFLINE_FALLBACK"


def _fallback_intake_analysis(
    title: str,
    description: str,
    hidden_clue: str = "",
) -> IntakeForensicOutput:
    """Deterministic forensic analyzer used when Gemini API is unavailable."""
    combined = f"{title} {description}".lower()

    category = "Accessories"
    for cat_name, keywords in CATEGORY_RULES:
        if any(kw in combined for kw in keywords):
            category = cat_name
            break

    brand = "Generic"
    for candidate_brand in BRAND_KEYWORDS:
        if candidate_brand in combined:
            brand = candidate_brand.title()
            break

    found_colors = [c.title() for c in COLOR_KEYWORDS if c in combined]
    primary_color = found_colors[0] if found_colors else "Neutral"
    secondary_color = found_colors[1] if len(found_colors) > 1 else "None"

    has_pii = any(kw in combined for kw in PII_KEYWORDS)
    ocr_match = re.search(r"\b([A-Z]{2,4}[- ]?\d{3,6}|\d{4,8})\b", f"{title} {description}")
    ocr_text = ocr_match.group(0) if ocr_match else ""

    condition = (
        "Used - Minor Scuffs"
        if any(w in combined for w in ("scratch", "scuff", "dent", "worn"))
        else "Good"
    )

    hidden_traits: list[str] = []
    if hidden_clue.strip():
        for part in re.split(r"[;,|]", hidden_clue):
            cleaned = part.strip()
            if cleaned:
                hidden_traits.append(cleaned)

    clue_pattern = (
        r"(?:sticker|engraving|engraved|initials|charm|keychain|wallpaper|serial|"
        r"inside|pocket|crack|dent|pin|password|tag)\s*(?:of|with|is|:)?\s*[^.,;]+"
    )
    for match in re.finditer(clue_pattern, description, flags=re.IGNORECASE):
        phrase = match.group(0).strip()
        if phrase and phrase not in hidden_traits:
            hidden_traits.append(phrase)

    if not hidden_traits:
        hidden_traits = [
            f"{primary_color} {category.lower()} subtle wear mark",
            f"Specific {brand} interior identifier",
        ]

    public_traits = [
        f"Category: {category}",
        f"Primary finish: {primary_color}" + (f" / {brand}" if brand != "Generic" else ""),
        f"Condition: {condition}",
    ]

    return IntakeForensicOutput(
        category=category,
        brand=brand,
        primary_color=primary_color,
        secondary_color=secondary_color,
        ocr_text=ocr_text,
        condition=condition,
        public_traits=public_traits,
        hidden_traits=hidden_traits[:4],
        has_sensitive_pii=has_pii,
    )


def run_intake_agent(
    conn: sqlite3.Connection,
    item_id: str,
    title: str,
    description: str,
    zone_name: str,
    event_timestamp: str,
    image_bytes: bytes | None = None,
    hidden_clue: str = "",
) -> IntakeForensicOutput:
    """Agent 1: Normalize item metadata, separate public/hidden traits, and detect PII.

    Args:
        conn: Open SQLite connection.
        item_id: Target item identifier.
        title: Item title.
        description: Item description.
        zone_name: Campus zone display name.
        event_timestamp: Event timestamp ISO string.
        image_bytes: Optional compressed JPEG bytes.
        hidden_clue: Optional private verification clue provided by reporter.

    Returns:
        Validated ``IntakeForensicOutput`` instance.
    """
    t0 = time.perf_counter()
    client = _get_genai_client()
    mode = "OFFLINE_FALLBACK"
    result: IntakeForensicOutput | None = None
    item_exists = conn.execute("SELECT 1 FROM items WHERE id = ?", (item_id,)).fetchone() is not None
    persisted_item_id = item_id if item_exists else None

    if client is not None:
        system_prompt = (
            "You are the Intake & Vision Forensic Agent for a campus Lost & Found platform. "
            "Extract normalized metadata from the photo and text. "
            "SECURITY SPLIT: Place generic appearance traits in `public_traits` (max 3), "
            "and place unique ownership identifiers (stickers, engravings, serials, wallpapers, "
            "hidden scratches, bag contents) strictly in `hidden_traits`. "
            "Set `has_sensitive_pii=true` if an ID card, face, bank card, or personal ID number appears."
        )
        user_text = (
            f"Title: {title}\nDescription: {description}\n"
            f"Extra Forensic Note: {hidden_clue}\n"
            f"Campus Zone: {zone_name}\nTimestamp: {event_timestamp}"
        )
        contents: list[Any] = [user_text]
        if image_bytes:
            contents.append(types.Part.from_bytes(data=image_bytes, mime_type="image/jpeg"))

        try:
            resp = client.models.generate_content(
                model=INTAKE_MODEL,
                contents=contents,
                config=types.GenerateContentConfig(
                    system_instruction=system_prompt,
                    response_mime_type="application/json",
                    response_schema=IntakeForensicOutput,
                    temperature=0.2,
                ),
            )
            if resp.parsed is not None:
                result = resp.parsed
            elif resp.text:
                result = IntakeForensicOutput.model_validate_json(resp.text)
            mode = "GEMINI_LIVE"
        except GEMINI_RECOVERABLE_ERRORS as exc:
            log_agent_trace(
                conn,
                agent_name="intake_agent",
                item_id=persisted_item_id,
                status="FALLBACK",
                summary=f"Intake Gemini call failed ({type(exc).__name__}); using offline analyzer.",
                payload={"error": str(exc), "ref_item_id": item_id},
            )

    if result is None:
        result = _fallback_intake_analysis(title, description, hidden_clue=hidden_clue)

    latency_ms = int((time.perf_counter() - t0) * 1000)
    log_agent_trace(
        conn,
        agent_name="intake_agent",
        item_id=persisted_item_id,
        status=mode,
        summary=(
            f"Intake complete: {result.category} ({result.brand}, {result.primary_color}). "
            f"Split {len(result.public_traits)} public / {len(result.hidden_traits)} private traits. "
            f"PII={'REDACTED' if result.has_sensitive_pii else 'CLEAR'}."
        ),
        payload={
            "ref_item_id": item_id,
            "category": result.category,
            "brand": result.brand,
            "has_sensitive_pii": result.has_sensitive_pii,
            "public_traits_count": len(result.public_traits),
            "hidden_traits_count": len(result.hidden_traits),
        },
        latency_ms=latency_ms,
    )
    return result


def build_embedding_text(item_row: dict[str, Any]) -> str:
    """Build canonical semantic text for embedding generation.

    Args:
        item_row: Dictionary containing item attributes.

    Returns:
        Pipe-delimited normalized string.
    """
    public_traits = json.loads(item_row.get("public_traits_json") or "[]")
    parts = [
        item_row.get("title", ""),
        item_row.get("category", ""),
        item_row.get("brand", ""),
        item_row.get("primary_color", ""),
        item_row.get("secondary_color", ""),
        item_row.get("description", ""),
        " ".join(public_traits),
    ]
    return " | ".join(p.strip() for p in parts if p and p.strip())


def _resolve_zones_coords(conn: sqlite3.Connection) -> dict[str, tuple[float, float]]:
    """Return zone coordinates using in-memory cache with DB fallback for custom test DBs."""
    cached = {z["id"]: (float(z["lat"]), float(z["lon"])) for z in get_cached_zones(get_db_path())}
    if cached:
        return cached
    rows = conn.execute("SELECT id, lat, lon FROM campus_zones").fetchall()
    return {r["id"]: (float(r["lat"]), float(r["lon"])) for r in rows}


def run_matchmaker_agent(conn: sqlite3.Connection, new_item_id: str) -> list[dict[str, Any]]:
    """Agent 2: Pre-filter open opposite-type tickets and score matches >= 65%.

    Args:
        conn: Open SQLite connection.
        new_item_id: Newly created item ID to match against open opposite-type items.

    Returns:
        List of newly created match candidate dictionaries.
    """
    t0 = time.perf_counter()
    new_item = conn.execute(
        """
        SELECT id, reporter_id, item_type, title, description, zone_id, event_timestamp,
               category, brand, primary_color, secondary_color, public_traits_json, embedding_json
        FROM items
        WHERE id = ?
        """,
        (new_item_id,),
    ).fetchone()
    if new_item is None:
        return []

    zone_coords = _resolve_zones_coords(conn)
    new_item_dict = dict(new_item)
    new_lat, new_lon = zone_coords.get(new_item_dict["zone_id"], (0.0, 0.0))

    new_vec = json.loads(new_item_dict.get("embedding_json") or "[]")
    embed_mode = "CACHED"
    if not new_vec:
        embed_text = build_embedding_text(new_item_dict)
        new_vec, embed_mode = generate_embedding(embed_text, conn=conn, item_id=new_item_id)
        conn.execute("UPDATE items SET embedding_json = ? WHERE id = ?", (json.dumps(new_vec), new_item_id))

    opposite_type = "found" if new_item_dict["item_type"] == "lost" else "lost"
    # Pre-filter in SQL by opposite item_type, OPEN status, and distinct reporter
    candidates = conn.execute(
        """
        SELECT id, reporter_id, item_type, title, description, zone_id, event_timestamp,
               category, brand, primary_color, secondary_color, public_traits_json, embedding_json
        FROM items
        WHERE item_type = ? AND status = 'OPEN' AND reporter_id != ?
        """,
        (opposite_type, new_item_dict["reporter_id"]),
    ).fetchall()

    created_matches: list[dict[str, Any]] = []
    for cand in candidates:
        cand_dict = dict(cand)
        cand_vec = json.loads(cand_dict.get("embedding_json") or "[]")
        if not cand_vec:
            cand_vec, _ = generate_embedding(
                build_embedding_text(cand_dict), conn=conn, item_id=cand_dict["id"]
            )
            conn.execute(
                "UPDATE items SET embedding_json = ? WHERE id = ?",
                (json.dumps(cand_vec), cand_dict["id"]),
            )

        if new_item_dict["item_type"] == "lost":
            lost_item, found_item = new_item_dict, cand_dict
            lost_coords = (new_lat, new_lon)
            found_coords = zone_coords.get(cand_dict["zone_id"], (0.0, 0.0))
        else:
            lost_item, found_item = cand_dict, new_item_dict
            lost_coords = zone_coords.get(cand_dict["zone_id"], (0.0, 0.0))
            found_coords = (new_lat, new_lon)

        semantic_sim = cosine_similarity(new_vec, cand_vec)
        if (
            lost_item["category"] == found_item["category"]
            and lost_item["brand"] != "Generic"
            and lost_item["brand"].lower() == found_item["brand"].lower()
        ):
            semantic_sim = min(1.0, semantic_sim + BRAND_ALIGNMENT_BOOST)

        spatial_sc = spatial_proximity_score(lost_coords[0], lost_coords[1], found_coords[0], found_coords[1])
        temporal_sc = temporal_plausibility_score(lost_item["event_timestamp"], found_item["event_timestamp"])
        scores = compute_hybrid_match_score(semantic_sim, spatial_sc, temporal_sc)

        if scores["hybrid_score"] < MATCH_THRESHOLD_PCT:
            continue

        existing = conn.execute(
            "SELECT id FROM match_candidates WHERE lost_item_id = ? AND found_item_id = ?",
            (lost_item["id"], found_item["id"]),
        ).fetchone()
        if existing is not None:
            continue

        match_id = f"match_{uuid.uuid4().hex[:10]}"
        conn.execute(
            """
            INSERT INTO match_candidates
            (id, lost_item_id, found_item_id, semantic_score, spatial_score, temporal_score, hybrid_score, status, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, 'PENDING_VERIFICATION', ?)
            """,
            (
                match_id,
                lost_item["id"],
                found_item["id"],
                scores["semantic_score"],
                scores["spatial_score"],
                scores["temporal_score"],
                scores["hybrid_score"],
                utc_now_iso(),
            ),
        )
        conn.execute(
            "UPDATE items SET status = 'MATCHED' WHERE id IN (?, ?) AND status = 'OPEN'",
            (lost_item["id"], found_item["id"]),
        )
        match_record = {
            "id": match_id,
            "lost_item_id": lost_item["id"],
            "found_item_id": found_item["id"],
            **scores,
            "status": "PENDING_VERIFICATION",
        }
        created_matches.append(match_record)
        log_agent_trace(
            conn,
            agent_name="matchmaker_agent",
            item_id=new_item_id,
            match_id=match_id,
            status=embed_mode,
            summary=(
                f"Match created ({scores['hybrid_score']}% >= 65%): "
                f"Semantic {scores['semantic_score']}% | Spatial {scores['spatial_score']}% | "
                f"Temporal {scores['temporal_score']}%."
            ),
            payload=scores,
        )

    if not created_matches:
        latency_ms = int((time.perf_counter() - t0) * 1000)
        log_agent_trace(
            conn,
            agent_name="matchmaker_agent",
            item_id=new_item_id,
            status=embed_mode,
            summary=f"Scanned {len(candidates)} open opposite-type items; no candidates >= {MATCH_THRESHOLD_PCT}%.",
            payload={"scanned_count": len(candidates)},
            latency_ms=latency_ms,
        )

    return created_matches


def _extract_secret_tokens(hidden_traits: list[str]) -> set[str]:
    """Extract distinctive tokens from hidden traits for anti-leak enforcement."""
    tokens: set[str] = set()
    generic_ignore = {
        "sticker", "engraved", "engraving", "initials", "inside", "pocket", "back",
        "front", "mark", "wear", "subtle", "specific", "identifier", "unique", "with",
        "item", "case", "cover", "color", "small", "minor",
    }
    for trait in hidden_traits:
        for tok in re.findall(r"[a-zA-Z0-9]{3,}", trait.lower()):
            if tok not in STOPWORDS and tok not in generic_ignore:
                tokens.add(tok)
    return tokens


def sanitize_detective_question(question_text: str, hidden_traits: list[str]) -> str:
    """Anti-leak guardrail blocking any hidden trait tokens from verification prompts.

    Args:
        question_text: Candidate prompt or reply text.
        hidden_traits: Sealed hidden forensic traits for the item.

    Returns:
        Original text if clean, or a safe generic verification prompt.
    """
    secret_tokens = _extract_secret_tokens(hidden_traits)
    lowered = question_text.lower()
    if any(re.search(rf"\b{re.escape(tok)}\b", lowered) for tok in secret_tokens):
        return (
            "To verify ownership without giving clues, please describe any unique markings, "
            "stickers, engravings, serial details, or specific contents that only the owner would know."
        )
    return question_text


def generate_detective_opening_question(
    item_title: str,
    category: str,
    hidden_traits: list[str],
) -> str:
    """Build a blind opening verification question without leaking hidden traits.

    Args:
        item_title: Public title of the found item.
        category: Normalized item category.
        hidden_traits: Sealed hidden traits list.

    Returns:
        Sanitized opening question string.
    """
    raw_q = (
        f"Ownership verification started for {item_title} ({category}). "
        "Please describe at least one private, non-visible detail—such as a sticker, "
        "engraving, serial suffix, internal contents, or unique wear mark."
    )
    return sanitize_detective_question(raw_q, hidden_traits)


def _fallback_evaluate_claim(
    answer_text: str,
    hidden_traits: list[str],
    attempt_number: int,
) -> DetectiveEvalOutput:
    """Deterministic ownership evaluation fallback when Gemini API is offline."""
    answer_clean = re.sub(r"[^a-z0-9\s]", " ", answer_text.lower()).strip()
    answer_tokens = {t for t in answer_clean.split() if len(t) >= 2 and t not in STOPWORDS}
    if not answer_tokens or not hidden_traits:
        return DetectiveEvalOutput(
            confidence_score=10.0,
            matched_traits_count=0,
            reasoning="Insufficient verifiable detail provided.",
            reply_message=(
                "Please provide specific identifying details (such as a sticker design, "
                "engraved initials, contents, or unique damage)."
            ),
        )

    trait_scores: list[float] = []
    for trait in hidden_traits:
        t_clean = re.sub(r"[^a-z0-9\s]", " ", trait.lower())
        t_tokens = {t for t in t_clean.split() if len(t) >= 2 and t not in STOPWORDS}
        if not t_tokens:
            continue
        overlap = len(answer_tokens & t_tokens)
        trait_scores.append(min(1.0, overlap / min(len(t_tokens), 3)))

    best_trait = max(trait_scores) if trait_scores else 0.0
    matched_count = sum(1 for s in trait_scores if s >= 0.5)
    secret_hits = len(answer_tokens & _extract_secret_tokens(hidden_traits))

    if matched_count >= 1 and (best_trait >= 0.65 or secret_hits >= 2):
        confidence = round(min(98.0, 82.0 + min(16.0, secret_hits * 4.0 + matched_count * 4.0)), 1)
        reply = "Ownership verified. Generating pickup PIN and locker assignment."
    elif secret_hits == 1 or best_trait >= 0.34:
        confidence = 62.0
        reply = (
            "Partial match detected (50–79%). For a follow-up check, describe a second "
            "private detail—such as interior contents, a subtle scratch, or a secondary tag."
        )
    else:
        confidence = 24.0
        if attempt_number >= MAX_VERIFICATION_ATTEMPTS:
            reply = (
                "Verification unsuccessful after 2 attempts. This claim has been locked "
                "for Custodian Desk review."
            )
        else:
            reply = (
                "That does not match our sealed item records. Final attempt: describe a "
                "specific custom mark, sticker, serial fragment, or private detail."
            )

    return DetectiveEvalOutput(
        confidence_score=confidence,
        matched_traits_count=matched_count,
        reasoning=f"Offline evaluation: best_trait={best_trait:.2f}, secret_hits={secret_hits}",
        reply_message=sanitize_detective_question(reply, hidden_traits),
    )


def run_detective_evaluation(
    conn: sqlite3.Connection,
    match_id: str,
    session_id: str,
    claimant_answer: str,
    hidden_traits: list[str],
    attempt_number: int,
    item_title: str,
) -> dict[str, Any]:
    """Agent 3: Semantically verify claimant answers while enforcing anti-leak guardrails.

    Args:
        conn: Open SQLite connection.
        match_id: Match candidate identifier.
        session_id: Active verification session ID.
        claimant_answer: Free-text answer from claimant.
        hidden_traits: Sealed hidden forensic traits.
        attempt_number: Current attempt index (1 or 2).
        item_title: Public item title.

    Returns:
        Dictionary containing ``confidence_score``, ``decision``, ``reply_message``, and ``matched_traits_count``.
    """
    t0 = time.perf_counter()
    client = _get_genai_client()
    eval_out: DetectiveEvalOutput | None = None
    mode = "OFFLINE_FALLBACK"

    if client is not None:
        system_prompt = (
            "You are the Ownership Verification Agent for a campus Lost & Found service. "
            "Compare the claimant's free-text answer against the sealed hidden_traits. "
            "ANTI-LEAK RULE: You are strictly forbidden from revealing, hinting at, quoting, "
            "or naming any hidden_traits in `reply_message`. "
            "Score 80-100 if the claimant accurately confirms specific hidden trait(s). "
            "Score 50-79 if partially close and ask one blind follow-up about another detail. "
            "Score 0-49 if inaccurate or vague."
        )
        prompt = (
            f"Item: {item_title}\n"
            f"Attempt: {attempt_number} of {MAX_VERIFICATION_ATTEMPTS}\n"
            f"Sealed Hidden Traits: {json.dumps(hidden_traits)}\n"
            f"Claimant Answer: {claimant_answer}"
        )
        try:
            resp = client.models.generate_content(
                model=DETECTIVE_MODEL,
                contents=prompt,
                config=types.GenerateContentConfig(
                    system_instruction=system_prompt,
                    response_mime_type="application/json",
                    response_schema=DetectiveEvalOutput,
                    temperature=0.1,
                ),
            )
            if resp.parsed is not None:
                eval_out = resp.parsed
            elif resp.text:
                eval_out = DetectiveEvalOutput.model_validate_json(resp.text)
            mode = "GEMINI_LIVE"
        except GEMINI_RECOVERABLE_ERRORS as exc:
            log_agent_trace(
                conn,
                agent_name="detective_agent",
                match_id=match_id,
                status="FALLBACK",
                summary=f"Verification Gemini call failed ({type(exc).__name__}); using offline evaluator.",
                payload={"error": str(exc)},
            )

    if eval_out is None:
        eval_out = _fallback_evaluate_claim(claimant_answer, hidden_traits, attempt_number)

    safe_reply = sanitize_detective_question(eval_out.reply_message, hidden_traits)
    score = round(float(eval_out.confidence_score), 1)

    if score >= APPROVAL_THRESHOLD_PCT:
        decision = "APPROVED"
    elif attempt_number >= MAX_VERIFICATION_ATTEMPTS:
        decision = "LOCKED"
        safe_reply = (
            f"Verification locked after {MAX_VERIFICATION_ATTEMPTS} attempts (Confidence {score}%). "
            "Escalated to Custodian Desk review."
        )
    else:
        decision = "FOLLOW_UP"

    latency_ms = int((time.perf_counter() - t0) * 1000)
    log_agent_trace(
        conn,
        agent_name="detective_agent",
        match_id=match_id,
        status=mode,
        summary=f"Verification attempt {attempt_number}/{MAX_VERIFICATION_ATTEMPTS} -> {decision} ({score}%).",
        payload={"session_id": session_id, "decision": decision, "confidence_score": score},
        latency_ms=latency_ms,
    )

    return {
        "confidence_score": score,
        "decision": decision,
        "reply_message": safe_reply,
        "matched_traits_count": eval_out.matched_traits_count,
    }


def run_coordinator_agent(conn: sqlite3.Connection, match_id: str) -> dict[str, Any]:
    """Agent 4: Issue 6-digit pickup PIN, assign desk locker, credit Finder, and unlock perk.

    Args:
        conn: Open SQLite connection.
        match_id: Approved match candidate ID.

    Returns:
        Recovery dictionary including handover PIN, desk, locker code, and reward drop.

    Raises:
        ValueError: If the match candidate does not exist.
    """
    t0 = time.perf_counter()
    match_row = conn.execute(
        """
        SELECT m.*,
               l.id AS lost_id, l.reporter_id AS lost_owner_id, l.bounty_coins AS lost_bounty,
               f.id AS found_id, f.reporter_id AS finder_id, f.zone_id AS found_zone_id
        FROM match_candidates m
        JOIN items l ON l.id = m.lost_item_id
        JOIN items f ON f.id = m.found_item_id
        WHERE m.id = ?
        """,
        (match_id,),
    ).fetchone()
    if match_row is None:
        raise ValueError(f"Match '{match_id}' not found.")

    existing_rec = conn.execute("SELECT * FROM recoveries WHERE match_id = ?", (match_id,)).fetchone()
    if existing_rec is not None:
        return dict(existing_rec)

    zone = conn.execute("SELECT * FROM campus_zones WHERE id = ?", (match_row["found_zone_id"],)).fetchone()
    custodian_desk = zone["custodian_desk"] if zone else "Main Gate Desk"
    locker_prefix = zone["locker_prefix"] if zone else "MGT"

    handover_pin = f"{secrets.randbelow(900000) + 100000}"
    locker_code = f"{locker_prefix}-{secrets.randbelow(90) + 10}"
    perk_prefix, perk_title = MYSTERY_PERK_POOL[secrets.randbelow(len(MYSTERY_PERK_POOL))]
    mystery_code = f"DETECTIVE-{perk_prefix}-{secrets.randbelow(9000) + 1000}"

    recovery_id = f"rec_{uuid.uuid4().hex[:10]}"
    now_iso = utc_now_iso()

    conn.execute(
        """
        INSERT INTO recoveries
        (id, match_id, handover_pin, custodian_desk, locker_code, mystery_perk_code, mystery_perk_title, mystery_revealed, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?)
        """,
        (
            recovery_id,
            match_id,
            handover_pin,
            custodian_desk,
            locker_code,
            mystery_code,
            perk_title,
            now_iso,
        ),
    )

    conn.execute("UPDATE match_candidates SET status = 'APPROVED' WHERE id = ?", (match_id,))
    conn.execute(
        "UPDATE items SET status = 'VERIFIED_READY_FOR_PICKUP' WHERE id IN (?, ?)",
        (match_row["lost_id"], match_row["found_id"]),
    )

    finder = conn.execute("SELECT * FROM users WHERE id = ?", (match_row["finder_id"],)).fetchone()
    awarded_coins = 0
    if finder is not None:
        new_streak = int(finder["streak_days"]) + 1
        multiplier = compute_streak_multiplier(new_streak)
        base_reward = int(round(VERIFIED_RETURN_BASE_COINS * multiplier))
        bounty_bonus = int(match_row["lost_bounty"] or 0)
        awarded_coins = base_reward + bounty_bonus
        new_coins = int(finder["coins"]) + awarded_coins
        new_rank = compute_rank_title(new_coins)
        conn.execute(
            """
            UPDATE users
            SET coins = ?, streak_days = ?, rank_title = ?, verified_returns = verified_returns + 1
            WHERE id = ?
            """,
            (new_coins, new_streak, new_rank, finder["id"]),
        )

    latency_ms = int((time.perf_counter() - t0) * 1000)
    log_agent_trace(
        conn,
        agent_name="coordinator_agent",
        match_id=match_id,
        status="COMPLETED",
        summary=(
            f"Issued 6-digit PIN & Locker {locker_code} at {custodian_desk}. "
            f"Credited +{awarded_coins} Coins to finder and unlocked partner perk ({perk_prefix})."
        ),
        payload={
            "recovery_id": recovery_id,
            "custodian_desk": custodian_desk,
            "locker_code": locker_code,
            "awarded_coins": awarded_coins,
            "mystery_perk_title": perk_title,
        },
        latency_ms=latency_ms,
    )

    return {
        "id": recovery_id,
        "match_id": match_id,
        "handover_pin": handover_pin,
        "custodian_desk": custodian_desk,
        "locker_code": locker_code,
        "mystery_perk_code": mystery_code,
        "mystery_perk_title": perk_title,
        "mystery_revealed": 0,
        "awarded_coins": awarded_coins,
        "created_at": now_iso,
    }

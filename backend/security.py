"""Security controls: server-side RBAC, sliding-window rate limiting, image compression, and DTO sanitization."""

from __future__ import annotations

import base64
import binascii
import hmac
import io
import json
import os
import re
import sqlite3
import threading
import time
from collections import deque
from typing import Any

from fastapi import Header, HTTPException, status
from PIL import Image, ImageFilter, ImageOps, UnidentifiedImageError

ALLOWED_IMAGE_FORMATS: frozenset[str] = frozenset({"JPEG", "PNG", "WEBP"})
MAX_RAW_UPLOAD_BYTES: int = int(float(os.getenv("MAX_UPLOAD_MB", "2")) * 1024 * 1024)
MAX_COMPRESSED_BYTES: int = 150 * 1024  # Strictly < 150 KB
DEFAULT_ADMIN_TOKEN = "custodian-secret-key"
INITIAL_MAX_DIMENSION = 960
INITIAL_JPEG_QUALITY = 80
MIN_JPEG_QUALITY = 35
MIN_DIMENSION = 320


def get_admin_token() -> str:
    """Return the server-side Custodian Admin token from environment or local default.

    Returns:
        Expected Custodian Admin secret string.
    """
    return os.getenv("CUSTODIAN_ADMIN_TOKEN", DEFAULT_ADMIN_TOKEN)


class SlidingWindowRateLimiter:
    """Thread-safe in-memory sliding-window rate limiter."""

    def __init__(self) -> None:
        """Initialize an empty thread-safe rate-limit bucket map."""
        self._buckets: dict[str, deque[float]] = {}
        self._lock = threading.Lock()

    def check(self, key: str, max_requests: int, window_seconds: int) -> tuple[bool, int]:
        """Record an attempt if permitted within the sliding time window.

        Args:
            key: Bucket key identifying the actor and action.
            max_requests: Maximum permitted requests in the window.
            window_seconds: Sliding window length in seconds.

        Returns:
            Tuple of ``(allowed, retry_after_seconds)``.
        """
        now = time.monotonic()
        cutoff = now - window_seconds
        with self._lock:
            bucket = self._buckets.setdefault(key, deque())
            while bucket and bucket[0] <= cutoff:
                bucket.popleft()
            if len(bucket) >= max_requests:
                retry_after = max(1, int(window_seconds - (now - bucket[0])) + 1)
                return False, retry_after
            bucket.append(now)
            return True, 0

    def enforce(self, key: str, max_requests: int, window_seconds: int) -> None:
        """Enforce rate limit and raise HTTP 429 if exceeded.

        Args:
            key: Bucket key identifying the actor and action.
            max_requests: Maximum permitted requests in the window.
            window_seconds: Sliding window length in seconds.

        Raises:
            HTTPException: 429 Too Many Requests when limit is exceeded.
        """
        allowed, retry_after = self.check(key, max_requests, window_seconds)
        if not allowed:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail=f"Rate limit exceeded. Retry in {retry_after}s.",
                headers={"Retry-After": str(retry_after)},
            )

    def reset(self) -> None:
        """Clear all rate-limit buckets for test isolation."""
        with self._lock:
            self._buckets.clear()


rate_limiter = SlidingWindowRateLimiter()


def validate_and_compress_image(raw_bytes: bytes) -> tuple[str, bytes]:
    """Validate format and upload size (< 2 MB), strip EXIF metadata, and compress under 150 KB.

    Args:
        raw_bytes: Raw image file bytes.

    Returns:
        Tuple of ``(data_uri_base64, compressed_jpeg_bytes)``.

    Raises:
        HTTPException: 400 for invalid/empty images or 413 if raw upload exceeds 2 MB.
    """
    if not raw_bytes:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Uploaded image is empty.")
    if len(raw_bytes) > MAX_RAW_UPLOAD_BYTES:
        raise HTTPException(
            status_code=status.HTTP_413_CONTENT_TOO_LARGE,
            detail="Image exceeds maximum allowed upload size of 2 MB.",
        )

    try:
        with Image.open(io.BytesIO(raw_bytes)) as probe:
            img_format = (probe.format or "").upper()
            probe.verify()
    except (UnidentifiedImageError, OSError, ValueError) as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Unsupported or corrupted image file. Allowed: JPEG, PNG, WEBP.",
        ) from exc

    if img_format not in ALLOWED_IMAGE_FORMATS:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Unsupported image format '{img_format}'. Allowed: JPEG, PNG, WEBP.",
        )

    with Image.open(io.BytesIO(raw_bytes)) as img:
        transposed = ImageOps.exif_transpose(img)
        if transposed.mode in ("RGBA", "LA", "P"):
            background = Image.new("RGB", transposed.size, (248, 249, 250))
            rgba = transposed.convert("RGBA")
            background.paste(rgba, mask=rgba.split()[3])
            clean_img = background
        else:
            clean_img = transposed.convert("RGB")

        # Copy raw RGB pixel buffer to drop all EXIF/ICC/XMP metadata
        stripped = Image.frombytes("RGB", clean_img.size, clean_img.tobytes())

        max_dim = INITIAL_MAX_DIMENSION
        quality = INITIAL_JPEG_QUALITY
        compressed_bytes = b""

        for _ in range(8):
            working = stripped.copy()
            working.thumbnail((max_dim, max_dim), Image.Resampling.LANCZOS)
            buf = io.BytesIO()
            working.save(buf, format="JPEG", quality=quality, optimize=True)
            compressed_bytes = buf.getvalue()
            if len(compressed_bytes) < MAX_COMPRESSED_BYTES:
                break
            quality = max(MIN_JPEG_QUALITY, quality - 12)
            max_dim = max(MIN_DIMENSION, int(max_dim * 0.75))

    if len(compressed_bytes) >= MAX_COMPRESSED_BYTES:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Unable to compress image under 150 KB limit.",
        )

    b64 = base64.b64encode(compressed_bytes).decode("ascii")
    return f"data:image/jpeg;base64,{b64}", compressed_bytes


def decode_base64_image_data(image_data_uri: str) -> bytes:
    """Decode a base64 string or data URI into raw bytes.

    Args:
        image_data_uri: Raw base64 text or ``data:image/...;base64,...`` URI.

    Returns:
        Decoded raw image bytes.

    Raises:
        HTTPException: 400 if the base64 payload is empty or malformed.
    """
    if not image_data_uri or not isinstance(image_data_uri, str):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid base64 image payload.")
    payload = image_data_uri.split(",", 1)[1] if "," in image_data_uri else image_data_uri
    try:
        return base64.b64decode(payload, validate=True)
    except (ValueError, binascii.Error) as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Malformed base64 image data.") from exc


def fetch_user_or_401(conn: sqlite3.Connection, user_id: str | None) -> sqlite3.Row:
    """Verify user existence in SQLite and return the user record.

    Args:
        conn: Open SQLite connection.
        user_id: User identifier from request header or query parameter.

    Returns:
        SQLite user row.

    Raises:
        HTTPException: 401 Unauthorized if missing or unknown user.
    """
    if not user_id:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing X-User-Id authentication header.",
        )
    row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
    if row is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Unknown user identity.",
        )
    return row


def verify_custodian_admin(
    conn: sqlite3.Connection,
    x_user_id: str | None = Header(default=None, alias="X-User-Id"),
    x_admin_token: str | None = Header(default=None, alias="X-Admin-Token"),
) -> sqlite3.Row:
    """Enforce server-side Custodian Admin RBAC via DB role and constant-time token comparison.

    Args:
        conn: Open SQLite connection.
        x_user_id: Caller user ID header.
        x_admin_token: Caller admin security token header.

    Returns:
        Verified custodian admin user row.

    Raises:
        HTTPException: 401 if unknown user or 403 if role/token invalid.
    """
    user = fetch_user_or_401(conn, x_user_id)
    if user["role"] != "custodian_admin":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Custodian Admin role required.",
        )
    expected = get_admin_token()
    if not x_admin_token or not hmac.compare_digest(x_admin_token, expected):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Invalid or missing Custodian Admin security token.",
        )
    return user


def _blur_image_data_uri(image_data_uri: str) -> str:
    """Apply server-side Gaussian blur to a base64 JPEG data URI for PII protection."""
    raw = decode_base64_image_data(image_data_uri)
    with Image.open(io.BytesIO(raw)) as img:
        blurred = img.convert("RGB").filter(ImageFilter.GaussianBlur(radius=16))
        buf = io.BytesIO()
        blurred.save(buf, format="JPEG", quality=60, optimize=True)
    b64 = base64.b64encode(buf.getvalue()).decode("ascii")
    return f"data:image/jpeg;base64,{b64}"


def is_valid_admin_session(user_role: str, x_admin_token: str | None) -> bool:
    """Return True only if DB role is custodian_admin and X-Admin-Token matches server secret."""
    if user_role != "custodian_admin" or not x_admin_token:
        return False
    return hmac.compare_digest(x_admin_token, get_admin_token())


def sanitize_item_for_viewer(
    item: sqlite3.Row | dict[str, Any],
    viewer_id: str | None = None,
    viewer_role: str = "student",
    verified_item_ids: set[str] | None = None,
    admin_token_verified: bool = False,
) -> dict[str, Any]:
    """Strip sealed traits and embeddings from public DTOs and enforce server-side PII redaction.

    Args:
        item: Raw item row or mapping.
        viewer_id: Active viewer user ID.
        viewer_role: Active viewer role string.
        verified_item_ids: Item IDs unlocked for this viewer after verification.
        admin_token_verified: True only when X-Admin-Token was verified server-side.

    Returns:
        Sanitized item dictionary safe for API serialization.
    """
    data = dict(item)
    public_traits = json.loads(data.pop("public_traits_json", "[]") or "[]")
    data.pop("hidden_traits_json", None)
    data.pop("embedding_json", None)

    is_owner_or_admin = (
        (viewer_role == "custodian_admin" and admin_token_verified)
        or (viewer_id is not None and data.get("reporter_id") == viewer_id)
        or (verified_item_ids is not None and data.get("id") in verified_item_ids)
    )
    has_pii = bool(data.get("has_sensitive_pii", 0))
    pii_blurred = has_pii and not is_owner_or_admin

    data["public_traits"] = public_traits
    data["has_sensitive_pii"] = has_pii
    data["pii_blurred"] = pii_blurred
    if pii_blurred:
        if data.get("ocr_text"):
            data["ocr_text"] = "[REDACTED UNTIL VERIFIED]"
        if data.get("description"):
            data["description"] = re.sub(
                r"\b(?=[A-Z0-9-]*\d)[A-Z0-9-]{4,12}\b",
                "[REDACTED]",
                str(data["description"]),
                flags=re.IGNORECASE,
            )
        if data.get("image_b64"):
            data["image_b64"] = _blur_image_data_uri(data["image_b64"])
    return data

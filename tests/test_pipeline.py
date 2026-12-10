"""Phase 5 edge-case & end-to-end QA suite for The Lost & Found Detective."""

from __future__ import annotations

import base64
import io

from fastapi.testclient import TestClient
from PIL import Image


def _make_jpeg_bytes(width: int = 800, height: int = 600) -> bytes:
    img = Image.new("RGB", (width, height), (20, 90, 180))
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=85)
    return buf.getvalue()


def test_frontend_served_and_static_assets_present(client: TestClient) -> None:
    root = client.get("/")
    assert root.status_code == 200
    assert "Campus Lost &amp; Found" in root.text
    assert 'data-theme="corporate"' in root.text
    assert 'sr-only focus:not-sr-only' in root.text
    assert 'aria-live="polite"' in root.text
    assert "daisyui" in root.text.lower()
    assert "chart.js" in root.text.lower()
    assert root.headers.get("x-content-type-options") == "nosniff"
    assert root.headers.get("x-frame-options") == "DENY"
    assert root.headers.get("referrer-policy") == "strict-origin-when-cross-origin"

    js = client.get("/static/app.js")
    css = client.get("/static/styles.css")
    assert js.status_code == 200
    assert css.status_code == 200
    assert "max-age=" in (js.headers.get("cache-control") or "")


def test_validation_and_malformed_inputs(client: TestClient) -> None:
    # Empty / too short fields -> 422
    bad_payload = client.post(
        "/api/items",
        headers={"X-User-Id": "student_aria"},
        json={
            "item_type": "lost",
            "title": "x",
            "description": "no",
            "zone_id": "main_library",
        },
    )
    assert bad_payload.status_code == 422

    # Unknown zone -> 400
    bad_zone = client.post(
        "/api/items",
        headers={"X-User-Id": "student_aria"},
        json={
            "item_type": "lost",
            "title": "Silver Laptop Charger",
            "description": "USB-C 65W charger lost on campus",
            "zone_id": "nonexistent_zone",
        },
    )
    assert bad_zone.status_code == 400

    # Unknown user -> 401
    bad_user = client.get("/api/bootstrap", headers={"X-User-Id": "ghost_user"})
    assert bad_user.status_code == 401

    # Invalid base64 image -> 400
    bad_img = client.post(
        "/api/items",
        headers={"X-User-Id": "student_aria"},
        json={
            "item_type": "found",
            "title": "Blue Umbrella",
            "description": "Compact umbrella found at Main Gate",
            "zone_id": "main_gate",
            "image_base64": "not-valid-base64!!!",
        },
    )
    assert bad_img.status_code == 400

    # Nonexistent resources -> 404
    assert (
        client.post(
            "/api/interrogations/start",
            headers={"X-User-Id": "student_aria"},
            json={"match_id": "match_missing_404"},
        ).status_code
        == 404
    )
    assert (
        client.post(
            "/api/interrogations/sess_missing_404/answer",
            headers={"X-User-Id": "student_aria"},
            json={"answer": "my sticker"},
        ).status_code
        == 404
    )
    assert (
        client.post(
            "/api/rewards/redeem",
            headers={"X-User-Id": "student_aria"},
            json={"reward_id": "perk_missing_404"},
        ).status_code
        == 404
    )
    assert (
        client.post(
            "/api/admin/verify-pin",
            headers={"X-User-Id": "custodian_1", "X-Admin-Token": "custodian-secret-key"},
            json={"recovery_id": "rec_missing_404", "pin": "123456"},
        ).status_code
        == 404
    )


def test_image_compression_and_oversized_rejection(client: TestClient) -> None:
    # Valid base64 JPEG upload succeeds and compresses image under 200KB
    jpeg_bytes = _make_jpeg_bytes(1024, 768)
    b64_img = "data:image/jpeg;base64," + base64.b64encode(jpeg_bytes).decode("ascii")
    resp = client.post(
        "/api/items",
        headers={"X-User-Id": "student_aria"},
        json={
            "item_type": "found",
            "title": "Casio Scientific Calculator",
            "description": "Black Casio fx-991EX found in Lecture Hall Complex row C",
            "zone_id": "lecture_hall",
            "hidden_clue": "name sticker inside lid",
            "image_base64": b64_img,
        },
    )
    assert resp.status_code == 201
    uri = resp.json()["item"]["image_b64"]
    assert uri.startswith("data:image/jpeg;base64,")
    raw_len = len(base64.b64decode(uri.split(",", 1)[1]))
    assert raw_len < 150 * 1024

    # Oversized (> 2MB) rejected with 413
    oversized = base64.b64encode(b"A" * (2 * 1024 * 1024 + 128)).decode("ascii")
    too_large = client.post(
        "/api/items",
        headers={"X-User-Id": "student_aria"},
        json={
            "item_type": "found",
            "title": "Huge Image Item",
            "description": "Testing max upload boundary enforcement",
            "zone_id": "main_gate",
            "image_base64": oversized,
        },
    )
    assert too_large.status_code == 413


def test_rate_limit_429_and_duplicate_claim_409(client: TestClient) -> None:
    # Seed scenarios to get AirPods match
    seed = client.post("/api/demo/seed")
    assert seed.status_code == 200

    boot = client.get("/api/bootstrap", headers={"X-User-Id": "student_aria"}).json()
    airpods_match = next(
        m for m in boot["matches"] if "AirPods" in m["lost_title"] and m["status"] == "PENDING_VERIFICATION"
    )
    key_match = next(
        m for m in boot["matches"] if "Keychain" in m["lost_title"] and m["status"] == "APPROVED"
    )

    # Duplicate claim on already-approved match -> 409 Conflict
    dup_claim = client.post(
        "/api/interrogations/start",
        headers={"X-User-Id": "student_aria"},
        json={"match_id": key_match["id"]},
    )
    assert dup_claim.status_code == 409

    # Start interrogation as student_kabir and spam >5 answers -> triggers HTTP 429
    start = client.post(
        "/api/interrogations/start",
        headers={"X-User-Id": "student_kabir"},
        json={"match_id": airpods_match["id"]},
    )
    assert start.status_code == 200
    sess_id = start.json()["session"]["id"]

    # Send 5 rapid requests (within sliding window limit of 5/60s)
    for i in range(5):
        client.post(
            f"/api/interrogations/{sess_id}/answer",
            headers={"X-User-Id": "student_kabir"},
            json={"answer": f"random guess number {i}"},
        )

    # 6th request within 60s MUST be rate-limited with 429
    throttled = client.post(
        f"/api/interrogations/{sess_id}/answer",
        headers={"X-User-Id": "student_kabir"},
        json={"answer": "sixth brute force attempt"},
    )
    assert throttled.status_code == 429


def test_mystery_perk_reveal_and_duplicate_pin_verification(client: TestClient) -> None:
    client.post("/api/demo/seed")
    boot = client.get("/api/bootstrap", headers={"X-User-Id": "student_aria"}).json()
    key_match = next(m for m in boot["matches"] if "Keychain" in m["lost_title"])
    rec_id = key_match["recovery_id"]
    pin = key_match["handover_pin"]

    # Unrelated student cannot reveal Aria's mystery perk
    forbid_reveal = client.post(
        f"/api/recoveries/{rec_id}/reveal",
        headers={"X-User-Id": "student_kabir"},
    )
    assert forbid_reveal.status_code == 403

    # Owner Aria reveals mystery perk
    ok_reveal = client.post(
        f"/api/recoveries/{rec_id}/reveal",
        headers={"X-User-Id": "student_aria"},
    )
    assert ok_reveal.status_code == 200
    assert ok_reveal.json()["mystery_perk_code"].startswith("DETECTIVE-")
    assert ok_reveal.json()["mystery_revealed"] is True

    # Malformed PIN -> 422
    bad_fmt = client.post(
        "/api/admin/verify-pin",
        headers={"X-User-Id": "custodian_1", "X-Admin-Token": "custodian-secret-key"},
        json={"recovery_id": rec_id, "pin": "12AB"},
    )
    assert bad_fmt.status_code == 422

    # Valid PIN succeeds once, then second verification returns 409
    ok_pin = client.post(
        "/api/admin/verify-pin",
        headers={"X-User-Id": "custodian_1", "X-Admin-Token": "custodian-secret-key"},
        json={"recovery_id": rec_id, "pin": pin},
    )
    assert ok_pin.status_code == 200
    assert ok_pin.json()["status"] == "RECOVERED"

    dup_pin = client.post(
        "/api/admin/verify-pin",
        headers={"X-User-Id": "custodian_1", "X-Admin-Token": "custodian-secret-key"},
        json={"recovery_id": rec_id, "pin": pin},
    )
    assert dup_pin.status_code == 409

    # Security check: Finder (student_maya) and unauthenticated admin (without X-Admin-Token)
    # must NOT see handover_pin or mystery_perk_code in bootstrap
    finder_boot = client.get("/api/bootstrap", headers={"X-User-Id": "student_maya"}).json()
    finder_key_match = next(m for m in finder_boot["matches"] if "Keychain" in m["lost_title"])
    assert "handover_pin" not in finder_key_match
    assert "mystery_perk_code" not in finder_key_match

    fake_admin_boot = client.get("/api/bootstrap", headers={"X-User-Id": "custodian_1"}).json()
    fake_admin_key_match = next(m for m in fake_admin_boot["matches"] if "Keychain" in m["lost_title"])
    assert "handover_pin" not in fake_admin_key_match
    id_card_public = next(i for i in fake_admin_boot["items"] if i["id"] == "demo_found_idcard")
    assert id_card_public["pii_blurred"] is True
    assert "2026CS104" not in id_card_public["description"]

    # Unauthenticated admin persona without token cannot reveal another user's mystery perk
    assert (
        client.post(f"/api/recoveries/{rec_id}/reveal", headers={"X-User-Id": "custodian_1"}).status_code
        == 403
    )

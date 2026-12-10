"""Phase 3 integration tests: FastAPI endpoints, RBAC, Detective interrogation, Custodian PINs, and gamification."""

from __future__ import annotations

from fastapi.testclient import TestClient


def test_health_and_demo_seeder(client: TestClient) -> None:
    health = client.get("/api/health")
    assert health.status_code == 200
    assert health.json()["status"] == "ok"

    # Startup lifespan auto-seeds scenarios when DB is empty
    boot_initial = client.get("/api/bootstrap", headers={"X-User-Id": "student_aria"}).json()
    assert len(boot_initial["items"]) >= 7

    seed = client.post("/api/demo/seed?reset=true")
    assert seed.status_code == 200
    assert seed.json()["status"] == "seeded"

    boot = client.get("/api/bootstrap", headers={"X-User-Id": "student_aria"}).json()
    assert len(boot["items"]) >= 7
    assert len(boot["matches"]) >= 2
    assert len(boot["squad_leaderboard"]) == 4

    # Ensure hidden_traits are never leaked in public bootstrap DTOs
    for item in boot["items"]:
        assert "hidden_traits_json" not in item
        assert "hidden_traits" not in item
        assert "embedding_json" not in item

    id_card = next(i for i in boot["items"] if i["id"] == "demo_found_idcard")
    assert id_card["pii_blurred"] is True


def test_intake_match_interrogation_approval_and_admin_pin(client: TestClient) -> None:
    # 1. Student Aria reports a LOST Sony headphones with +100 bounty
    lost_resp = client.post(
        "/api/items",
        headers={"X-User-Id": "student_aria"},
        json={
            "item_type": "lost",
            "title": "Sony WH-1000XM5 Headphones",
            "description": "Black Sony noise cancelling headphones in fabric case lost at Main Library",
            "zone_id": "main_library",
            "event_timestamp": "2026-12-10T09:00:00Z",
            "hidden_clue": "red guitar pick inside pouch, silver scratch on left cup",
            "bounty_coins": 100,
            "bounty_tag": "Exam Prep Rescue",
        },
    )
    assert lost_resp.status_code == 201
    assert lost_resp.json()["user"]["coins"] == 320  # 420 - 100 bounty

    # 2. Student Rohan reports a FOUND Sony headphones at Main Library -> earns +50 * streak multiplier
    found_resp = client.post(
        "/api/items",
        headers={"X-User-Id": "student_rohan"},
        json={
            "item_type": "found",
            "title": "Black Sony Wireless Headphones",
            "description": "Found Sony headphones in fabric travel case at Main Library 3rd floor",
            "zone_id": "main_library",
            "event_timestamp": "2026-12-10T10:30:00Z",
            "hidden_clue": "red guitar pick inside pouch, silver scratch on left cup",
        },
    )
    assert found_resp.status_code == 201
    f_data = found_resp.json()
    assert f_data["coins_awarded"] > 50
    assert len(f_data["matches"]) == 1
    match_id = f_data["matches"][0]["id"]

    # 3. Finder cannot claim their own found item
    self_claim = client.post(
        "/api/interrogations/start",
        headers={"X-User-Id": "student_rohan"},
        json={"match_id": match_id},
    )
    assert self_claim.status_code == 403

    # 4. Impostor Student Kabir fails 2 attempts -> LOCKED
    bad_start = client.post(
        "/api/interrogations/start",
        headers={"X-User-Id": "student_kabir"},
        json={"match_id": match_id},
    )
    assert bad_start.status_code == 200
    bad_sess_id = bad_start.json()["session"]["id"]

    a1 = client.post(
        f"/api/interrogations/{bad_sess_id}/answer",
        headers={"X-User-Id": "student_kabir"},
        json={"answer": "I put a green apple sticker on it"},
    )
    assert a1.status_code == 200
    assert a1.json()["session"]["decision"] == "FOLLOW_UP"

    a2 = client.post(
        f"/api/interrogations/{bad_sess_id}/answer",
        headers={"X-User-Id": "student_kabir"},
        json={"answer": "Yellow keychain hanging from zipper"},
    )
    assert a2.status_code == 200
    assert a2.json()["session"]["decision"] == "LOCKED"
    assert a2.json()["session"]["status"] == "LOCKED"

    # 5. RBAC check: student cannot access admin queue
    forbid = client.get(
        "/api/admin/queue",
        headers={"X-User-Id": "student_aria", "X-Admin-Token": "custodian-secret-key"},
    )
    assert forbid.status_code == 403

    # Custodian Admin resolves locked claim via approve (after physical ID verification)
    queue = client.get(
        "/api/admin/queue",
        headers={"X-User-Id": "custodian_1", "X-Admin-Token": "custodian-secret-key"},
    )
    assert queue.status_code == 200
    assert any(c["id"] == match_id for c in queue.json()["locked_claims"])

    resolve = client.post(
        "/api/admin/resolve-locked",
        headers={"X-User-Id": "custodian_1", "X-Admin-Token": "custodian-secret-key"},
        json={"match_id": match_id, "action": "approve"},
    )
    assert resolve.status_code == 200
    recovery = resolve.json()["recovery"]
    pin = recovery["handover_pin"]
    rec_id = recovery["id"]

    # 6. Wrong PIN returns 400, valid PIN marks RECOVERED
    bad_pin = client.post(
        "/api/admin/verify-pin",
        headers={"X-User-Id": "custodian_1", "X-Admin-Token": "custodian-secret-key"},
        json={"recovery_id": rec_id, "pin": "000000" if pin != "000000" else "111111"},
    )
    assert bad_pin.status_code == 400

    ok_pin = client.post(
        "/api/admin/verify-pin",
        headers={"X-User-Id": "custodian_1", "X-Admin-Token": "custodian-secret-key"},
        json={"recovery_id": rec_id, "pin": pin},
    )
    assert ok_pin.status_code == 200
    assert ok_pin.json()["status"] == "RECOVERED"


def test_checkin_and_partner_voucher_redemption(client: TestClient) -> None:
    checkin1 = client.post("/api/rewards/checkin", headers={"X-User-Id": "student_aria"})
    assert checkin1.status_code == 200
    assert checkin1.json()["coins_earned"] >= 15

    checkin_dup = client.post("/api/rewards/checkin", headers={"X-User-Id": "student_aria"})
    assert checkin_dup.status_code == 409

    redeem = client.post(
        "/api/rewards/redeem",
        headers={"X-User-Id": "student_aria"},
        json={"reward_id": "perk_cafe_coffee"},
    )
    assert redeem.status_code == 200
    assert redeem.json()["voucher"]["voucher_code"].startswith("DETECTIVE-CAFE-")

    # Cannot afford Campus Fest VIP (500 coins) after spending 150
    too_expensive = client.post(
        "/api/rewards/redeem",
        headers={"X-User-Id": "student_aria"},
        json={"reward_id": "perk_fest_vip"},
    )
    assert too_expensive.status_code == 400

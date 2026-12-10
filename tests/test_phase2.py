"""Phase 2 unit tests: 4-agent pipeline, spatiotemporal math, anti-leak guardrails, and offline fallbacks."""

from __future__ import annotations

import json

import pytest

from backend.agents import (
    compute_hybrid_match_score,
    cosine_similarity,
    run_coordinator_agent,
    run_detective_evaluation,
    run_intake_agent,
    run_matchmaker_agent,
    sanitize_detective_question,
    spatial_proximity_score,
    temporal_plausibility_score,
)
from backend.database import get_connection


def test_cosine_similarity_and_spatial_decay() -> None:
    assert cosine_similarity([1.0, 0.0, 1.0], [1.0, 0.0, 1.0]) == pytest.approx(1.0, abs=1e-5)
    assert cosine_similarity([1.0, 0.0], [0.0, 1.0]) == pytest.approx(0.0, abs=1e-5)
    assert cosine_similarity([], [1.0]) == 0.0

    same_spot = spatial_proximity_score(28.5450, 77.1926, 28.5450, 77.1926)
    nearby = spatial_proximity_score(28.5450, 77.1926, 28.5462, 77.1938)
    far_away = spatial_proximity_score(28.5450, 77.1926, 28.5422, 77.1955)
    assert same_spot == pytest.approx(1.0, abs=1e-5)
    assert 0.5 < nearby < 1.0
    assert far_away < nearby


def test_temporal_plausibility_and_impossible_timeline_penalty() -> None:
    # Impossible: found 3 hours BEFORE lost
    impossible = temporal_plausibility_score("2026-12-10T12:00:00Z", "2026-12-10T09:00:00Z")
    assert impossible == 0.0

    # Found 2 hours after lost (ideal <= 48h)
    plausible = temporal_plausibility_score("2026-12-10T10:00:00Z", "2026-12-10T12:00:00Z")
    assert plausible >= 0.95

    # Found 7 days later (decayed)
    stale = temporal_plausibility_score("2026-12-01T10:00:00Z", "2026-12-08T10:00:00Z")
    assert 0.05 <= stale < 0.5

    hybrid = compute_hybrid_match_score(0.9, 0.8, 1.0)
    assert hybrid["hybrid_score"] == pytest.approx(89.0, abs=0.1)


def test_intake_agent_pii_and_trait_split(temp_db: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    conn = get_connection(temp_db)
    try:
        res_id = run_intake_agent(
            conn,
            item_id="item_id_1",
            title="University Student ID Card",
            description="Blue student id card found near Main Library desk with roll number 2026CS44",
            zone_name="Main Library",
            event_timestamp="2026-12-10T10:00:00Z",
            hidden_clue="hologram sticker on corner",
        )
        assert res_id.has_sensitive_pii is True
        assert res_id.category == "ID & Cards"
        assert len(res_id.public_traits) >= 1
        assert any("hologram" in t.lower() for t in res_id.hidden_traits)
    finally:
        conn.close()


def test_anti_leak_guardrail() -> None:
    hidden = ["Lightning bolt pikachu sticker", "Engraved initials AV99"]
    leaky_q = "Can you confirm if your case has a pikachu sticker or AV99 engraved?"
    sanitized = sanitize_detective_question(leaky_q, hidden)
    assert "pikachu" not in sanitized.lower()
    assert "av99" not in sanitized.lower()
    assert "without giving clues" in sanitized.lower()

    clean_q = "Describe any unique sticker or custom engraving on the charging case."
    assert sanitize_detective_question(clean_q, hidden) == clean_q


def test_gemini_api_key_failure_falls_back_cleanly(temp_db: str, monkeypatch: pytest.MonkeyPatch) -> None:
    import httpx
    import backend.agents as agents_mod

    monkeypatch.setenv("GEMINI_API_KEY", "invalid-key-for-test")

    class _BrokenModels:
        def generate_content(self, **_kwargs):
            raise httpx.ConnectError("Simulated API key / network failure")

        def embed_content(self, **_kwargs):
            raise httpx.ConnectError("Simulated embedding API failure")

    class _BrokenClient:
        models = _BrokenModels()

    monkeypatch.setattr(agents_mod, "_get_genai_client", lambda: _BrokenClient())

    conn = get_connection(temp_db)
    try:
        intake = run_intake_agent(
            conn,
            item_id="fallback_item",
            title="Silver MacBook Charger",
            description="Lost Apple 67W USB-C charger near Main Library",
            zone_name="Main Library",
            event_timestamp="2026-12-10T10:00:00Z",
        )
        assert intake.category == "Electronics"
        logs = conn.execute("SELECT status FROM agent_logs WHERE agent_name = 'intake_agent'").fetchall()
        assert any(r["status"] == "FALLBACK" for r in logs)
    finally:
        conn.close()


def test_end_to_end_match_detective_and_coordinator(temp_db: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    conn = get_connection(temp_db)
    try:
        # Insert a LOST AirPods Pro by student_aria and FOUND AirPods Pro by student_rohan
        lost_intake = run_intake_agent(
            conn,
            item_id="lost_airpods",
            title="Apple AirPods Pro 2nd Gen",
            description="White wireless earbuds in charging case lost near Student Union",
            zone_name="Student Union",
            event_timestamp="2026-12-10T09:00:00Z",
            hidden_clue="neon lightning sticker, engraved AV",
        )
        conn.execute(
            """
            INSERT INTO items
            (id, reporter_id, item_type, title, description, zone_id, event_timestamp, category, brand,
             primary_color, secondary_color, ocr_text, condition, public_traits_json, hidden_traits_json,
             has_sensitive_pii, bounty_coins, bounty_tag, status, created_at)
            VALUES (?, 'student_aria', 'lost', 'Apple AirPods Pro 2nd Gen',
                    'White wireless earbuds in charging case lost near Student Union',
                    'student_union', '2026-12-10T09:00:00Z', ?, ?, ?, ?, ?, ?, ?, ?, ?, 150, 'Coffee Bounty', 'OPEN', '2026-12-10T09:05:00Z')
            """,
            (
                "lost_airpods",
                lost_intake.category,
                lost_intake.brand,
                lost_intake.primary_color,
                lost_intake.secondary_color,
                lost_intake.ocr_text,
                lost_intake.condition,
                json.dumps(lost_intake.public_traits),
                json.dumps(lost_intake.hidden_traits),
                int(lost_intake.has_sensitive_pii),
            ),
        )

        found_intake = run_intake_agent(
            conn,
            item_id="found_airpods",
            title="White Apple AirPods Pro Case",
            description="Found wireless earbuds charging case on Student Union bench",
            zone_name="Student Union",
            event_timestamp="2026-12-10T10:30:00Z",
            hidden_clue="neon lightning sticker, engraved AV",
        )
        conn.execute(
            """
            INSERT INTO items
            (id, reporter_id, item_type, title, description, zone_id, event_timestamp, category, brand,
             primary_color, secondary_color, ocr_text, condition, public_traits_json, hidden_traits_json,
             has_sensitive_pii, bounty_coins, bounty_tag, status, created_at)
            VALUES (?, 'student_rohan', 'found', 'White Apple AirPods Pro Case',
                    'Found wireless earbuds charging case on Student Union bench',
                    'student_union', '2026-12-10T10:30:00Z', ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, '', 'OPEN', '2026-12-10T10:35:00Z')
            """,
            (
                "found_airpods",
                found_intake.category,
                found_intake.brand,
                found_intake.primary_color,
                found_intake.secondary_color,
                found_intake.ocr_text,
                found_intake.condition,
                json.dumps(found_intake.public_traits),
                json.dumps(found_intake.hidden_traits),
                int(found_intake.has_sensitive_pii),
            ),
        )

        matches = run_matchmaker_agent(conn, "found_airpods")
        assert len(matches) == 1
        match_id = matches[0]["id"]
        assert matches[0]["hybrid_score"] >= 65.0

        # Detective wrong attempt #1 -> FOLLOW_UP, wrong attempt #2 -> LOCKED
        r1 = run_detective_evaluation(
            conn, match_id, "sess_bad", "it has a blue floral pattern", found_intake.hidden_traits, 1, "AirPods Pro"
        )
        assert r1["decision"] == "FOLLOW_UP"
        r2 = run_detective_evaluation(
            conn, match_id, "sess_bad", "maybe red stripes?", found_intake.hidden_traits, 2, "AirPods Pro"
        )
        assert r2["decision"] == "LOCKED"

        # Detective accurate answer -> APPROVED + Coordinator payout
        r_ok = run_detective_evaluation(
            conn, match_id, "sess_ok", "It has a neon lightning sticker and engraved AV", found_intake.hidden_traits, 1, "AirPods Pro"
        )
        assert r_ok["decision"] == "APPROVED"
        assert r_ok["confidence_score"] >= 80.0

        rohan_before = conn.execute("SELECT coins, streak_days, verified_returns FROM users WHERE id = 'student_rohan'").fetchone()
        recovery = run_coordinator_agent(conn, match_id)
        assert len(recovery["handover_pin"]) == 6
        assert recovery["mystery_perk_code"].startswith("DETECTIVE-")
        assert recovery["awarded_coins"] > 250  # includes streak multiplier + 150 bounty

        rohan_after = conn.execute("SELECT coins, streak_days, verified_returns FROM users WHERE id = 'student_rohan'").fetchone()
        assert rohan_after["coins"] == rohan_before["coins"] + recovery["awarded_coins"]
        assert rohan_after["streak_days"] == rohan_before["streak_days"] + 1
        assert rohan_after["verified_returns"] == rohan_before["verified_returns"] + 1
    finally:
        conn.close()

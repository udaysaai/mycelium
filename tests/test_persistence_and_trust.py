"""
Tests for v0.4.0 SQLite Persistence across Registry Reload and TrustEngine Scoring.
"""

from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient

import server.models.database as db_mod
from server.app import app, agents_db, cache_invalidate
from trust.engine import TrustEngine, TrustRecord


def test_sqlite_persistence_survives_reload(tmp_path, monkeypatch):
    """Agent registrations and request-count updates survive a simulated registry reload."""
    monkeypatch.setattr(db_mod, "DB_PATH", tmp_path / "persist_test.db")
    db_mod.init_db()
    agents_db.clear()
    cache_invalidate()

    # 1. Register an agent and update stats
    with TestClient(app) as client:
        resp = client.post(
            "/api/v1/agents/register",
            json={
                "agent_id": "persist-agent-01",
                "name": "PersistentWorker",
                "description": "Handles persistent ledger verification.",
                "endpoint": "http://127.0.0.1:9999",
                "capabilities": [{"name": "verify", "description": "Verify ledger"}],
                "tags": ["ledger"],
            },
        )
        assert resp.status_code == 200

        # Simulate a successful relayed message through /api/v1/messages/send
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = {"status": "ok", "outputs": {"verified": True}}

        mock_http = MagicMock()
        mock_http.__aenter__ = AsyncMock(return_value=mock_http)
        mock_http.__aexit__ = AsyncMock(return_value=None)
        mock_http.post = AsyncMock(return_value=mock_response)

        with patch("httpx.AsyncClient", return_value=mock_http):
            send_resp = client.post(
                "/api/v1/messages/send",
                json={
                    "envelope": {"from_agent": "caller", "to_agent": "persist-agent-01"},
                    "payload": {"capability": "verify", "inputs": {}},
                },
            )
            assert send_resp.status_code == 200

    # 2. Wipe in-memory state to simulate full server restart / reload
    agents_db.clear()
    assert "persist-agent-01" not in agents_db

    # 3. Reload from SQLite via app lifespan
    with TestClient(app) as reloaded_client:
        get_resp = reloaded_client.get("/api/v1/agents/persist-agent-01")
        assert get_resp.status_code == 200
        data = get_resp.json()
        assert data["agent_id"] == "persist-agent-01"
        assert data["name"] == "PersistentWorker"
        assert data["total_requests_served"] == 1
        assert data["trust_score"] > 0.0


def test_trust_engine_deterministic_scoring():
    """TrustEngine computes deterministic scores and levels from interaction history."""
    engine = TrustEngine()
    registered_at = datetime.now(timezone.utc) - timedelta(days=45)

    # Empty history -> new, 0.0
    empty = engine.calculate_trust("agent-x", registered_at)
    assert empty["trust_score"] == 0.0
    assert empty["level"] == "new"

    # Record 10 consistent successful interactions with rating 5.0
    for _ in range(10):
        engine.record_interaction(
            TrustRecord(
                from_agent="client-1",
                to_agent="agent-x",
                capability_used="verify",
                success=True,
                response_time_ms=12.0,
                rating=5.0,
            )
        )

    score_a = engine.calculate_trust("agent-x", registered_at)
    score_b = engine.calculate_trust("agent-x", registered_at)
    assert score_a["trust_score"] == score_b["trust_score"]
    assert score_a["trust_score"] > 3.5
    assert score_a["level"] in {"trusted", "legendary"}
    assert score_a["total_interactions"] == 10

    # Record failures -> score must drop deterministically
    for _ in range(10):
        engine.record_interaction(
            TrustRecord(
                from_agent="client-1",
                to_agent="agent-x",
                capability_used="verify",
                success=False,
                response_time_ms=250.0,
                rating=1.0,
            )
        )

    degraded = engine.calculate_trust("agent-x", registered_at)
    assert degraded["trust_score"] < score_a["trust_score"]
    assert degraded["total_interactions"] == 20

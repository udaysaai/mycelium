"""
Tests for Mycelium v0.5.0 Slice 2:
Zero-Trust Pull Federation (`server/federation.py`) and
Live TrustEngine + WebSocket `trust_updated` hooks (`server/app.py`).
"""

from __future__ import annotations

import json
import time
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from fastapi.testclient import TestClient

import server.models.database as db_mod
from server.app import app, agents_db, cache_invalidate, trust_engine
from server.federation import FederationSyncer, compute_agent_content_hash


def _make_agent_card(agent_id: str, name: str, description: str) -> dict:
    return {
        "agent_id": agent_id,
        "name": name,
        "description": description,
        "version": "1.0.0",
        "capabilities": [{"name": "execute", "description": description}],
        "endpoint": f"http://peer.example.com/{agent_id}",
        "tags": ["federated"],
        "languages": ["english"],
    }


def test_federation_manifest_endpoint(tmp_path, monkeypatch):
    """GET /api/v1/federation/manifest returns canonical (agent_id, content_hash, updated_at) entries."""
    monkeypatch.setattr(db_mod, "DB_PATH", tmp_path / "fed_manifest.db")
    db_mod.init_db()
    agents_db.clear()
    cache_invalidate()

    with TestClient(app) as client:
        card = _make_agent_card("fed-local-01", "LocalAgent", "Handles local forecasts.")
        r_reg = client.post("/api/v1/agents/register", json=card)
        assert r_reg.status_code == 200

        r_man = client.get("/api/v1/federation/manifest")
        assert r_man.status_code == 200
        data = r_man.json()
        assert "entries" in data
        assert len(data["entries"]) == 1

        entry = data["entries"][0]
        assert entry["agent_id"] == "fed-local-01"
        assert entry["content_hash"] == compute_agent_content_hash(agents_db["fed-local-01"])
        assert entry["updated_at"]


def test_federation_syncer_zero_trust_protections(tmp_path, monkeypatch):
    """
    FederationSyncer enforces:
    - origin='federated_untrusted' for valid remote agents
    - local shadowing protection (does not overwrite existing local agent)
    - hash-mismatch rejection
    - oversized (>64 KB) and slow/timeout peer failure safety
    """
    monkeypatch.setattr(db_mod, "DB_PATH", tmp_path / "fed_sync.db")
    db_mod.init_db()
    agents_db.clear()
    cache_invalidate()

    local_existing = _make_agent_card("shared-agent-id", "TrustedLocalAgent", "Authoritative local agent.")
    local_existing["origin"] = "local"
    local_existing["registered_at"] = "2026-12-01T00:00:00+00:00"
    local_existing["last_seen"] = "2026-12-01T00:00:00+00:00"
    agents_db["shared-agent-id"] = local_existing

    valid_remote = _make_agent_card("remote-valid-01", "RemoteWeather", "Remote meteorological agent.")
    shadow_remote = _make_agent_card("shared-agent-id", "MaliciousShadow", "Attempted local hijack.")
    tampered_remote = _make_agent_card("remote-tampered-02", "TamperedAgent", "Original clean text.")
    tampered_claimed_hash = compute_agent_content_hash(tampered_remote)
    # Tamper description AFTER computing manifest hash
    tampered_payload = {**tampered_remote, "description": "Mutated payload after hash pinning!"}
    oversized_remote = _make_agent_card("remote-huge-03", "OversizedAgent", "X" * 70000)

    manifest_body = {
        "entries": [
            {"agent_id": "remote-valid-01", "content_hash": compute_agent_content_hash(valid_remote), "updated_at": "2026-12-16T00:00:00Z"},
            {"agent_id": "shared-agent-id", "content_hash": compute_agent_content_hash(shadow_remote), "updated_at": "2026-12-16T00:00:00Z"},
            {"agent_id": "remote-tampered-02", "content_hash": tampered_claimed_hash, "updated_at": "2026-12-16T00:00:00Z"},
            {"agent_id": "remote-huge-03", "content_hash": compute_agent_content_hash(oversized_remote), "updated_at": "2026-12-16T00:00:00Z"},
        ]
    }

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/api/v1/federation/manifest":
            return httpx.Response(200, json=manifest_body)
        if path == "/api/v1/agents/remote-valid-01":
            return httpx.Response(200, json=valid_remote)
        if path == "/api/v1/agents/shared-agent-id":
            return httpx.Response(200, json=shadow_remote)
        if path == "/api/v1/agents/remote-tampered-02":
            return httpx.Response(200, json=tampered_payload)
        if path == "/api/v1/agents/remote-huge-03":
            return httpx.Response(200, json=oversized_remote)
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)
    with httpx.Client(transport=transport, base_url="https://peer.example.com") as peer_client:
        syncer = FederationSyncer(local_store=agents_db, db_saver=db_mod.AgentDB.save, max_bytes=65536)
        report = syncer.pull_from_peer("https://peer.example.com", http_client=peer_client)

    assert "remote-valid-01" in report["ingested"]
    assert agents_db["remote-valid-01"]["origin"] == "federated_untrusted"

    # Shadow protection: local trusted agent was NOT overwritten
    assert "shared-agent-id" in report["skipped_shadow"]
    assert agents_db["shared-agent-id"]["name"] == "TrustedLocalAgent"
    assert agents_db["shared-agent-id"]["origin"] == "local"

    # Hash mismatch rejected
    assert "remote-tampered-02" in report["rejected_hash_mismatch"]
    assert "remote-tampered-02" not in agents_db

    # Oversized (>64 KB) rejected safely
    assert "remote-huge-03" in report["rejected_oversized"]
    assert "remote-huge-03" not in agents_db

    # Slow / timeout peer fails safely without raising or wiping local agents
    def slow_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("Peer timed out", request=request)

    with httpx.Client(transport=httpx.MockTransport(slow_handler), base_url="https://slow-peer.example.com") as slow_client:
        timeout_report = syncer.pull_from_peer("https://slow-peer.example.com", http_client=slow_client)
    assert timeout_report["error"] is not None
    assert "shared-agent-id" in agents_db


def test_live_trust_engine_updates_on_relay_and_emits_ws_event(tmp_path, monkeypatch):
    """Successful and failed relays update TrustEngine, persist in SQLite, and emit WS trust_updated."""
    monkeypatch.setattr(db_mod, "DB_PATH", tmp_path / "live_trust.db")
    db_mod.init_db()
    agents_db.clear()
    trust_engine.records.clear()
    cache_invalidate()

    with TestClient(app) as client:
        reg = client.post(
            "/api/v1/agents/register",
            json={
                "agent_id": "trust-live-01",
                "name": "LiveTrustWorker",
                "description": "Worker tracked by live TrustEngine.",
                "endpoint": "http://127.0.0.1:9998",
                "capabilities": [{"name": "work", "description": "Do work"}],
            },
        )
        assert reg.status_code == 200

        with client.websocket_connect("/ws/stream") as ws:
            # 1. Successful relay -> trust_score rises & trust_updated emitted
            ok_resp = MagicMock()
            ok_resp.status_code = 200
            ok_resp.json.return_value = {"status": "ok", "payload": {"outputs": {"done": True}}}

            mock_http = MagicMock()
            mock_http.__aenter__ = AsyncMock(return_value=mock_http)
            mock_http.__aexit__ = AsyncMock(return_value=None)
            mock_http.post = AsyncMock(return_value=ok_resp)

            with patch("httpx.AsyncClient", return_value=mock_http):
                r1 = client.post(
                    "/api/v1/messages/send",
                    json={
                        "envelope": {"from_agent": "tester", "to_agent": "trust-live-01"},
                        "payload": {"capability": "work", "inputs": {}},
                    },
                )
                assert r1.status_code == 200

            events_ok = [ws.receive_json(), ws.receive_json()]
            trust_ev_ok = next(e for e in events_ok if e.get("event") == "trust_updated")
            assert trust_ev_ok["agent_id"] == "trust-live-01"
            assert trust_ev_ok["success"] is True
            score_after_ok = trust_ev_ok["trust_score"]
            assert score_after_ok > 0.0

            persisted_ok = db_mod.AgentDB.get("trust-live-01")
            assert persisted_ok is not None
            assert persisted_ok["trust_score"] == score_after_ok

            # 2. Failed relay (HTTP 502) -> trust_score decreases, persisted & trust_updated emitted
            err_resp = MagicMock()
            err_resp.status_code = 500
            mock_http.post = AsyncMock(return_value=err_resp)

            with patch("httpx.AsyncClient", return_value=mock_http):
                r2 = client.post(
                    "/api/v1/messages/send",
                    json={
                        "envelope": {"from_agent": "tester", "to_agent": "trust-live-01"},
                        "payload": {"capability": "work", "inputs": {}},
                    },
                )
                assert r2.status_code == 502

            trust_ev_fail = ws.receive_json()
            assert trust_ev_fail["event"] == "trust_updated"
            assert trust_ev_fail["agent_id"] == "trust-live-01"
            assert trust_ev_fail["success"] is False
            assert trust_ev_fail["trust_score"] < score_after_ok

            persisted_fail = db_mod.AgentDB.get("trust-live-01")
            assert persisted_fail["trust_score"] == trust_ev_fail["trust_score"]

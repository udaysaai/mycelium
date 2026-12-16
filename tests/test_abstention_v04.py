"""
Tests for v0.4.0 Out-of-Domain Abstention & Calibration.
"""

import pytest
from fastapi.testclient import TestClient

from server.app import app, agents_db, cache_invalidate
import server.models.database as db_mod


@pytest.fixture(scope="module")
def client(tmp_path_factory):
    tmp_path = tmp_path_factory.mktemp("abstention_db")
    mp = pytest.MonkeyPatch()
    mp.setattr(db_mod, "DB_PATH", tmp_path / "test_abstention.db")
    db_mod.init_db()
    with TestClient(app) as c:
        agents_db.clear()
        cache_invalidate()
        # Register domain agents: weather, forex, crypto
        domain_agents = [
            {
                "agent_id": "test-weather-v04",
                "name": "WeatherForecastAgent",
                "description": "Provides real-time weather forecasts, temperature, humidity, and rain alerts.",
                "capabilities": [
                    {
                        "name": "get_weather",
                        "description": "Get current weather and temperature forecast for a city",
                    }
                ],
                "tags": ["weather", "forecast", "climate"],
            },
            {
                "agent_id": "test-forex-v04",
                "name": "ForexConverterAgent",
                "description": "Converts currencies like USD, EUR, GBP, and JPY using live foreign exchange rates.",
                "capabilities": [
                    {
                        "name": "convert_currency",
                        "description": "Convert dollars to euros or other foreign currencies",
                    }
                ],
                "tags": ["forex", "currency", "finance"],
            },
            {
                "agent_id": "test-crypto-v04",
                "name": "CryptoPriceAgent",
                "description": "Tracks Bitcoin, Ethereum, and cryptocurrency market prices and 24h volume.",
                "capabilities": [
                    {
                        "name": "get_crypto_price",
                        "description": "Fetch live cryptocurrency prices in USD",
                    }
                ],
                "tags": ["crypto", "bitcoin", "blockchain"],
            },
        ]
        for agent in domain_agents:
            resp = c.post("/api/v1/agents/register", json=agent)
            assert resp.status_code == 200
        yield c
        for agent in domain_agents:
            c.delete(f"/api/v1/agents/{agent['agent_id']}")
        cache_invalidate()
    mp.undo()


def test_out_of_domain_abstention_api(client):
    """Unrelated prompt with min_score=0.35 must abstain instead of forcing a match."""
    resp = client.get(
        "/api/v1/agents/discover",
        params={"q": "bake a chocolate sourdough cake", "min_score": 0.35, "semantic": True},
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["agents"] == []
    assert data["abstained"] is True
    assert data["status"] == "abstained"


def test_in_domain_match_api(client):
    """Valid in-domain query must match and report abstained=False and status='matched'."""
    resp = client.get(
        "/api/v1/agents/discover",
        params={"q": "convert dollars to euros", "min_score": 0.35, "semantic": True},
    )
    assert resp.status_code == 200
    data = resp.json()
    assert len(data["agents"]) >= 1
    assert data["agents"][0]["agent_id"] == "test-forex-v04"
    assert data["abstained"] is False
    assert data["status"] == "matched"


def test_semantic_engine_min_score_parameter(client):
    """SemanticSearchEngine.search should accept min_score and filter below threshold."""
    import server.app as app_mod
    from mycelium.discovery.semantic import SemanticSearchEngine

    engine = app_mod.semantic_engine
    if engine is None:
        # Lightweight in-memory collection fallback when host paging file blocks DLLs;
        # directly exercises SemanticSearchEngine.search() distance-to-similarity & min_score logic.
        class _DummyVec:
            def __init__(self, val):
                self._val = val

            def tolist(self):
                return self._val

        class _DeterministicEmbedder:
            def encode(self, text: str):
                t = text.lower()
                if any(k in t for k in ("dollar", "euro", "forex", "currency")):
                    return _DummyVec([1.0, 0.0])
                return _DummyVec([0.0, 1.0])

        class _InMemoryCollection:
            def count(self):
                return 1

            def query(self, query_embeddings, n_results, where=None, include=None):
                qvec = query_embeddings[0]
                # Cosine distance = 1 - dot([1, 0], qvec)
                dist = 1.0 - float(qvec[0])
                return {
                    "ids": [["test-forex-v04"]],
                    "distances": [[dist]],
                    "metadatas": [[{"name": "ForexConverterAgent", "trust_score": 0.9}]],
                }

        engine = SemanticSearchEngine.__new__(SemanticSearchEngine)
        engine.model = _DeterministicEmbedder()
        engine.collection = _InMemoryCollection()

    ood = engine.search("book a dentist appointment", limit=5, min_score=0.35)
    assert ood == []

    ind = engine.search("convert dollars to euros", limit=5, min_score=0.35)
    assert len(ind) >= 1
    assert ind[0]["agent_id"] == "test-forex-v04"

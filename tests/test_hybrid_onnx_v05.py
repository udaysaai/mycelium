"""
Tests for Mycelium v0.5.0 Slice 1:
- Hybrid Sparse + Dense RRF Engine
- ONNX INT8 Quantized Embedder & parity
- Local Tiny Cross-Encoder Reranker
"""

from __future__ import annotations

import pytest

from mycelium.discovery.hybrid import HybridRetriever, SparseInvertedIndex


class _MockDenseEngine:
    """
    Deterministic dense engine stub that simulates MiniLM ranking exact opaque
    identifiers poorly while preferring generic domain descriptions.
    """

    def __init__(self):
        self.agents: dict[str, dict] = {}
        self.sparse_index = SparseInvertedIndex()

    @staticmethod
    def _build_agent_text(agent: dict) -> str:
        caps = ", ".join(
            f"{c.get('name', '')}: {c.get('description', '')}"
            for c in agent.get("capabilities", [])
        )
        tags = ", ".join(agent.get("tags", []))
        return f"Agent name: {agent.get('name', '')} | Description: {agent.get('description', '')} | Capabilities: {caps} | Tags: {tags}"

    def index_agent(self, agent: dict) -> None:
        aid = agent["agent_id"]
        self.agents[aid] = agent
        self.sparse_index.index(
            aid,
            self._build_agent_text(agent),
            metadata={"name": agent.get("name", ""), "trust_score": agent.get("trust_score", 0.0)},
        )

    def remove_agent(self, agent_id: str) -> None:
        self.agents.pop(agent_id, None)
        self.sparse_index.remove(agent_id)

    def search(
        self,
        query: str,
        limit: int = 10,
        min_trust: float = 0.0,
        status_filter: str | None = None,
        min_score: float = 0.0,
    ) -> list[dict]:
        # Simulate pure dense failing on opaque code identifiers and giving low
        # similarity to out-of-domain queries.
        q = query.lower()
        if "cake" in q or "dentist" in q:
            raw = [
                ("agent-generic-http", 0.14),
                ("agent-generic-fx", 0.11),
                ("agent-target-403", 0.09),
                ("agent-target-fx-v2", 0.08),
            ]
        elif "error_code_403_wikimedia" in q:
            # Dense confuses Wikimedia HTTP 403 code with generic web docs
            raw = [
                ("agent-generic-http", 0.34),
                ("agent-wiki-general", 0.31),
                ("agent-target-403", 0.22),
            ]
        elif "fx_usd_inr_v2" in q:
            # Dense puts generic forex agent above exact versioned ID
            raw = [
                ("agent-generic-fx", 0.38),
                ("agent-crypto-usd", 0.29),
                ("agent-target-fx-v2", 0.24),
            ]
        else:
            raw = [("agent-generic-http", 0.55)]

        out = []
        for aid, sim in raw:
            if aid not in self.agents:
                continue
            if min_score > 0.0 and sim < min_score:
                continue
            a = self.agents[aid]
            if a.get("trust_score", 0.0) < min_trust:
                continue
            if status_filter and a.get("status") != status_filter:
                continue
            out.append({
                "agent_id": aid,
                "name": a.get("name", ""),
                "similarity_score": sim,
                "trust_score": a.get("trust_score", 0.0),
            })
        return out[:limit]


def _seed_hybrid_retriever() -> HybridRetriever:
    dense = _MockDenseEngine()
    retriever = HybridRetriever(dense_engine=dense)
    agents = [
        {
            "agent_id": "agent-generic-http",
            "name": "WebProxyAgent",
            "description": "Handles general HTTP status debugging and API calls.",
            "capabilities": [{"name": "http_debug", "description": "Debug web errors"}],
            "tags": ["http", "api"],
            "status": "online",
            "trust_score": 0.9,
        },
        {
            "agent_id": "agent-wiki-general",
            "name": "WikiReaderAgent",
            "description": "Reads Wikipedia encyclopedia summaries.",
            "capabilities": [{"name": "wiki_summary", "description": "Fetch articles"}],
            "tags": ["wiki", "knowledge"],
            "status": "online",
            "trust_score": 0.9,
        },
        {
            "agent_id": "agent-target-403",
            "name": "WikimediaAuthTroubleshooter",
            "description": "Resolves error_code_403_wikimedia User-Agent policy blocks.",
            "capabilities": [{"name": "error_code_403_wikimedia", "description": "Fix 403 blocks"}],
            "tags": ["error_code_403_wikimedia", "wikimedia"],
            "status": "online",
            "trust_score": 0.9,
        },
        {
            "agent_id": "agent-generic-fx",
            "name": "GlobalForexAgent",
            "description": "Converts USD, EUR, GBP currencies.",
            "capabilities": [{"name": "convert_fx", "description": "General currency conversion"}],
            "tags": ["forex", "currency"],
            "status": "online",
            "trust_score": 0.9,
        },
        {
            "agent_id": "agent-crypto-usd",
            "name": "CryptoUSDTracker",
            "description": "Tracks crypto USD pairs.",
            "capabilities": [{"name": "crypto_usd", "description": "Track USD crypto"}],
            "tags": ["crypto", "usd"],
            "status": "online",
            "trust_score": 0.9,
        },
        {
            "agent_id": "agent-target-fx-v2",
            "name": "IndiaForexRateV2",
            "description": "Settlement pipeline fx_usd_inr_v2 for RBI reference rates.",
            "capabilities": [{"name": "fx_usd_inr_v2", "description": "USD to INR v2 feed"}],
            "tags": ["fx_usd_inr_v2", "inr"],
            "status": "online",
            "trust_score": 0.9,
        },
    ]
    for a in agents:
        retriever.index_agent(a)
    return retriever


def test_hybrid_rrf_ranks_exact_identifier_first():
    """Exact code/identifier queries must rank the exact matching agent #1 via RRF."""
    retriever = _seed_hybrid_retriever()

    res_403 = retriever.search("error_code_403_wikimedia", limit=5, min_score=0.20)
    assert len(res_403) >= 1
    assert res_403[0]["agent_id"] == "agent-target-403"
    assert res_403[0]["rrf_score"] > 0

    res_fx = retriever.search("fx_usd_inr_v2", limit=5, min_score=0.20)
    assert len(res_fx) >= 1
    assert res_fx[0]["agent_id"] == "agent-target-fx-v2"


def test_hybrid_rrf_abstains_on_out_of_domain():
    """Hybrid RRF abstains cleanly when both sparse and dense fall below min_score."""
    retriever = _seed_hybrid_retriever()

    ood_cake = retriever.search("bake a chocolate sourdough cake", limit=5, min_score=0.35)
    assert ood_cake == []

    ood_dentist = retriever.search("book a dentist appointment", limit=5, min_score=0.35)
    assert ood_dentist == []


def test_hybrid_rrf_remove_agent_synchronizes_sparse_index():
    """Removing an agent removes it from the sparse index as well as dense."""
    retriever = _seed_hybrid_retriever()
    retriever.remove_agent("agent-target-403")

    res = retriever.search("error_code_403_wikimedia", limit=5, min_score=0.20)
    assert all(r["agent_id"] != "agent-target-403" for r in res)


# ---------------------------------------------------------------------------
# Step 2: ONNX INT8 Embedder & SemanticSearchEngine backend tests
# ---------------------------------------------------------------------------

def test_onnx_int8_embedding_cosine_parity():
    """ONNX INT8 embeddings must achieve >= 0.95 cosine parity with PyTorch float32."""
    from pathlib import Path
    import numpy as np
    from sentence_transformers import SentenceTransformer
    from mycelium.discovery.onnx_embedder import ONNXEmbedder

    onnx_path = Path("models/minilm_int8.onnx")
    assert onnx_path.exists(), "Expected models/minilm_int8.onnx to be exported"

    onnx_emb = ONNXEmbedder(model_path=onnx_path)
    torch_emb = SentenceTransformer("all-MiniLM-L6-v2")

    sample_intents = [
        "What is the temperature forecast for Mumbai tomorrow?",
        "Convert 250 USD dollars to EUR euros",
        "Resolve error_code_403_wikimedia User-Agent block",
        "Check live Bitcoin and Ethereum market prices",
    ]
    v_onnx = onnx_emb.encode(sample_intents)
    v_torch = torch_emb.encode(sample_intents, normalize_embeddings=True)

    for i, intent in enumerate(sample_intents):
        cos_sim = float(np.dot(v_onnx[i], v_torch[i]))
        assert cos_sim >= 0.95, f"Low parity ({cos_sim:.4f}) for {intent!r}"


def test_semantic_engine_auto_fallback_when_onnx_missing(tmp_path):
    """SemanticSearchEngine falls back to SentenceTransformer when ONNX file is missing."""
    from mycelium.discovery.semantic import SemanticSearchEngine

    missing_onnx = tmp_path / "does_not_exist.onnx"
    engine = SemanticSearchEngine(
        collection_name="test_fallback_v05",
        backend="auto",
        onnx_model_path=str(missing_onnx),
    )
    assert engine.backend_name == "torch"
    assert hasattr(engine.model, "encode")


# ---------------------------------------------------------------------------
# Step 3: CrossEncoderReranker & /api/v1/agents/discover hybrid/rerank tests
# ---------------------------------------------------------------------------

def test_cross_encoder_reranker_execution_and_disabled_fallback():
    """CrossEncoderReranker scores top-K candidates when enabled and is a no-op when disabled."""
    from mycelium.discovery.reranker import CrossEncoderReranker

    candidates = [
        {"agent_id": "a1", "name": "WeatherWatch", "description": "Generic storm radar", "similarity_score": 0.50},
        {"agent_id": "a2", "name": "ForexConverter", "description": "Converts USD dollars to EUR euros accurately", "similarity_score": 0.45},
        {"agent_id": "a3", "name": "MusicPlayer", "description": "Plays MP3 playlists", "similarity_score": 0.40},
    ]

    # Disabled fallback preserves exact original order
    disabled = CrossEncoderReranker(enabled=False)
    out_disabled = disabled.rerank("convert dollars to euros", candidates, top_k=5)
    assert [c["agent_id"] for c in out_disabled] == ["a1", "a2", "a3"]

    # Enabled reranker promotes the relevant forex agent over WeatherWatch
    reranker = CrossEncoderReranker(enabled=True)
    out_reranked = reranker.rerank("convert dollars to euros", candidates, top_k=2)
    assert out_reranked[0]["agent_id"] == "a2"
    assert "rerank_score" in out_reranked[0]
    # Only top_k=2 candidates were reranked; a3 stays at index 2
    assert out_reranked[2]["agent_id"] == "a3"


def test_api_discover_hybrid_and_rerank_params(tmp_path, monkeypatch):
    """GET /api/v1/agents/discover accepts hybrid and rerank query flags."""
    from fastapi.testclient import TestClient
    import server.models.database as db_mod
    from server.app import app, agents_db, cache_invalidate

    monkeypatch.setattr(db_mod, "DB_PATH", tmp_path / "test_v05_api.db")
    db_mod.init_db()
    agents_db.clear()
    cache_invalidate()

    with TestClient(app) as client:
        client.post(
            "/api/v1/agents/register",
            json={
                "agent_id": "v05-api-403",
                "name": "WikimediaAuthTroubleshooter",
                "description": "Resolves error_code_403_wikimedia User-Agent policy blocks.",
                "capabilities": [{"name": "error_code_403_wikimedia", "description": "Fix 403 error"}],
                "tags": ["error_code_403_wikimedia"],
            },
        )
        client.post(
            "/api/v1/agents/register",
            json={
                "agent_id": "v05-api-weather",
                "name": "WeatherForecastAgent",
                "description": "Weather temperature forecast and rain alerts.",
                "capabilities": [{"name": "get_weather", "description": "Weather forecast"}],
                "tags": ["weather"],
            },
        )

        r_hybrid = client.get(
            "/api/v1/agents/discover",
            params={"q": "error_code_403_wikimedia", "hybrid": True, "rerank": False, "min_score": 0.20},
        )
        assert r_hybrid.status_code == 200
        d_hybrid = r_hybrid.json()
        assert d_hybrid["status"] == "matched"
        assert d_hybrid["abstained"] is False
        assert d_hybrid["agents"][0]["agent_id"] == "v05-api-403"
        assert d_hybrid["hybrid_enabled"] is True
        assert d_hybrid["reranked"] is False

        r_rerank = client.get(
            "/api/v1/agents/discover",
            params={"q": "temperature forecast", "hybrid": True, "rerank": True, "min_score": 0.20},
        )
        assert r_rerank.status_code == 200
        d_rerank = r_rerank.json()
        assert d_rerank["status"] == "matched"
        assert d_rerank["reranked"] is True
        assert d_rerank["agents"][0]["agent_id"] == "v05-api-weather"



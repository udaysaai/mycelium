"""
🍄 Mycelium Registry Server v0.2.0
"""
from __future__ import annotations
import time
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Optional

from fastapi import Depends, FastAPI, HTTPException, Query, WebSocket, WebSocketDisconnect
from security.auth import verify_api_key
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
from server.models.database import AgentDB, init_db
from server.federation import FederationSyncer, build_federation_manifest
from trust.engine import TrustEngine, TrustRecord

# ============================================================
# GLOBALS
# ============================================================

agents_db: dict[str, dict] = {}
messages_queue: list[dict] = []
semantic_engine = None
hybrid_retriever = None
reranker_engine = None
SEMANTIC_ENABLED = False
trust_engine = TrustEngine()

# Query result cache
_query_cache: dict[str, list] = {}
_CACHE_MAX_SIZE = 500


# ============================================================
# WEBSOCKET CONNECTION MANAGER
# ============================================================

class ConnectionManager:
    def __init__(self):
        self.active_connections: list[WebSocket] = []

    async def connect(self, websocket: WebSocket):
        await websocket.accept()
        self.active_connections.append(websocket)

    def disconnect(self, websocket: WebSocket):
        self.active_connections.remove(websocket)

    async def broadcast_json(self, message: dict):
        for connection in self.active_connections:
            try:
                await connection.send_json(message)
            except:
                pass

ws_manager = ConnectionManager()



# ============================================================
# CACHE HELPERS
# ============================================================

def cache_get(
    query: str,
    limit: int,
    min_score: float = 0.0,
    min_trust: float = 0.0,
    capability: Optional[str] = None,
    tags: Optional[str] = None,
    hybrid: bool = True,
    rerank: bool = False,
) -> list | None:
    key = (
        f"{query.lower().strip()}:{limit}:{min_score}:{min_trust}:"
        f"{capability or ''}:{tags or ''}:{hybrid}:{rerank}"
    )
    return _query_cache.get(key)


def cache_set(
    query: str,
    limit: int,
    results: list,
    min_score: float = 0.0,
    min_trust: float = 0.0,
    capability: Optional[str] = None,
    tags: Optional[str] = None,
    hybrid: bool = True,
    rerank: bool = False,
):
    global _query_cache
    if len(_query_cache) >= _CACHE_MAX_SIZE:
        oldest_key = next(iter(_query_cache))
        del _query_cache[oldest_key]
    key = (
        f"{query.lower().strip()}:{limit}:{min_score}:{min_trust}:"
        f"{capability or ''}:{tags or ''}:{hybrid}:{rerank}"
    )
    _query_cache[key] = results


def cache_invalidate():
    global _query_cache
    _query_cache = {}


# ============================================================
# STARTUP / SHUTDOWN
# ============================================================

@asynccontextmanager
async def lifespan(app: FastAPI):
    """Initialize heavy resources ONCE at startup."""
    global semantic_engine, hybrid_retriever, reranker_engine, SEMANTIC_ENABLED

    print("\n🍄 Starting Mycelium Registry Server...\n")

    if semantic_engine is None:
        try:
            from mycelium.discovery.semantic import SemanticSearchEngine
            from mycelium.discovery.hybrid import HybridRetriever
            from mycelium.discovery.reranker import CrossEncoderReranker

            semantic_engine = SemanticSearchEngine()
            hybrid_retriever = HybridRetriever(dense_engine=semantic_engine)
            reranker_engine = CrossEncoderReranker(enabled=True, rerank_k=5)
            SEMANTIC_ENABLED = True
            print(f"✅ Semantic search enabled (backend={semantic_engine.backend_name})")
        except Exception as e:
            semantic_engine = None
            hybrid_retriever = None
            reranker_engine = None
            SEMANTIC_ENABLED = False
            print(f"⚠️ Semantic search disabled: {e}")

    # Restore agents from persistent SQLite storage
    # Restore agents from persistent SQLite storage
    init_db()
    saved_agents = AgentDB.list_all(limit=100000)
    for a in saved_agents:
        agents_db[a["agent_id"]] = a
        if SEMANTIC_ENABLED and semantic_engine:
            try:
                semantic_engine.index_agent(a)
            except Exception:
                pass
    print(f"💾 SQLite persistence active: {len(saved_agents)} agents loaded from database.")

    yield

    print("👋 Registry shutting down.")


# ============================================================
# APP
# ============================================================

app = FastAPI(
    title="🍄 Mycelium Registry",
    description="The networking protocol for AI agents.",
    version="0.2.0",
    docs_url="/docs",
    redoc_url="/redoc",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


# ============================================================
# MODELS
# ============================================================

class RegisterRequest(BaseModel):
    agent_id: str
    name: str
    description: str
    version: str = "0.1.0"
    author: Optional[str] = None
    capabilities: list[dict] = []
    endpoint: Optional[str] = None
    pricing: dict = {
        "model": "free",
        "amount": 0.0,
        "currency": "USD"
    }
    languages: list[str] = ["english"]
    tags: list[str] = []
    trust_score: float = 0.0
    total_requests_served: int = 0
    success_rate: float = 0.0
    avg_response_time_ms: Optional[float] = None
    registered_at: Optional[str] = None
    last_seen: Optional[str] = None
    status: str = "online"
    protocol_version: str = "0.1.0"
    origin: str = "local"


class MessageRequest(BaseModel):
    envelope: dict
    payload: dict = {}
    meta: dict = {}
    auth: dict = {}


# ============================================================
# ROUTES — REGISTRATION
# ============================================================

@app.post("/api/v1/agents/register", dependencies=[Depends(verify_api_key)])
async def register_agent(agent: RegisterRequest):
    """Register a new agent on the Mycelium network."""
    agent_data = agent.model_dump()
    agent_data["registered_at"] = datetime.now(
        timezone.utc
    ).isoformat()
    agent_data["last_seen"] = datetime.now(
        timezone.utc
    ).isoformat()
    agent_data["status"] = "online"

    agents_db[agent.agent_id] = agent_data
    AgentDB.save(agent_data)

    # Index in semantic engine
    if SEMANTIC_ENABLED and semantic_engine:
        semantic_engine.index_agent(agent_data)
        print(f"🧠 Indexed: {agent.name}")

    # Invalidate cache — new agent added
    cache_invalidate()

    return {
        "status": "registered",
        "agent_id": agent.agent_id,
        "message": f"Agent '{agent.name}' registered! 🍄",
        "total_agents_on_network": len(agents_db),
        "semantic_indexed": SEMANTIC_ENABLED,
    }


@app.delete("/api/v1/agents/{agent_id}", dependencies=[Depends(verify_api_key)])
async def deregister_agent(agent_id: str):
    """Remove an agent from the network."""
    if agent_id not in agents_db:
        raise HTTPException(
            status_code=404,
            detail="Agent not found"
        )

    name = agents_db[agent_id]["name"]
    del agents_db[agent_id]
    AgentDB.delete(agent_id)

    # Remove from semantic index
    if SEMANTIC_ENABLED and semantic_engine:
        semantic_engine.remove_agent(agent_id)

    # Invalidate cache
    cache_invalidate()

    return {
        "status": "deregistered",
        "message": f"Agent '{name}' removed."
    }


# ============================================================
# ROUTES — DISCOVERY
# ============================================================

@app.get("/api/v1/agents")
async def list_agents(
    limit: int = Query(default=50, le=200),
    status: Optional[str] = Query(default=None),
):
    """List all agents on the network."""
    agents = list(agents_db.values())

    if status:
        agents = [
            a for a in agents
            if a.get("status") == status
        ]

    return {
        "agents": agents[:limit],
        "total": len(agents[:limit]),
        "network_size": len(agents_db),
    }

@app.get("/api/v1/discover", include_in_schema=False)
async def discover_alias(
    q: str = Query(..., description="Search query"),
    capability: Optional[str] = Query(default=None),
    tags: Optional[str] = Query(default=None),
    min_trust: float = Query(default=0.0),
    min_score: float = Query(default=0.20, ge=0.0, le=1.0),
    limit: int = Query(default=10, le=50),
    semantic: bool = Query(default=True),
    hybrid: bool = Query(default=True),
    rerank: bool = Query(default=False),
):
    return await discover_agents(
        q=q,
        capability=capability,
        tags=tags,
        min_trust=min_trust,
        min_score=min_score,
        limit=limit,
        semantic=semantic,
        hybrid=hybrid,
        rerank=rerank,
    )

@app.get("/api/v1/agents/discover")
async def discover_agents(
    q: str = Query(..., description="Search query"),
    capability: Optional[str] = Query(default=None),
    tags: Optional[str] = Query(default=None),
    min_trust: float = Query(default=0.0),
    min_score: float = Query(
        default=0.20,
        ge=0.0,
        le=1.0,
        description="Minimum confidence threshold. Below this, router abstains."
    ),
    limit: int = Query(default=10, le=50),
    semantic: bool = Query(
        default=True,
        description="Use semantic search"
    ),
    hybrid: bool = Query(
        default=True,
        description="Use Hybrid Sparse BM25 + Dense RRF fusion"
    ),
    rerank: bool = Query(
        default=False,
        description="Apply Stage-2 Cross-Encoder reranker on top candidates"
    ),
):
    """
    Discover agents by natural language query.

    v0.5.0: Hybrid Sparse+Dense RRF + ONNX INT8 + optional Cross-Encoder rerank.
    """

    # ============================================
    # SEMANTIC / HYBRID SEARCH
    # ============================================
    if semantic and SEMANTIC_ENABLED and semantic_engine:
        use_hybrid = bool(hybrid and hybrid_retriever is not None)
        use_rerank = bool(rerank and reranker_engine is not None and reranker_engine.available)

        # Check cache first
        cached = cache_get(
            q,
            limit,
            min_score=min_score,
            min_trust=min_trust,
            capability=capability,
            tags=tags,
            hybrid=use_hybrid,
            rerank=use_rerank,
        )
        if cached is not None:
            return {
                "query": q,
                "status": "matched" if cached else "abstained",
                "abstained": len(cached) == 0,
                "search_type": "hybrid_v5_cached" if use_hybrid else "semantic_v2_cached",
                "hybrid_enabled": use_hybrid,
                "reranked": use_rerank and len(cached) > 0,
                "agents": cached[:limit],
                "total_results": len(cached),
                "semantic_enabled": True,
                "cache_hit": True,
            }
        req_t0 = time.perf_counter()
        # Cache miss — run Hybrid RRF or dense-only search
        if use_hybrid:
            semantic_matches = hybrid_retriever.search(
                query=q,
                limit=max(limit, 10) if use_rerank else limit,
                min_trust=min_trust,
                min_score=0.0,
            )
        else:
            semantic_matches = semantic_engine.search(
                query=q,
                limit=max(limit, 10) if use_rerank else limit,
                min_trust=min_trust,
            )

        search_ms = (time.perf_counter() - req_t0) * 1000
        print(f"[DISCOVER] semantic_search_ms={search_ms:.2f} hybrid={use_hybrid} q={q!r}")
        
        results = []
        for match in semantic_matches:
            agent_id = match["agent_id"]
            if agent_id not in agents_db:
                continue

            agent_data = agents_db[agent_id].copy()

            # Capability filter
            if capability:
                cap_names = [
                    c.get("name", "")
                    for c in agent_data.get("capabilities", [])
                ]
                if capability not in cap_names:
                    continue

            # Tag filter
            if tags:
                tag_list = [t.strip() for t in tags.split(",")]
                agent_tags = agent_data.get("tags", [])
                if not any(t in agent_tags for t in tag_list):
                    continue

            agent_data["_similarity_score"] = (
                match["similarity_score"]
            )
            if "rrf_score" in match:
                agent_data["_rrf_score"] = match["rrf_score"]
            results.append(agent_data)

        # Abstention Check: return explicit abstention when top score < min_score
        best_score = results[0].get("_similarity_score", 0.0) if results else 0.0
        if not results or (min_score > 0.0 and best_score < min_score):
            return {
                "query": q,
                "status": "abstained",
                "abstained": True,
                "reason": "below_confidence_threshold" if results else "no_matching_agents",
                "threshold": min_score,
                "top_similarity": best_score,
                "search_type": "hybrid_v5" if use_hybrid else "semantic_v2",
                "hybrid_enabled": use_hybrid,
                "reranked": False,
                "agents": [],
                "total_results": 0,
                "semantic_enabled": True,
                "cache_hit": False,
            }

        if min_score > 0.0:
            results = [r for r in results if r.get("_similarity_score", 0.0) >= min_score]

        did_rerank = False
        if use_rerank and results:
            results = reranker_engine.rerank(q, results, top_k=min(len(results), 5))
            did_rerank = any("rerank_score" in r for r in results)

        # Store in cache
        cache_set(
            q,
            limit,
            results,
            min_score=min_score,
            min_trust=min_trust,
            capability=capability,
            tags=tags,
            hybrid=use_hybrid,
            rerank=did_rerank,
        )

        return {
            "query": q,
            "status": "matched",
            "abstained": False,
            "search_type": "hybrid_v5" if use_hybrid else "semantic_v2",
            "hybrid_enabled": use_hybrid,
            "reranked": did_rerank,
            "agents": results[:limit],
            "total_results": len(results),
            "semantic_enabled": True,
            "cache_hit": False,
        }

    # ============================================
    # KEYWORD FALLBACK (v0.1.1)
    # ============================================
    results = []
    query_lower = q.lower()
    query_words = [w for w in query_lower.split() if len(w) >= 3]
    tag_list = [t.strip() for t in tags.split(",")] \
        if tags else []

    for agent_data in agents_db.values():
        score = 0.0

        name_lower = agent_data.get("name", "").lower()
        desc_lower = agent_data.get("description", "").lower()
        agent_caps = agent_data.get("capabilities", [])
        agent_tags = [
            t.lower() for t in agent_data.get("tags", [])
        ]

        for word in query_words:
            if word in name_lower:
                score += 3.0
            if word in desc_lower:
                score += 2.0
            if word in agent_tags:
                score += 2.0

        for cap in agent_caps:
            cap_name = cap.get("name", "").lower()
            cap_desc = cap.get("description", "").lower()

            if capability and capability.lower() == cap_name:
                score += 5.0

            for word in query_words:
                if word in cap_name:
                    score += 3.0
                if word in cap_desc:
                    score += 1.0

        for tag in tag_list:
            if tag.lower() in agent_tags:
                score += 2.0

        agent_trust = agent_data.get("trust_score", 0.0)
        if agent_trust < min_trust:
            continue

        if score > 0:
            score += agent_trust * 0.5
            results.append((score, agent_data))

    results.sort(key=lambda x: x[0], reverse=True)
    final = [a for _, a in results[:limit]]

    return {
        "query": q,
        "status": "matched" if final else "abstained",
        "abstained": len(final) == 0,
        "search_type": "keyword_v1",
        "hybrid_enabled": False,
        "reranked": False,
        "agents": final,
        "total_results": len(final),
        "semantic_enabled": False,
        "cache_hit": False,
    }


@app.get("/api/v1/agents/{agent_id}")
async def get_agent(agent_id: str):
    """Get a specific agent's card by ID."""
    if agent_id not in agents_db:
        raise HTTPException(
            status_code=404,
            detail="Agent not found"
        )
    return agents_db[agent_id]


# ============================================================
# ROUTES — MESSAGING
# ============================================================

async def _record_relay_trust(
    to_agent_id: str,
    from_agent: str,
    capability: str,
    success: bool,
    response_time_ms: float,
) -> dict:
    """Update TrustEngine score, persist to SQLite, and broadcast trust_updated WS event."""
    trust_engine.record_interaction(
        TrustRecord(
            from_agent=from_agent,
            to_agent=to_agent_id,
            capability_used=capability,
            success=success,
            response_time_ms=round(response_time_ms, 2),
        )
    )
    reg_raw = agents_db[to_agent_id].get("registered_at")
    try:
        reg_dt = datetime.fromisoformat(reg_raw) if reg_raw else datetime.now(timezone.utc)
        if reg_dt.tzinfo is None:
            reg_dt = reg_dt.replace(tzinfo=timezone.utc)
    except ValueError:
        reg_dt = datetime.now(timezone.utc)

    trust_info = trust_engine.calculate_trust(to_agent_id, reg_dt)
    agents_db[to_agent_id]["trust_score"] = trust_info["trust_score"]
    AgentDB.save(agents_db[to_agent_id])

    await ws_manager.broadcast_json({
        "event": "trust_updated",
        "agent_id": to_agent_id,
        "trust_score": trust_info["trust_score"],
        "level": trust_info["level"],
        "success": success,
    })
    return trust_info


@app.post("/api/v1/messages/send")
async def send_message(message: MessageRequest):
    """
    Send a message from one agent to another.
    Registry acts as relay — finds target and forwards.
    """
    to_agent_id = message.envelope.get("to_agent")

    if not to_agent_id:
        raise HTTPException(
            status_code=400,
            detail="Missing 'to_agent' in envelope"
        )

    if to_agent_id not in agents_db:
        raise HTTPException(
            status_code=404,
            detail=f"Agent '{to_agent_id}' not found on network",
        )

    target_agent = agents_db[to_agent_id]
    target_endpoint = target_agent.get("endpoint")

    if not target_endpoint:
        messages_queue.append(message.model_dump())
        return {
            "status": "queued",
            "message": "Agent registered but not serving. Message queued.",
            "payload": {"outputs": {}},
        }

    import httpx

    from_agent = message.envelope.get("from_agent", "unknown")
    cap_used = message.payload.get("capability", "direct")
    relay_t0 = time.perf_counter()

    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            response = await client.post(
                f"{target_endpoint}/mycelium/handle",
                json=message.model_dump(),
            )
            relay_ms = (time.perf_counter() - relay_t0) * 1000

            if response.status_code == 200:
                response_data = response.json()

                agents_db[to_agent_id][
                    "total_requests_served"
                ] = (
                    agents_db[to_agent_id].get(
                        "total_requests_served", 0
                    ) + 1
                )
                now_iso = datetime.now(timezone.utc).isoformat()
                agents_db[to_agent_id]["last_seen"] = now_iso

                AgentDB.update_stats(
                    to_agent_id,
                    agents_db[to_agent_id]["total_requests_served"],
                    now_iso,
                )

                # Broadcast routed event and live trust update
                await ws_manager.broadcast_json({
                    "event": "routed",
                    "query": cap_used if cap_used != "direct" else "Direct Route",
                    "agent_id": target_agent["agent_id"],
                    "agent_name": target_agent["name"]
                })
                await _record_relay_trust(
                    to_agent_id=to_agent_id,
                    from_agent=from_agent,
                    capability=cap_used,
                    success=True,
                    response_time_ms=relay_ms,
                )

                return response_data

            await _record_relay_trust(
                to_agent_id=to_agent_id,
                from_agent=from_agent,
                capability=cap_used,
                success=False,
                response_time_ms=relay_ms,
            )
            raise HTTPException(
                status_code=502,
                detail=f"Target agent error: {response.status_code}",
            )

    except (httpx.ConnectError, httpx.TimeoutException):
        relay_ms = (time.perf_counter() - relay_t0) * 1000
        agents_db[to_agent_id]["status"] = "offline"
        await _record_relay_trust(
            to_agent_id=to_agent_id,
            from_agent=from_agent,
            capability=cap_used,
            success=False,
            response_time_ms=relay_ms,
        )
        raise HTTPException(
            status_code=503,
            detail=f"Agent '{target_agent['name']}' unreachable.",
        )


# ============================================================
# ROUTES — FEDERATION
# ============================================================

@app.get("/api/v1/federation/manifest")
async def get_federation_manifest():
    """Return canonical `(agent_id, content_hash, updated_at)` manifest for pull sync."""
    entries = build_federation_manifest(agents_db)
    return {
        "protocol_version": "0.5.0",
        "count": len(entries),
        "entries": entries,
    }


@app.post("/api/v1/federation/pull", dependencies=[Depends(verify_api_key)])
async def pull_federation_peer(peer_url: str = Query(..., description="Peer registry base URL")):
    """Pull verified agent cards from a peer registry with zero-trust protections."""
    syncer = FederationSyncer(
        local_store=agents_db,
        db_saver=AgentDB.save,
        indexer=semantic_engine.index_agent if (SEMANTIC_ENABLED and semantic_engine) else None,
    )
    report = syncer.pull_from_peer(peer_url)
    if report["ingested"]:
        cache_invalidate()
    return report


# ============================================================
# ROUTES — HEALTH & STATS
# ============================================================

@app.get("/api/v1/agents/{agent_id}/trust")
async def get_agent_trust(agent_id: str):
    """Return TrustEngine score and breakdown for a registered agent."""
    if agent_id not in agents_db:
        raise HTTPException(status_code=404, detail="Agent not found")
    reg_raw = agents_db[agent_id].get("registered_at")
    try:
        reg_dt = datetime.fromisoformat(reg_raw) if reg_raw else datetime.now(timezone.utc)
        if reg_dt.tzinfo is None:
            reg_dt = reg_dt.replace(tzinfo=timezone.utc)
    except ValueError:
        reg_dt = datetime.now(timezone.utc)
    return {
        "agent_id": agent_id,
        **trust_engine.calculate_trust(agent_id, reg_dt),
    }


@app.get("/")
async def root():
    """Registry info and stats."""
    return {
        "name": "🍄 Mycelium Registry",
        "version": "0.2.0",
        "protocol_version": "0.2.0",
        "total_agents": len(agents_db),
        "online_agents": sum(
            1 for a in agents_db.values()
            if a.get("status") == "online"
        ),
        "total_messages_relayed": sum(
            a.get("total_requests_served", 0)
            for a in agents_db.values()
        ),
        "semantic_enabled": SEMANTIC_ENABLED,
        "cache_size": len(_query_cache),
        "docs": "/docs",
        "message": "The networking protocol for AI agents. 🍄",
    }


@app.get("/health")
async def health_check():
    """Lightweight health check."""
    return {
        "status": "healthy",
        "agents_registered": len(agents_db),
        "semantic_enabled": SEMANTIC_ENABLED,
        "cache_entries": len(_query_cache),
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }


@app.delete("/api/v1/cache")
async def clear_cache():
    """Manually clear the query cache."""
    cache_invalidate()
    return {"status": "cache_cleared"}


# ============================================================
# WEBSOCKET ROUTE
# ============================================================

@app.websocket("/ws/stream")
async def websocket_endpoint(websocket: WebSocket):
    await ws_manager.connect(websocket)
    try:
        while True:
            await websocket.receive_text()
    except WebSocketDisconnect:
        ws_manager.disconnect(websocket)


# ============================================================
# RUN
# ============================================================

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(
        "server.app:app",
        host="127.0.0.1",
        port=8000,
        reload=False,
    )
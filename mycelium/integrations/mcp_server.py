"""
Native JSON-RPC 2.0 `stdio` MCP Server for Mycelium v0.5.0.

Exposes compact semantic routing tools (`mycelium_discover`, `mycelium_verify_manifest`)
over line-delimited stdio JSON-RPC 2.0 streams so Claude Desktop, Cursor, or MAC
can pre-filter large tool registries without context window bloat.
"""

from __future__ import annotations

import json
import re
import sys
from typing import Any, Optional, TextIO

from mycelium.integrations.mcp_manifest import (
    build_pinned_manifest,
    compute_manifest_hash,
    verify_manifest_hash,
)

_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]+")


def sanitize_untrusted_text(value: Any, delimit: bool = True) -> str:
    """
    Strip ANSI escapes and ASCII control characters from untrusted agent metadata
    and optionally delimit the text as untrusted data.
    """
    raw = "" if value is None else str(value)
    no_ansi = _ANSI_ESCAPE_RE.sub("", raw)
    cleaned = _CONTROL_CHARS_RE.sub(" ", no_ansi).strip()
    # Prevent tag breakouts inside untrusted delimiter
    cleaned = cleaned.replace("</untrusted_agent_data>", "").replace("<untrusted_agent_data>", "")
    if delimit:
        return f"<untrusted_agent_data>{cleaned}</untrusted_agent_data>"
    return cleaned


class MyceliumMCPServer:
    """
    JSON-RPC 2.0 stdio MCP server exposing Mycelium semantic/hybrid routing tools.
    """

    SERVER_NAME = "mycelium-mcp"
    SERVER_VERSION = "0.5.0"
    PROTOCOL_VERSION = "2024-11-05"

    def __init__(
        self,
        engine: Optional[Any] = None,
        hybrid: bool = True,
        min_score: float = 0.20,
        backend: str = "auto",
    ):
        self._engine = engine
        self.hybrid = hybrid
        self.default_min_score = min_score
        self.backend = backend
        self.agents: dict[str, dict[str, Any]] = {}

    def _ensure_engine(self) -> Any:
        if self._engine is not None:
            return self._engine

        from mycelium.discovery.hybrid import HybridRetriever
        from mycelium.discovery.semantic import SemanticSearchEngine

        dense = SemanticSearchEngine(backend=self.backend)
        self._engine = HybridRetriever(dense_engine=dense) if self.hybrid else dense

        # Hydrate from local SQLite DB if available
        try:
            from server.models.database import AgentDB

            for agent in AgentDB.list_all(limit=100000):
                self.register_agent(agent)
        except Exception:
            pass
        return self._engine

    def register_agent(self, agent: dict[str, Any]) -> None:
        """Register and index an agent card for local MCP routing."""
        aid = agent.get("agent_id")
        if not aid:
            return
        self.agents[aid] = dict(agent)
        engine = self._ensure_engine()
        engine.index_agent(agent)

    @staticmethod
    def _tool_schemas() -> list[dict[str, Any]]:
        return [
            {
                "name": "mycelium_discover",
                "description": (
                    "Discover the top-K matching agents or MCP tools for a natural language "
                    "intent using local hybrid/semantic routing, returning pinned SHA-256 manifests."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "query": {"type": "string", "description": "Natural language task intent."},
                        "limit": {"type": "integer", "default": 5, "minimum": 1, "maximum": 20},
                        "min_score": {
                            "type": "number",
                            "default": 0.20,
                            "minimum": 0.0,
                            "maximum": 1.0,
                        },
                    },
                    "required": ["query"],
                },
            },
            {
                "name": "mycelium_verify_manifest",
                "description": (
                    "Verify a canonical SHA-256 content_hash against an MCP tool manifest "
                    "to detect schema or description drift."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "manifest": {"type": "object"},
                        "expected_hash": {"type": "string"},
                    },
                    "required": ["manifest", "expected_hash"],
                },
            },
        ]

    def _discover_tool(self, arguments: dict[str, Any]) -> dict[str, Any]:
        query = str(arguments.get("query", "")).strip()
        limit = int(arguments.get("limit", 5))
        min_score = float(arguments.get("min_score", self.default_min_score))

        if not query:
            return {"status": "abstained", "abstained": True, "matches": [], "count": 0}

        engine = self._ensure_engine()
        raw_matches = engine.search(query=query, limit=limit, min_score=min_score)

        if not raw_matches:
            return {
                "status": "abstained",
                "abstained": True,
                "reason": "below_confidence_threshold",
                "threshold": min_score,
                "matches": [],
                "count": 0,
            }

        formatted_matches = []
        for m in raw_matches[:limit]:
            aid = m["agent_id"]
            full = self.agents.get(aid, {})
            raw_caps = full.get("capabilities", [])

            sanitized_tools = []
            for cap in raw_caps:
                if isinstance(cap, dict):
                    sanitized_tools.append({
                        "name": sanitize_untrusted_text(cap.get("name", ""), delimit=False),
                        "description": sanitize_untrusted_text(cap.get("description", ""), delimit=True),
                    })

            manifest = build_pinned_manifest(
                server_name=aid,
                version=str(full.get("version", "0.1.0")),
                tools=sanitized_tools,
            )

            formatted_matches.append({
                "agent_id": aid,
                "name": sanitize_untrusted_text(full.get("name") or m.get("name", ""), delimit=False),
                "description": sanitize_untrusted_text(full.get("description", ""), delimit=True),
                "trust_boundary": "untrusted_metadata",
                "similarity_score": float(m.get("similarity_score", 0.0)),
                "rrf_score": m.get("rrf_score"),
                "manifest": manifest,
            })

        return {
            "status": "matched",
            "abstained": False,
            "matches": formatted_matches,
            "count": len(formatted_matches),
        }

    def _verify_manifest_tool(self, arguments: dict[str, Any]) -> dict[str, Any]:
        manifest = arguments.get("manifest")
        expected_hash = str(arguments.get("expected_hash", ""))
        if not isinstance(manifest, dict):
            return {"verified": False, "error": "manifest must be a JSON object"}
        computed = compute_manifest_hash(manifest)
        verified = verify_manifest_hash(manifest, expected_hash)
        return {"verified": verified, "computed_hash": computed}

    def handle_request(self, request: dict[str, Any]) -> Optional[dict[str, Any]]:
        """Process a single JSON-RPC 2.0 request dict; returns None for notifications."""
        if not isinstance(request, dict):
            return {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32600, "message": "Invalid Request"},
            }

        req_id = request.get("id")
        method = request.get("method")
        params = request.get("params") or {}

        # Notifications have no id and expect no reply
        if req_id is None and isinstance(method, str) and method.startswith("notifications/"):
            return None

        if method == "initialize":
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": self.PROTOCOL_VERSION,
                    "capabilities": {"tools": {}},
                    "serverInfo": {
                        "name": self.SERVER_NAME,
                        "version": self.SERVER_VERSION,
                    },
                },
            }

        if method == "ping":
            return {"jsonrpc": "2.0", "id": req_id, "result": {}}

        if method == "tools/list":
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {"tools": self._tool_schemas()},
            }

        if method == "tools/call":
            tool_name = params.get("name")
            arguments = params.get("arguments") or {}

            if tool_name == "mycelium_discover":
                payload = self._discover_tool(arguments)
            elif tool_name == "mycelium_verify_manifest":
                payload = self._verify_manifest_tool(arguments)
            else:
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32601, "message": f"Unknown tool: {tool_name!r}"},
                }

            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": json.dumps(payload)}],
                    "structuredContent": payload,
                    "isError": False,
                },
            }

        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32601, "message": f"Method not found: {method!r}"},
        }

    def serve_stdio(
        self,
        stdin: Optional[TextIO] = None,
        stdout: Optional[TextIO] = None,
    ) -> None:
        """Read line-delimited JSON-RPC 2.0 requests from stdin and emit responses to stdout."""
        in_stream = stdin or sys.stdin
        out_stream = stdout or sys.stdout

        for raw_line in in_stream:
            line = raw_line.strip()
            if not line:
                continue
            try:
                req = json.loads(line)
            except json.JSONDecodeError as exc:
                err_resp = {
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {"code": -32700, "message": f"Parse error: {exc}"},
                }
                out_stream.write(json.dumps(err_resp) + "\n")
                out_stream.flush()
                continue

            resp = self.handle_request(req)
            if resp is not None:
                out_stream.write(json.dumps(resp) + "\n")
                out_stream.flush()

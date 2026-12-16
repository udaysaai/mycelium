"""
Zero-Trust Pull Federation for Mycelium v0.5.0 (`server/federation.py`).

Enforces strict receiver-side invariants when syncing agent cards from peers:
- Canonical SHA-256 `content_hash` verification against peer manifest
- Local shadowing protection (never overwrites existing local trusted agents)
- Explicit `origin="federated_untrusted"` provenance tagging
- 64 KB response byte cap & strict HTTP timeout boundaries
"""

from __future__ import annotations

import hashlib
import hmac
import json
from datetime import datetime, timezone
from typing import Any, Callable, Optional

import httpx


DEFAULT_MAX_BYTES = 65536  # 64 KB


def _canonical_agent_body(agent: dict[str, Any]) -> dict[str, Any]:
    return {
        "agent_id": agent.get("agent_id", ""),
        "name": agent.get("name", ""),
        "description": agent.get("description", ""),
        "version": str(agent.get("version", "0.1.0")),
        "capabilities": agent.get("capabilities", []),
        "endpoint": agent.get("endpoint") or "",
        "tags": agent.get("tags", []),
        "languages": agent.get("languages", ["english"]),
    }


def compute_agent_content_hash(agent: dict[str, Any]) -> str:
    """Compute deterministic SHA-256 digest over an agent card's contract fields."""
    serialized = json.dumps(
        _canonical_agent_body(agent),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()


def build_federation_manifest(agents_store: dict[str, dict[str, Any]]) -> list[dict[str, str]]:
    """Build canonical manifest entries `(agent_id, content_hash, updated_at)`."""
    entries: list[dict[str, str]] = []
    for aid, agent in sorted(agents_store.items()):
        updated = (
            agent.get("last_seen")
            or agent.get("registered_at")
            or datetime.now(timezone.utc).isoformat()
        )
        entries.append({
            "agent_id": aid,
            "content_hash": compute_agent_content_hash(agent),
            "updated_at": str(updated),
        })
    return entries


class FederationSyncer:
    """Pulls and verifies agent cards from federated Mycelium registry peers."""

    def __init__(
        self,
        local_store: dict[str, dict[str, Any]],
        db_saver: Optional[Callable[[dict[str, Any]], None]] = None,
        indexer: Optional[Callable[[dict[str, Any]], None]] = None,
        max_bytes: int = DEFAULT_MAX_BYTES,
        timeout_seconds: float = 2.0,
    ):
        self.local_store = local_store
        self.db_saver = db_saver
        self.indexer = indexer
        self.max_bytes = max_bytes
        self.timeout_seconds = timeout_seconds

    def _safe_get_json(self, client: httpx.Client, path: str) -> tuple[Optional[dict], Optional[str]]:
        try:
            resp = client.get(path, timeout=self.timeout_seconds)
        except (httpx.TimeoutException, httpx.RequestError) as exc:
            return None, f"request_error:{type(exc).__name__}"

        if resp.status_code != 200:
            return None, f"http_{resp.status_code}"

        content_len_hdr = resp.headers.get("content-length")
        if content_len_hdr:
            try:
                if int(content_len_hdr) > self.max_bytes:
                    return None, "oversized"
            except ValueError:
                pass

        raw_bytes = resp.content
        if len(raw_bytes) > self.max_bytes:
            return None, "oversized"

        try:
            data = json.loads(raw_bytes.decode("utf-8"))
        except Exception:
            return None, "invalid_json"

        if not isinstance(data, dict):
            return None, "invalid_json"
        return data, None

    def pull_from_peer(
        self,
        peer_url: str,
        http_client: Optional[httpx.Client] = None,
    ) -> dict[str, Any]:
        """
        Pull peer manifest and fetch verified non-shadowing agent cards.
        Fails safely on oversized or slow peer responses without mutating local agents.
        """
        report: dict[str, Any] = {
            "peer": peer_url,
            "ingested": [],
            "skipped_shadow": [],
            "rejected_hash_mismatch": [],
            "rejected_oversized": [],
            "rejected_invalid": [],
            "error": None,
        }

        owns_client = http_client is None
        client = http_client or httpx.Client(
            base_url=peer_url.rstrip("/"),
            timeout=self.timeout_seconds,
        )

        try:
            manifest, err = self._safe_get_json(client, "/api/v1/federation/manifest")
            if err or manifest is None:
                report["error"] = err or "manifest_unavailable"
                return report

            entries = manifest.get("entries", [])
            if not isinstance(entries, list):
                report["error"] = "invalid_manifest_entries"
                return report

            for entry in entries:
                if not isinstance(entry, dict):
                    continue
                aid = entry.get("agent_id")
                expected_hash = str(entry.get("content_hash", "")).strip().lower()
                if not aid or not expected_hash:
                    continue

                # Shadowing guard: never overwrite an authoritative local agent
                existing = self.local_store.get(aid)
                if existing is not None and existing.get("origin", "local") != "federated_untrusted":
                    report["skipped_shadow"].append(aid)
                    continue

                card, fetch_err = self._safe_get_json(client, f"/api/v1/agents/{aid}")
                if fetch_err == "oversized":
                    report["rejected_oversized"].append(aid)
                    continue
                if fetch_err or card is None:
                    report["rejected_invalid"].append(aid)
                    continue

                actual_hash = compute_agent_content_hash(card)
                if not hmac.compare_digest(actual_hash, expected_hash):
                    report["rejected_hash_mismatch"].append(aid)
                    continue

                now_iso = datetime.now(timezone.utc).isoformat()
                ingested_card = {
                    "version": "0.1.0",
                    "author": None,
                    "capabilities": [],
                    "endpoint": None,
                    "pricing": {"model": "free", "amount": 0.0, "currency": "USD"},
                    "languages": ["english"],
                    "tags": [],
                    "trust_score": 0.0,
                    "total_requests_served": 0,
                    "success_rate": 0.0,
                    "avg_response_time_ms": None,
                    "registered_at": card.get("registered_at") or now_iso,
                    "last_seen": entry.get("updated_at") or now_iso,
                    "status": "online",
                    "protocol_version": "0.5.0",
                    **card,
                    "agent_id": aid,
                    "origin": "federated_untrusted",
                }

                self.local_store[aid] = ingested_card
                if self.db_saver is not None:
                    self.db_saver(ingested_card)
                if self.indexer is not None:
                    self.indexer(ingested_card)
                report["ingested"].append(aid)

            return report
        finally:
            if owns_client:
                client.close()

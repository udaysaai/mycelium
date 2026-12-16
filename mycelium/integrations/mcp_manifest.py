"""
Canonical SHA-256 content-hash pinning for MCP tool manifests.

Prevents silent tool-definition drift or post-registration schema tampering
by binding a deterministic canonical JSON digest to each MCP manifest.
"""

from __future__ import annotations

import hashlib
import hmac
import json
from typing import Any


def compute_manifest_hash(manifest: dict[str, Any]) -> str:
    """
    Compute the canonical SHA-256 hex digest for an MCP tool manifest.

    Excludes any existing `content_hash` field so a pinned manifest produces
    the same digest as its unpinned source body.
    """
    if not isinstance(manifest, dict):
        raise ValueError("Manifest must be a dict.")

    canonical_body = {k: v for k, v in manifest.items() if k != "content_hash"}
    serialized = json.dumps(
        canonical_body,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()


def verify_manifest_hash(manifest: dict[str, Any], expected_hash: str) -> bool:
    """
    Verify that a manifest's canonical SHA-256 digest matches `expected_hash`.
    """
    if not isinstance(expected_hash, str) or not expected_hash.strip():
        return False
    actual = compute_manifest_hash(manifest)
    return hmac.compare_digest(actual, expected_hash.strip().lower())


def build_pinned_manifest(
    server_name: str,
    version: str,
    tools: list[dict[str, Any]],
    metadata: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """
    Build an MCP tool manifest with an embedded canonical `content_hash`.
    """
    manifest: dict[str, Any] = {
        "server_name": server_name,
        "version": version,
        "tools": tools,
    }
    if metadata is not None:
        manifest["metadata"] = metadata

    manifest["content_hash"] = compute_manifest_hash(manifest)
    return manifest

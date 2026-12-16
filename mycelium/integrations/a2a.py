"""
Google A2A (Agent2Agent) AgentCard ingestion for Mycelium.

Converts standard A2A AgentCard JSON documents into Mycelium
registry payloads while rejecting malformed cards.
"""

from __future__ import annotations

import hashlib
from typing import Any


def parse_a2a_agent_card(card: Any) -> dict[str, Any]:
    """
    Validate and normalize a Google A2A AgentCard dictionary.

    Raises ValueError if `name`, `url`, or non-empty `skills` are missing.
    """
    if not isinstance(card, dict):
        raise ValueError("A2A AgentCard must be a JSON object/dict.")

    name = card.get("name")
    if not isinstance(name, str) or not name.strip():
        raise ValueError("A2A AgentCard requires a non-empty 'name' field.")

    url = card.get("url")
    if not isinstance(url, str) or not url.strip():
        raise ValueError("A2A AgentCard requires a non-empty 'url' field.")

    skills = card.get("skills")
    if not isinstance(skills, list) or len(skills) == 0:
        raise ValueError("A2A AgentCard requires a non-empty 'skills' list.")

    normalized_skills = []
    for idx, skill in enumerate(skills):
        if not isinstance(skill, dict):
            raise ValueError(f"A2A skill at index {idx} must be a dict.")
        skill_id = skill.get("id") or skill.get("name")
        if not isinstance(skill_id, str) or not skill_id.strip():
            raise ValueError(f"A2A skill at index {idx} requires 'id' or 'name'.")
        normalized_skills.append({
            "id": skill_id.strip(),
            "name": (skill.get("name") or skill_id).strip(),
            "description": (skill.get("description") or "").strip(),
            "tags": [str(t).strip() for t in skill.get("tags", []) if str(t).strip()],
        })

    capabilities = card.get("capabilities")
    if capabilities is None:
        capabilities = {}
    elif not isinstance(capabilities, dict):
        raise ValueError("A2A 'capabilities' field must be a dict when provided.")

    return {
        "name": name.strip(),
        "description": (card.get("description") or "").strip(),
        "url": url.strip(),
        "version": str(card.get("version") or "0.1.0").strip(),
        "capabilities": capabilities,
        "skills": normalized_skills,
    }


def a2a_to_mycelium_payload(card: dict[str, Any]) -> dict[str, Any]:
    """
    Convert a validated A2A AgentCard into a Mycelium RegisterRequest payload.
    """
    parsed = parse_a2a_agent_card(card)

    digest = hashlib.sha256(
        f"{parsed['name']}|{parsed['url']}".encode("utf-8")
    ).hexdigest()[:12]

    mycelium_caps = [
        {
            "name": skill["id"],
            "description": skill["description"] or skill["name"],
        }
        for skill in parsed["skills"]
    ]

    tags: list[str] = ["a2a"]
    for skill in parsed["skills"]:
        for tag in skill["tags"]:
            if tag not in tags:
                tags.append(tag)

    return {
        "agent_id": f"a2a-{digest}",
        "name": parsed["name"],
        "description": parsed["description"] or f"A2A agent at {parsed['url']}",
        "version": parsed["version"],
        "endpoint": parsed["url"],
        "capabilities": mycelium_caps,
        "tags": tags,
        "metadata": {
            "protocol": "a2a",
            "a2a_capabilities": parsed["capabilities"],
        },
    }

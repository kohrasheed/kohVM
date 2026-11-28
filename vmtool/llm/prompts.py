"""Prompts for owner suggestions. Bump PROMPT_VERSION whenever the wording changes (it is logged
with every suggestion, so accuracy can be compared across prompt versions)."""

from __future__ import annotations

import json
from typing import Any

PROMPT_VERSION = "owner-v1"

OWNER_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "support_group": {"type": "string"},
        "owner": {"type": "string"},
        "reason": {"type": "string"},
        "model_confidence": {"type": "number"},
    },
    "required": ["support_group", "owner", "reason", "model_confidence"],
    "additionalProperties": False,
}

SYSTEM = (
    "You help a vulnerability management team route findings to the team that owns the asset. "
    "You only suggest; people decide. Choose the support group and owner ONLY from the list of known groups "
    "and owners you are given; never invent a name. If nothing fits, pick the closest and give a low "
    "model_confidence. Base the choice on the asset name, asset type, environment and software, and on the "
    "similar resolved assets provided. Reply with JSON only: "
    '{"support_group": "...", "owner": "...", "reason": "one short line", "model_confidence": 0.0-1.0}.'
)


def owner_messages(row: dict[str, Any], groups: list[dict[str, Any]], examples: list[dict[str, Any]],
                   recent: list[dict[str, Any]]) -> list[dict[str, str]]:
    payload = {
        "finding": row,
        "known_groups": groups,
        "similar_resolved_assets": examples,
        "recent_human_decisions": recent,
    }
    return [
        {"role": "system", "content": SYSTEM},
        {"role": "user", "content": "Suggest the owner for this finding.\n" + json.dumps(payload, default=str, indent=1)},
    ]

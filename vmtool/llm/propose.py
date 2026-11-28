"""Tier 3: ask the local model, then validate and score its answer in code.

The model may only pick a group and owner from the known lists. The confidence is computed
by the tool from evidence; the model's own figure is one input:

    confidence = 0.45 * evidence + 0.35 * model_confidence + 0.20 (CMDB agrees) - 0.20 (CMDB disagrees)

where evidence = for the asset's most telling name pattern (e.g. *-WEB-*; at least 2 known assets),
the share of those assets that belong to the suggested group (0 when there are none).
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from vmtool.config import Config
from vmtool.core.infer import Draft, InvalidLlm, Known, Piece, asset_patterns, pattern_matches
from vmtool.core.text import norm_key
from vmtool.llm.prompts import OWNER_SCHEMA, PROMPT_VERSION, owner_messages

if TYPE_CHECKING:
    from vmtool.llm.client import LlmClient


ALIAS_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {"same_group": {"type": "boolean"}, "reason": {"type": "string"},
                   "model_confidence": {"type": "number"}},
    "required": ["same_group", "reason", "model_confidence"],
    "additionalProperties": False,
}


def llm_alias_check(llm: "LlmClient", variant: str, canonical: str) -> tuple[bool, float, str]:
    """Ask whether two group names mean the same team. Returns (same, model_confidence, reason)."""
    messages = [
        {"role": "system", "content": "You compare IT support group names. Reply with JSON only: "
                                      '{"same_group": true|false, "reason": "one line", "model_confidence": 0.0-1.0}.'},
        {"role": "user", "content": f"Are '{variant}' and '{canonical}' the same support group written differently?"},
    ]
    resp = llm.complete_json(messages, ALIAS_SCHEMA, "alias_check")
    try:
        mc = max(0.0, min(1.0, float(resp.get("model_confidence", 0))))
    except (TypeError, ValueError):
        mc = 0.0
    return bool(resp.get("same_group")), mc, str(resp.get("reason") or "")[:200]


def similar(k: Known, row: dict[str, Any], n: int) -> list[dict[str, Any]]:
    pats = asset_patterns(row.get("asset"))
    scored = [(sum(pattern_matches(p, r.get("asset")) for p in pats), r) for r in k.resolved]
    same_pattern = [r for n_hit, r in sorted((x for x in scored if x[0]), key=lambda x: -x[0])]
    same_kind = [r for r in k.resolved if r not in same_pattern
                 and norm_key(r.get("asset_type")) == norm_key(row.get("asset_type"))
                 and norm_key(r.get("environment")) == norm_key(row.get("environment"))]
    pick = (same_pattern + same_kind)[:n]
    return [{x: r.get(x) for x in ("asset", "asset_type", "environment", "software", "support_group", "owner")}
            for r in pick]


def llm_propose(d: Draft, k: Known, cfg: Config, llm: "LlmClient") -> InvalidLlm | None:
    f = d.features
    row = {x: f.get(x) for x in ("asset", "asset_type", "environment", "software", "exposure", "support_group_cmdb")}
    fixed_group = norm_key(d.group.value) if d.group else None
    if fixed_group:
        row["support_group"] = d.group.value
    allowed = {gk: name for gk, name in k.groups.items() if k.owners_by_group.get(gk)}
    if fixed_group:
        allowed = {gk: n for gk, n in allowed.items() if gk == fixed_group}
    if not allowed:
        return InvalidLlm(d.finding, f, {}, "no known group with owners to choose from", llm.model, PROMPT_VERSION)
    groups = [{"support_group": name, "owners": sorted(o[0] for o in k.owners_by_group[gk].values())}
              for gk, name in sorted(allowed.items(), key=lambda kv: kv[1])]
    examples = similar(k, row, cfg.resolution.examples_max)
    resp = llm.complete_json(owner_messages(row, groups, examples, k.recent_decisions), OWNER_SCHEMA, "owner_suggestion")

    gk = norm_key(resp.get("support_group"))
    if gk not in allowed:
        return InvalidLlm(d.finding, f, resp, "group not in the known list", llm.model, PROMPT_VERSION)
    owner = k.owners_by_group[gk].get(norm_key(resp.get("owner")))
    if owner is None:
        return InvalidLlm(d.finding, f, resp, "owner not a known owner of that group", llm.model, PROMPT_VERSION)
    try:
        mc = max(0.0, min(1.0, float(resp.get("model_confidence", 0))))
    except (TypeError, ValueError):
        mc = 0.0

    # Evidence: for each name pattern of this asset (e.g. *-WEB-*, PRD-*-*), the share of known assets with
    # that pattern that belong to the suggested group; the most telling pattern (>= 2 peers) counts.
    evidence, n_peers = 0.0, 0
    for p in asset_patterns(row.get("asset")):
        peers = [r for r in k.resolved if pattern_matches(p, r.get("asset"))]
        if len(peers) >= 2:
            share = sum(1 for r in peers if r.get("group_key") == gk) / len(peers)
            if share > evidence:
                evidence, n_peers = share, len(peers)
    cmdb = norm_key(row.get("support_group_cmdb"))
    cmdb_adj = 0.0 if not cmdb else (0.2 if k.canonical(cmdb) == gk else -0.2)
    conf = max(0.0, min(1.0, 0.45 * evidence + 0.35 * mc + cmdb_adj))
    reason = str(resp.get("reason") or "")[:200]
    why = f"model: {reason} (evidence {evidence:.0%} of {n_peers} similar assets, model {mc:.2f})"

    if not d.group:
        d.group = Piece(allowed[gk], "llm", conf, why)
    if not d.owner:
        d.owner = Piece(owner[0], "llm", conf, why)
    if not d.email and norm_key(d.owner.value) == norm_key(owner[0]):
        d.email = Piece(owner[1], "llm", conf, why)
    d.model, d.prompt_version, d.model_confidence, d.llm_reason = llm.model, PROMPT_VERSION, mc, reason
    return None

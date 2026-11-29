"""Owner inference: tier 2 (rules and history) and tier 3 (local LLM suggestion).

Only rows that tier 1 held are touched. For each, the missing pieces (group, owner, owner mail)
are filled from evidence, each piece carrying a source and a confidence:

  mapping          approved past decision for this asset              1.00   (applied directly)
  owner_email_map  approved e-mail for this owner name                1.00   (applied directly)
  history          same asset resolved in a previous cycle            0.85-0.95 (more cycles agreeing = higher)
  owner_email      same owner name has exactly one address elsewhere  0.90
  cmdb             Support group (CMDB) column, group only            0.80 (0.60 if the group is unknown)
  rule             active asset-name pattern rule                     0.60 + 0.03 per supporting approval (max 0.90)
  group_owner      the group has exactly one known owner              0.70
  llm              local model, validated against known groups/owners  computed from evidence (see llm_propose)

The row's confidence is the lowest confidence among the inferred pieces, nudged up when other
sources agree on the group and down when they disagree. Incomplete suggestions are always "low".
The code applies suggestions; the model only ever proposes.
"""

from __future__ import annotations

import fnmatch
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from vmtool.config import Config
from vmtool.core.consolidate import similar_names
from vmtool.core.findings import Analysis, Finding
from vmtool.core.resolve import HELD_BLANK_GROUP, HELD_BLANK_MAIL, HELD_BLANK_OWNER, HELD_INVALID_MAIL
from vmtool.core.text import norm_key, parse_emails, squash
from vmtool.store import repo
from vmtool.store.models import Cycle, MappingEntry, PatternRule, Suggestion, SupportGroup
from vmtool.store.models import Finding as FindingRow

if TYPE_CHECKING:
    from vmtool.llm.client import LlmClient

log = logging.getLogger(__name__)

TIER2, TIER3 = "tier2", "tier3"
HELD_PENDING = "pending review"
APPROVED_SOURCES = {"mapping", "owner_email_map"}
RESOLVABLE = {HELD_BLANK_GROUP, HELD_BLANK_OWNER, HELD_BLANK_MAIL, HELD_INVALID_MAIL}


# ---------------------------------------------------------------------------
# asset patterns


def asset_patterns(asset: str | None) -> list[str]:
    """'PRD-SEC-001' -> ['*-SEC-*', 'PRD-*-*']: keep one non-numeric segment, wildcard the rest."""
    if not asset:
        return []
    segs = str(asset).upper().split("-")
    if len(segs) < 2:
        return []
    out = []
    for i, seg in enumerate(segs):
        if seg and re.search(r"[A-Z]", seg) and not re.fullmatch(r"[A-Z]?\d+[A-Z]?", seg):
            out.append("-".join(s if j == i else "*" for j, s in enumerate(segs)))
    return out


def pattern_matches(pattern: str, asset: str | None) -> bool:
    return bool(asset) and fnmatch.fnmatchcase(str(asset).upper(), pattern.upper())


# ---------------------------------------------------------------------------
# what we know


@dataclass
class HistoryEntry:
    cycle_id: str
    group_key: str
    group_name: str
    owner: str | None
    email: str | None


@dataclass
class Known:
    groups: dict[str, str] = field(default_factory=dict)  # key -> display
    owners_by_group: dict[str, dict[str, tuple[str, str]]] = field(default_factory=dict)  # gk -> {owner key: (name, mail)}
    emails_by_owner: dict[str, set[str]] = field(default_factory=dict)
    history_by_asset: dict[str, list[HistoryEntry]] = field(default_factory=dict)  # newest first
    asset_map: dict[str, dict] = field(default_factory=dict)
    alias_map: dict[str, str] = field(default_factory=dict)  # variant key -> canonical display
    owner_email_map: dict[str, str] = field(default_factory=dict)
    rules: list[PatternRule] = field(default_factory=list)
    rejected: set[tuple[str, str]] = field(default_factory=set)  # (asset key, group key)
    rejected_alias: set[tuple[str, str]] = field(default_factory=set)
    pending_alias: set[tuple[str, str]] = field(default_factory=set)
    resolved: list[dict[str, Any]] = field(default_factory=list)  # one per asset: features + group/owner
    recent_decisions: list[dict[str, Any]] = field(default_factory=list)

    def canonical(self, key: str) -> str:
        return norm_key(self.alias_map[key]) if key in self.alias_map else key

    def add_owner(self, gk: str, gname: str, owner: str | None, email: str | None) -> None:
        if not gk:
            return
        self.groups.setdefault(gk, gname)
        if owner and email:
            self.owners_by_group.setdefault(gk, {})[norm_key(owner)] = (owner, email)
            self.emails_by_owner.setdefault(norm_key(owner), set()).add(email)


def build_known(s: Session, cfg: Config, analysis: Analysis | None, exclude_cycle: str | None = None,
                as_of: datetime | None = None) -> Known:
    k = Known()
    for g in s.scalars(select(SupportGroup)):
        k.groups[g.key] = g.name

    mq = select(MappingEntry).where(MappingEntry.active.is_(True))
    if as_of:
        mq = mq.where(MappingEntry.created_at < as_of)
    for m in s.scalars(mq.order_by(MappingEntry.id)):
        if m.kind == "asset":
            k.asset_map[m.key] = m.value
        elif m.kind == "alias":
            k.alias_map[m.key] = m.value["group"]
        elif m.kind == "owner_email":
            k.owner_email_map[m.key] = m.value["owner_mail"]

    rq = select(PatternRule).where(PatternRule.status == "active")
    if as_of:
        rq = rq.where(PatternRule.decided_at < as_of)
    k.rules = sorted(s.scalars(rq), key=lambda r: -r.support)

    sq = select(Suggestion).where(Suggestion.status.in_(("rejected", "approved", "corrected", "pending")))
    if as_of:
        sq = sq.where(Suggestion.created_at < as_of)
    decided = []
    for sg in s.scalars(sq.order_by(Suggestion.id)):
        if as_of and sg.status != "pending" and (sg.decided_at is None or sg.decided_at >= as_of):
            continue  # decided after the replayed cycle: not known then
        if sg.kind == "owner" and sg.status == "rejected":
            k.rejected.add((norm_key(sg.features.get("asset")), norm_key(sg.suggested.get("group"))))
        elif sg.kind == "alias" and sg.status == "rejected":
            k.rejected_alias.add((norm_key(sg.suggested.get("variant")), norm_key(sg.suggested.get("group"))))
        elif sg.kind == "alias" and sg.status == "pending":
            k.pending_alias.add((norm_key(sg.suggested.get("variant")), norm_key(sg.suggested.get("group"))))
        elif sg.kind == "owner" and sg.status in ("approved", "corrected"):
            decided.append(sg)
    for sg in decided[-cfg.resolution.recent_decisions_max:]:
        val = sg.corrected if sg.status == "corrected" and sg.corrected else sg.suggested
        k.recent_decisions.append({**{x: sg.features.get(x) for x in ("asset", "asset_type", "environment", "software")},
                                   "support_group": val.get("group"), "owner": val.get("owner"), "decision": sg.status})

    cq = select(Cycle).where(Cycle.status.in_(("completed", "closed")))
    if exclude_cycle:
        cq = cq.where(Cycle.id != exclude_cycle)
    if as_of:
        # Timestamps have second precision; cycle IDs break ties (they increase within a day).
        tie = (Cycle.created_at == as_of) & (Cycle.id < exclude_cycle) if exclude_cycle else False
        cq = cq.where((Cycle.created_at < as_of) | tie)
    cycles = list(s.scalars(cq.order_by(Cycle.created_at.desc(), Cycle.id.desc()).limit(cfg.resolution.history_cycles)))
    order = {c.id: i for i, c in enumerate(cycles)}
    if cycles:
        rows = s.scalars(select(FindingRow).where(FindingRow.cycle_id.in_(list(order)),
                                                  FindingRow.resolution_tier.is_not(None),
                                                  FindingRow.held_reason.is_(None)))
        seen_assets: set[str] = set()
        for r in sorted(rows, key=lambda r: order[r.cycle_id]):
            email = (r.owner_emails or "").split("; ")[0] or None
            gk = k.canonical(r.group_key or "")
            gname = k.groups.get(gk, r.group_name or gk)
            k.add_owner(gk, gname, r.owner, email)
            ak = norm_key(r.asset)
            if ak:
                k.history_by_asset.setdefault(ak, []).append(HistoryEntry(r.cycle_id, gk, gname, r.owner, email))
                if ak not in seen_assets:
                    seen_assets.add(ak)
                    k.resolved.append({"asset": r.asset, "asset_type": (r.data or {}).get("asset_type"),
                                       "environment": r.environment, "software": r.software, "exposure": r.exposure,
                                       "group_key": gk, "support_group": gname, "owner": r.owner})
    if analysis is not None:
        cur_assets = set()
        for f in analysis.ready:
            gk = k.canonical(f.group_key or "")
            k.add_owner(gk, k.groups.get(gk, f.group_name or gk), f.owner, f.owner_emails[0] if f.owner_emails else None)
            ak = norm_key(f.f.get("asset"))
            if ak and ak not in cur_assets:
                cur_assets.add(ak)
                k.resolved.insert(0, {"asset": f.f.get("asset"), "asset_type": f.f.get("asset_type"),
                                      "environment": f.f.get("environment"), "software": f.f.get("software"),
                                      "exposure": f.f.get("exposure"), "group_key": gk,
                                      "support_group": k.groups.get(gk, f.group_name), "owner": f.owner})
    return k


# ---------------------------------------------------------------------------
# drafts


@dataclass
class Piece:
    value: str
    source: str
    conf: float
    reason: str


@dataclass
class Draft:
    finding: Finding
    features: dict[str, Any]
    group: Piece | None = None
    owner: Piece | None = None
    email: Piece | None = None
    votes: list[tuple[str, str, float]] = field(default_factory=list)  # (group key, source, conf)
    confidence: float = 0.0
    level: str = "low"
    status: str = "pending"  # pending | auto_applied
    model: str | None = None
    prompt_version: str | None = None
    model_confidence: float | None = None
    llm_reason: str | None = None

    @property
    def inferred(self) -> list[Piece]:
        return [p for p in (self.group, self.owner, self.email) if p and p.source != "sheet"]

    @property
    def complete(self) -> bool:
        return bool(self.group and self.owner and self.email and parse_emails(self.email.value)[0])

    @property
    def tier(self) -> int:
        return 3 if any(p.source == "llm" for p in self.inferred) else 2

    @property
    def source(self) -> str:
        return "+".join(dict.fromkeys(p.source for p in self.inferred))

    @property
    def reason(self) -> str:
        return "; ".join(dict.fromkeys(p.reason for p in self.inferred))

    def suggested(self) -> dict[str, Any]:
        return {"group": self.group.value if self.group else None, "owner": self.owner.value if self.owner else None,
                "owner_mail": self.email.value if self.email else None}


def features_of(f: Finding) -> dict[str, Any]:
    ff = f.f
    return {
        "asset": ff.get("asset"), "asset_type": ff.get("asset_type"), "environment": ff.get("environment"),
        "software": ff.get("software"), "exposure": ff.get("exposure"), "support_group": ff.get("support_group"),
        "support_group_cmdb": ff.get("support_group_cmdb"), "owner": ff.get("owner"), "owner_mail": ff.get("owner_mail"),
        "held": list(f.held_reasons), "row": f.row_number,
    }


def level_for(conf: float, cfg: Config) -> str:
    if conf >= cfg.resolution.threshold_high:
        return "high"
    if conf >= cfg.resolution.threshold_medium:
        return "medium"
    return "low"


def _given(f: Finding) -> Draft:
    d = Draft(finding=f, features=features_of(f))
    if f.group_key:
        d.group = Piece(f.group_name or "", "sheet", 1.0, "")
        d.votes.append((f.group_key, "sheet", 1.0))
    if f.owner:
        d.owner = Piece(f.owner, "sheet", 1.0, "")
    valid, invalid = parse_emails(f.f.get("owner_mail"))
    if valid and not invalid:
        d.email = Piece(valid[0], "sheet", 1.0, "")
    return d


def _same(a: str | None, b: str | None) -> bool:
    return bool(a) and norm_key(a) == norm_key(b)


def propose_tier2(f: Finding, k: Known) -> Draft:
    d = _given(f)
    ak = norm_key(f.f.get("asset"))

    m = k.asset_map.get(ak)
    if m:
        gk = k.canonical(norm_key(m.get("group")))
        d.votes.append((gk, "mapping", 1.0))
        if not d.group:
            d.group = Piece(k.groups.get(gk, m["group"]), "mapping", 1.0, "approved mapping for this asset")
        if not d.owner and m.get("owner") and _same(d.group.value, k.groups.get(gk, m["group"])):
            d.owner = Piece(m["owner"], "mapping", 1.0, "approved mapping for this asset")
        if not d.email and m.get("owner_mail") and d.owner and _same(d.owner.value, m.get("owner")):
            d.email = Piece(m["owner_mail"], "mapping", 1.0, "approved mapping for this asset")

    hist = k.history_by_asset.get(ak)
    if hist:
        h = hist[0]
        agree = sum(1 for e in hist if e.group_key == h.group_key)
        conf = min(0.95, 0.85 + 0.05 * (agree - 1))
        if (ak, h.group_key) not in k.rejected:
            d.votes.append((h.group_key, "history", conf))
            why = f"same asset was with {h.group_name} in cycle {h.cycle_id}" + (f" ({agree} cycles)" if agree > 1 else "")
            if not d.group:
                d.group = Piece(h.group_name, "history", conf, why)
            if not d.owner and h.owner and _same(d.group.value, h.group_name):
                d.owner = Piece(h.owner, "history", conf, why)
            if not d.email and h.email and d.owner and _same(d.owner.value, h.owner):
                d.email = Piece(h.email, "history", conf, why)

    cmdb = f.f.get("support_group_cmdb")
    if cmdb:
        ck = k.canonical(norm_key(cmdb))
        known_group = ck in k.groups
        conf = 0.8 if known_group else 0.6
        if (ak, ck) not in k.rejected:
            d.votes.append((ck, "cmdb", conf))
            if not d.group:
                d.group = Piece(k.groups.get(ck, squash(str(cmdb))), "cmdb", conf, "Support group (CMDB) column")

    for rule in k.rules:
        if not pattern_matches(rule.pattern, f.f.get("asset")):
            continue
        rk = k.canonical(norm_key(rule.group))
        conf = min(0.9, 0.6 + 0.03 * rule.support)
        if (ak, rk) in k.rejected:
            continue
        d.votes.append((rk, "rule", conf))
        why = f"asset matches rule {rule.pattern} -> {rule.group}"
        if not d.group:
            d.group = Piece(k.groups.get(rk, rule.group), "rule", conf, why)
        if not d.owner and rule.owner and _same(d.group.value, k.groups.get(rk, rule.group)):
            d.owner = Piece(rule.owner, "rule", conf, why)
            if not d.email and rule.owner_mail:
                d.email = Piece(rule.owner_mail, "rule", conf, why)
        break

    if d.owner and not d.email:
        ok = norm_key(d.owner.value)
        if ok in k.owner_email_map:
            d.email = Piece(k.owner_email_map[ok], "owner_email_map", 1.0, "approved e-mail for this owner")
        else:
            mails = k.emails_by_owner.get(ok, set())
            if len(mails) == 1:
                d.email = Piece(next(iter(mails)), "owner_email", 0.9,
                                f"{d.owner.value} uses this address on other findings")

    if d.group and not d.owner:
        owners = k.owners_by_group.get(k.canonical(norm_key(d.group.value)), {})
        if len(owners) == 1:
            name, mail = next(iter(owners.values()))
            d.owner = Piece(name, "group_owner", 0.7, f"only known owner of {d.group.value}")
            if not d.email:
                d.email = Piece(mail, "group_owner", 0.7, f"only known owner of {d.group.value}")
    return d


def finalize(d: Draft, cfg: Config) -> None:
    inferred = d.inferred
    if not inferred:
        d.confidence, d.level = 1.0, "high"
        return
    conf = min(p.conf for p in inferred)
    if d.group and d.group.source != "sheet":
        gk = norm_key(d.group.value)
        others = {(v, src) for v, src, _ in d.votes if src != d.group.source}
        agree = {src for v, src in others if v == gk}
        disagree = {src for v, src in others if v != gk}
        conf += 0.05 * len(agree) - 0.15 * len(disagree)
    conf = max(0.0, min(1.0, conf))
    if not d.complete:
        conf = min(conf, max(0.0, cfg.resolution.threshold_medium - 0.01))
    d.confidence = round(conf, 3)
    d.level = level_for(d.confidence, cfg)


def decide(d: Draft, cfg: Config) -> str:
    if d.complete and all(p.source in APPROVED_SOURCES for p in d.inferred):
        return "auto_applied"
    if d.complete and d.level == "high" and cfg.resolution.auto_apply_high:
        return "auto_applied"
    return "pending"


def _set_cell(f: Finding, sheet_cols: dict[str, int], key: str, value: str) -> None:
    i = sheet_cols.get(key)
    if i is not None and i < len(f.row.values):
        f.row.values[i] = value


def apply_draft(f: Finding, d: Draft, cfg: Config, sheet_cols: dict[str, int]) -> None:
    assert d.group and d.owner and d.email
    f.group_name = squash(d.group.value)
    f.group_key = norm_key(f.group_name)
    f.owner = d.owner.value
    f.owner_emails = parse_emails(d.email.value)[0]
    f.held_reasons = []
    f.resolution_tier = TIER3 if d.tier == 3 else TIER2
    _set_cell(f, sheet_cols, cfg.data.group_column, f.group_name)
    _set_cell(f, sheet_cols, "owner", f.owner)
    _set_cell(f, sheet_cols, "owner_mail", f.owner_emails[0])


# ---------------------------------------------------------------------------
# run inference over an analysis


@dataclass
class InvalidLlm:
    finding: Finding
    features: dict[str, Any]
    response: dict[str, Any]
    reason: str
    model: str | None
    prompt_version: str | None


@dataclass
class AliasDraft:
    variant: str
    group: str
    confidence: float
    reason: str


@dataclass
class InferResult:
    drafts: list[Draft] = field(default_factory=list)
    invalid: list[InvalidLlm] = field(default_factory=list)
    aliases_applied: int = 0
    alias_drafts: list[AliasDraft] = field(default_factory=list)
    llm_error: str | None = None
    llm_calls: int = 0

    @property
    def pending(self) -> list[Draft]:
        return [d for d in self.drafts if d.status == "pending"]

    @property
    def applied(self) -> list[Draft]:
        return [d for d in self.drafts if d.status == "auto_applied"]


def apply_aliases(a: Analysis, k: Known, cfg: Config) -> int:
    n = 0
    for f in a.findings:
        if f.group_key and f.group_key in k.alias_map:
            f.group_name = k.alias_map[f.group_key]
            f.group_key = norm_key(f.group_name)
            _set_cell(f, a.sheet.columns, cfg.data.group_column, f.group_name)
            n += 1
    return n


def infer_all(a: Analysis, k: Known, cfg: Config, llm: "LlmClient | None" = None) -> InferResult:
    res = InferResult(aliases_applied=apply_aliases(a, k, cfg))
    email_statuses = {norm_key(x) for x in cfg.data.email_statuses}
    tier2 = cfg.resolution.tier2_enabled
    if not tier2 and llm is None:
        _refresh_emailable(a, email_statuses)
        return res
    for f in a.findings:
        if not f.held or not set(f.held_reasons) <= RESOLVABLE:
            continue
        d = propose_tier2(f, k) if tier2 else _given(f)
        if llm is not None and not d.complete and res.llm_calls < cfg.llm.max_rows_per_run:
            from vmtool.llm.client import LlmError
            from vmtool.llm.propose import llm_propose

            try:
                res.llm_calls += 1
                bad = llm_propose(d, k, cfg, llm)
                if bad:
                    res.invalid.append(bad)
            except LlmError as e:
                res.llm_error = str(e)
                log.warning("LLM unavailable, remaining rows are held: %s", e)
                llm = None
        if not d.inferred:
            continue
        finalize(d, cfg)
        d.status = decide(d, cfg)
        if d.status == "auto_applied":
            apply_draft(f, d, cfg, a.sheet.columns)
        else:
            f.held_reasons = [HELD_PENDING, *[r for r in f.held_reasons if r != HELD_PENDING]]
        res.drafts.append(d)
    _refresh_emailable(a, email_statuses)
    return res


def _refresh_emailable(a: Analysis, email_statuses: set[str]) -> None:
    for f in a.findings:
        f.emailable = not f.held and norm_key(f.f.get("status")) in email_statuses


def alias_suggestions(group_names: list[str], counts: dict[str, int], k: Known,
                      first_seen: dict[str, str | None]) -> list[AliasDraft]:
    """Pairs that look like spellings of one group. The established/larger name is proposed as canonical."""
    out = []
    for a, b in similar_names(group_names):
        ka, kb = norm_key(a), norm_key(b)
        if ka in k.alias_map or kb in k.alias_map:
            continue

        def rank(n: str) -> tuple:
            return (first_seen.get(norm_key(n)) or "99999999-99", -counts.get(norm_key(n), 0))

        canonical, variant = (a, b) if rank(a) <= rank(b) else (b, a)
        pair = (norm_key(variant), norm_key(canonical))
        if pair in k.rejected_alias or pair in k.pending_alias:
            continue
        out.append(AliasDraft(variant, canonical, 0.7,
                              f"'{variant}' looks like a spelling of '{canonical}' (same words, abbreviated or similar)"))
    return out


# ---------------------------------------------------------------------------
# persistence (pipeline only; replay never calls this)


def persist(s: Session, cfg: Config, cycle_id: str, res: InferResult) -> None:
    wanted = [d.finding.row_number for d in res.drafts] + [b.finding.row_number for b in res.invalid]
    ids: dict[int, int] = {}
    for start in range(0, len(wanted), 5000):  # only the rows that need an id, in chunks
        ids.update(s.execute(select(FindingRow.row_number, FindingRow.id).where(
            FindingRow.cycle_id == cycle_id, FindingRow.row_number.in_(wanted[start:start + 5000]))).all())
    now = repo.now()
    for d in res.drafts:
        s.add(Suggestion(
            cycle_id=cycle_id, finding_id=ids.get(d.finding.row_number), row_number=d.finding.row_number, kind="owner",
            tier=d.tier, source=d.source, features=d.features, suggested=d.suggested(), confidence=d.confidence,
            level=d.level, reason=d.reason, model=d.model, prompt_version=d.prompt_version, status=d.status,
            created_at=now))
    for bad in res.invalid:
        s.add(Suggestion(
            cycle_id=cycle_id, finding_id=ids.get(bad.finding.row_number), row_number=bad.finding.row_number,
            kind="owner", tier=3, source="llm", features=bad.features,
            suggested={"group": bad.response.get("support_group"), "owner": bad.response.get("owner"), "owner_mail": None},
            confidence=0.0, level="low", reason=f"rejected by validation: {bad.reason}", model=bad.model,
            prompt_version=bad.prompt_version, status="invalid", created_at=now))
    for al in res.alias_drafts:
        s.add(Suggestion(
            cycle_id=cycle_id, kind="alias", tier=2, source="similar_name",
            features={"variant": al.variant, "group": al.group}, suggested={"variant": al.variant, "group": al.group},
            confidence=al.confidence, level=level_for(al.confidence, cfg), reason=al.reason, status="pending",
            created_at=now))
    repo.add_event(s, cycle_id, "inference", suggestions=len(res.drafts), auto_applied=len(res.applied),
                   pending=len(res.pending), invalid=len(res.invalid), aliases=len(res.alias_drafts),
                   llm_calls=res.llm_calls, llm_error=res.llm_error)

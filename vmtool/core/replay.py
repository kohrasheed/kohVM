"""Replay owner resolution for a past cycle with different settings, without touching live data.

The archived sheet is re-read and resolved again using only what was known when the cycle ran
(mappings, rules and history created before it), with the thresholds / model / prompt given.
The result is compared with what happened live and with the human decisions taken since.
Nothing is written to the database; a report file is written if asked.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from vmtool.config import Config
from vmtool.core.findings import analyze
from vmtool.core.infer import build_known, infer_all
from vmtool.core.sheet import read_master
from vmtool.core.split import write_table
from vmtool.core.text import norm_key
from vmtool.store.models import Cycle, Suggestion


class ReplayError(ValueError):
    pass


@dataclass
class ReplayRow:
    row: int
    asset: Any
    live_status: str | None
    live_level: str | None
    live_value: str
    replay_status: str | None
    replay_level: str | None
    replay_confidence: float | None
    replay_value: str
    replay_source: str
    human: str  # final human value, "rejected", or "" if undecided
    verdict: str  # right | wrong | undecided | -


@dataclass
class ReplayResult:
    cycle_id: str
    settings: dict[str, Any]
    rows: list[ReplayRow] = field(default_factory=list)
    summary: dict[str, Any] = field(default_factory=dict)


def _fmt(v: dict | None) -> str:
    if not v or not v.get("group"):
        return ""
    return f"{v.get('group')} / {v.get('owner') or '?'}"


def _same(a: dict | None, b: dict | None) -> bool:
    return bool(a and b) and norm_key(a.get("group")) == norm_key(b.get("group")) \
        and norm_key(a.get("owner")) == norm_key(b.get("owner"))


def replay(s: Session, cfg: Config, cycle_id: str, llm: Any = None) -> ReplayResult:
    cyc = s.get(Cycle, cycle_id)
    if cyc is None or cyc.status not in ("completed", "closed"):
        raise ReplayError(f"no completed cycle {cycle_id}")
    archived = cfg.archive_dir / cycle_id / cyc.source_filename
    if not archived.is_file():
        raise ReplayError(f"archived sheet missing: {archived}")
    a = analyze(read_master(archived.read_bytes(), cfg, archived.name), cfg)
    known = build_known(s, cfg, a, exclude_cycle=cycle_id, as_of=cyc.created_at)
    res = infer_all(a, known, cfg, llm)

    live = {sg.row_number: sg for sg in s.scalars(select(Suggestion).where(
        Suggestion.cycle_id == cycle_id, Suggestion.kind == "owner", Suggestion.status != "invalid"))}
    drafts = {d.finding.row_number: d for d in res.drafts}
    out = ReplayResult(cycle_id, {
        "threshold_high": cfg.resolution.threshold_high, "threshold_medium": cfg.resolution.threshold_medium,
        "auto_apply_high": cfg.resolution.auto_apply_high, "tier2": cfg.resolution.tier2_enabled,
        "llm_model": getattr(llm, "model", None)})
    for n in sorted(set(live) | set(drafts)):
        sg, d = live.get(n), drafts.get(n)
        human_val: dict | None = None
        human = ""
        if sg is not None:
            if sg.status == "approved":
                human_val = sg.suggested
            elif sg.status == "corrected":
                human_val = sg.corrected
            elif sg.status == "rejected":
                human = "rejected"
            elif sg.status == "auto_applied" and sg.outcome == "confirmed":
                human_val = sg.suggested
            elif sg.status == "auto_applied" and sg.outcome == "misrouted":
                human = "misrouted"
        if human_val:
            human = _fmt(human_val)
        rv = d.suggested() if d else None
        if d is None:
            verdict = "-"
        elif human_val:
            verdict = "right" if _same(rv, human_val) else "wrong"
        elif human in ("rejected", "misrouted"):
            verdict = "wrong" if sg and _same(rv, sg.suggested) else "undecided"
        else:
            verdict = "undecided"
        out.rows.append(ReplayRow(
            row=n, asset=(d.features if d else sg.features).get("asset"),
            live_status=sg.status if sg else None, live_level=sg.level if sg else None,
            live_value=_fmt(sg.suggested) if sg else "",
            replay_status=d.status if d else None, replay_level=d.level if d else None,
            replay_confidence=d.confidence if d else None, replay_value=_fmt(rv), replay_source=d.source if d else "",
            human=human, verdict=verdict))

    rows = out.rows
    auto = [r for r in rows if r.replay_status == "auto_applied"]
    decided = [r for r in rows if r.verdict in ("right", "wrong")]
    out.summary = {
        "live_suggestions": len(live),
        "replay_suggestions": len(drafts),
        "changed_value": sum(1 for r in rows if r.live_value != r.replay_value),
        "changed_level": sum(1 for r in rows if r.live_level != r.replay_level),
        "would_auto_apply": len(auto),
        "auto_right": sum(1 for r in auto if r.verdict == "right"),
        "auto_wrong": sum(1 for r in auto if r.verdict == "wrong"),
        "agree_with_humans": f"{sum(1 for r in decided if r.verdict == 'right')}/{len(decided)}",
        "llm_error": res.llm_error,
    }
    return out


def write_replay(result: ReplayResult, path: Path) -> Path:
    headers = ["Row", "Asset", "Live status", "Live level", "Live suggestion", "Replay status", "Replay level",
               "Replay confidence", "Replay suggestion", "Replay source", "Human decision", "Verdict"]
    rows = [[r.row, r.asset, r.live_status, r.live_level, r.live_value, r.replay_status, r.replay_level,
             r.replay_confidence, r.replay_value, r.replay_source, r.human, r.verdict] for r in result.rows]
    rows.append([])
    rows += [[f"summary: {k}", str(v)] for k, v in {**result.settings, **result.summary}.items()]
    write_table(path, headers, rows, "Replay")
    return path


def default_path(cfg: Config, cycle_id: str) -> Path:
    return cfg.cycles_dir / cycle_id / "replay" / f"replay_{datetime.now():%Y%m%d-%H%M%S}.xlsx"

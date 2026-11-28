"""Synthetic master sheets for tests and demos. Deterministic for a given seed.

All names and addresses are fictional; mail domain is example.com.
"""

from __future__ import annotations

import random
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from openpyxl import Workbook

from vmtool.config import DEFAULT_COLUMNS

BASE_DATE = date(2026, 11, 20)

GROUPS: list[tuple[str, str, list[str]]] = [
    ("Network Operations", "NET", ["Omar Haddad", "Lina Saleh", "Tariq Nasser"]),
    ("Windows Server Team", "WIN", ["Sara Khalil", "Yousef Amin"]),
    ("Linux Platform", "LNX", ["Maya Rahman", "Karim Aziz", "Dana Fares"]),
    ("Database Services", "DB", ["Hadi Mansour", "Rania Odeh"]),
    ("Web Hosting", "WEB", ["Nour Hamdan", "Samir Daher"]),
    ("Security Engineering", "SEC", ["Layla Barakat", "Fadi Issa"]),
    ("Middleware", "MW", ["Ziad Kanaan"]),
    ("End User Computing", "EUC", ["Huda Saad", "Majed Tamimi"]),
    ("Storage and Backup", "STG", ["Basel Qasem", "Reem Jaber"]),
    ("Cloud Infrastructure", "CLD", ["Adel Shami", "Mona Yassin", "Iyad Hourani"]),
]
ASSET_TYPES = {
    "NET": "Network device", "WIN": "Windows server", "LNX": "Linux server", "DB": "Database server",
    "WEB": "Web server", "SEC": "Security appliance", "MW": "Application server", "EUC": "Workstation",
    "STG": "Storage array", "CLD": "Virtual machine",
}
ENVS = [("Production", "PRD", 5), ("DR", "DR", 2), ("Development", "DEV", 2), ("Test", "TST", 1)]
SOFTWARE = [
    ("OpenSSL", "3.0.7", "3.0.13", "Upgrade OpenSSL to 3.0.13 or later", "CVE-2023-0286, CVE-2023-0215"),
    ("Apache HTTP Server", "2.4.54", "2.4.58", "Apply vendor update 2.4.58", "CVE-2023-25690, QID 150675"),
    ("Microsoft Windows Server 2019", "10.0.17763.4252", "10.0.17763.5329", "Install the latest cumulative update", "CVE-2024-21338"),
    ("OpenSSH", "8.9p1", "9.6p1", "Upgrade OpenSSH to 9.6p1", "CVE-2023-48795, QID 38913"),
    ("Oracle Java SE", "8u361", "8u401", "Update Java runtime to 8u401", "CVE-2024-20918"),
    ("PostgreSQL", "13.9", "13.14", "Minor version upgrade to 13.14", "CVE-2024-0985"),
    ("Microsoft SQL Server 2017", "14.0.3456", "14.0.3465", "Apply the latest GDR", "CVE-2024-21318"),
    ("nginx", "1.22.0", "1.24.0", "Upgrade nginx to 1.24.0", "CVE-2022-41741, CVE-2022-41742"),
    ("Google Chrome", "118.0.5993", "120.0.6099", "Update browser via software center", "CVE-2023-6345"),
    ("VMware Tools", "12.1.0", "12.3.5", "Upgrade VMware Tools to 12.3.5", "CVE-2023-34058"),
    ("Cisco IOS XE", "17.6.3", "17.9.4a", "Upgrade IOS XE per Cisco advisory", "CVE-2023-20198, QID 317349"),
    ("Apache Log4j", "2.14.1", "2.17.1", "Replace log4j-core with 2.17.1", "CVE-2021-44228, CVE-2021-45046"),
    ("Microsoft .NET Runtime", "6.0.16", "6.0.26", "Install .NET 6.0.26", "CVE-2024-21319"),
    ("curl", "7.81.0", "8.4.0", "Upgrade curl to 8.4.0", "CVE-2023-38545"),
    ("Samba", "4.15.5", "4.17.12", "Upgrade Samba to 4.17.12", "CVE-2023-3961"),
]
TICKET_STATES = ["New", "Assigned", "In Progress", "Pending Vendor", "Resolved"]
STATUSES = [("New", 45), ("In Progress", 30), ("Resolved", 15), ("Risk Accepted", 10)]


def email_for(name: str) -> str:
    first, *rest = name.lower().split()
    return f"{first}.{'.'.join(rest)}@example.com"


def severity_for(qds: int) -> str:
    return "Critical" if qds >= 90 else "High" if qds >= 70 else "Medium" if qds >= 40 else "Low"


def _weighted(rng: random.Random, items: list[tuple[Any, int]]) -> Any:
    return rng.choices([i[0] for i in items], weights=[i[1] for i in items])[0]


@dataclass
class Synthetic:
    rows: list[dict[str, Any]]
    manifest: dict[str, list[int]] = field(default_factory=dict)  # mess type -> 0-based row indexes


def clean_row(rng: random.Random, group: tuple[str, str, list[str]], asset_no: int, sw: tuple) -> dict[str, Any]:
    gname, gcode, owners = group
    env, envcode = _weighted(rng, [((e, c), w) for e, c, w in ENVS])
    qds = rng.randint(5, 100)
    sev = severity_for(qds)
    counts = {"Critical": 0, "High": 0, "Medium": 0, "Low": 0}
    counts[sev] = rng.randint(1, 4)
    for lower in ["Critical", "High", "Medium", "Low"][["Critical", "High", "Medium", "Low"].index(sev) + 1:]:
        counts[lower] = rng.randint(0, 5)
    first = BASE_DATE - timedelta(days=rng.randint(3, 220))
    last = min(BASE_DATE, first + timedelta(days=rng.randint(0, 200)))
    status = _weighted(rng, STATUSES)
    owner = rng.choice(owners)
    has_ticket = rng.random() < 0.8
    software, inst, fixed, fix, ids = sw
    return {
        "severity": sev,
        "worst_qds": qds,
        "n_critical": counts["Critical"],
        "n_high": counts["High"],
        "n_medium": counts["Medium"],
        "n_low": counts["Low"],
        "cvss": round(rng.uniform(3.0, 10.0), 1),
        "software": software,
        "installed_version": inst,
        "fixed_version": fixed,
        "fix": fix,
        "vuln_ids": ids,
        "status": status,
        "confirmed": rng.choice(["Confirmed", "Potential", "Confirmed, Potential"]),
        "reported_by": rng.choice(["Qualys", "Defender", "Defender, Qualys"]),
        "first_found": first.isoformat(),
        "last_found": last.isoformat(),
        "exposure": "External" if rng.random() < 0.15 else "Internal",
        "asset": f"{envcode}-{gcode}-{asset_no:03d}",
        "asset_type": ASSET_TYPES[gcode],
        "environment": env,
        "ticket_ref": f"INC{rng.randint(1000000, 9999999)}" if has_ticket else None,
        "ticket_state": rng.choice(TICKET_STATES) if has_ticket else None,
        "support_group": gname,
        "owner": owner,
        "owner_mail": email_for(owner),
        "support_group_cmdb": gname,
    }


def build(rows: int = 400, seed: int = 7, messy: bool = True, duplicates: int = 6) -> Synthetic:
    rng = random.Random(seed)
    out: list[dict[str, Any]] = []
    used: set[tuple[str, str]] = set()
    while len(out) < rows:
        g = rng.choice(GROUPS)
        sw = rng.choice(SOFTWARE)
        r = clean_row(rng, g, rng.randint(1, 120), sw)
        k = (r["asset"], r["software"])
        if k in used:
            continue
        used.add(k)
        out.append(r)

    syn = Synthetic(out)
    if not messy:
        return syn

    idx = list(range(rows))
    rng.shuffle(idx)
    take = lambda pct: [idx.pop() for _ in range(max(1, round(rows * pct)))]  # noqa: E731

    syn.manifest["blank_owner"] = take(0.02)
    syn.manifest["blank_owner_mail"] = take(0.02)
    syn.manifest["invalid_owner_mail"] = take(0.02)
    syn.manifest["blank_support_group"] = take(0.02)
    syn.manifest["cmdb_mismatch"] = take(0.05)
    for i in syn.manifest["blank_owner"]:
        out[i]["owner"] = None
    for i in syn.manifest["blank_owner_mail"]:
        out[i]["owner_mail"] = None
    for n, i in enumerate(syn.manifest["invalid_owner_mail"]):
        base = out[i]["owner_mail"].split("@")[0]
        out[i]["owner_mail"] = [f"{base}@", f"{base.replace('.', ' ')}@example.com", f"{base}.example.com"][n % 3]
    for i in syn.manifest["blank_support_group"]:
        out[i]["support_group"] = None  # CMDB still filled: the tier-2 signal for phase 6
    for i in syn.manifest["cmdb_mismatch"]:
        others = [g[0] for g in GROUPS if g[0] != out[i]["support_group_cmdb"]]
        out[i]["support_group_cmdb"] = rng.choice(others)

    # Spelling variants on otherwise-clean Network Operations rows.
    net = [i for i in idx if out[i]["support_group"] == "Network Operations"]
    syn.manifest["variant_network_ops"] = net[: max(1, len(net) // 4)]
    syn.manifest["variant_case_space"] = net[max(1, len(net) // 4): max(2, len(net) // 4 + 3)]
    for i in syn.manifest["variant_network_ops"]:
        out[i]["support_group"] = "Network Ops"
    for i in syn.manifest["variant_case_space"]:
        out[i]["support_group"] = "  network   operations "

    syn.manifest["blank_ticket"] = [i for i, r in enumerate(out) if r["ticket_ref"] is None]

    dup_src = rng.sample(range(rows), duplicates)
    syn.manifest["duplicate_of"] = dup_src
    for i in dup_src:
        out.append(dict(out[i]))
    return syn


def next_cycle(prev: list[dict[str, Any]], seed: int = 11, fix_share: float = 0.1, new_rows: int = 20) -> list[dict[str, Any]]:
    """Following week's export: some findings disappear, some flip to Resolved, some are new."""
    rng = random.Random(seed)
    rows = [dict(r) for r in prev]
    open_idx = [i for i, r in enumerate(rows) if r["status"] in ("New", "In Progress")]
    rng.shuffle(open_idx)
    k = int(len(open_idx) * fix_share)
    drop = set(open_idx[:k])
    for i in open_idx[k: 2 * k]:
        rows[i]["status"] = "Resolved"
    rows = [r for i, r in enumerate(rows) if i not in drop]
    used = {(r["asset"], r["software"]) for r in rows}
    while new_rows:
        r = clean_row(rng, rng.choice(GROUPS), rng.randint(121, 240), rng.choice(SOFTWARE))
        r["status"] = "New"
        if (r["asset"], r["software"]) not in used:
            used.add((r["asset"], r["software"]))
            rows.append(r)
            new_rows -= 1
    return rows


SAMPLE_ROWS: list[dict[str, Any]] = [
    {"severity": "Critical", "worst_qds": 95, "n_critical": 2, "n_high": 1, "n_medium": 0, "n_low": 0, "cvss": 9.8,
     "software": "Apache Log4j", "installed_version": "2.14.1", "fixed_version": "2.17.1",
     "fix": "Replace log4j-core with 2.17.1", "vuln_ids": "CVE-2021-44228, CVE-2021-45046", "status": "New",
     "confirmed": "Confirmed", "reported_by": "Defender, Qualys", "first_found": "2026-10-02",
     "last_found": "2026-11-25", "exposure": "External", "asset": "DR-WEB-001", "asset_type": "Web server",
     "environment": "DR", "ticket_ref": "INC4410021", "ticket_state": "Assigned", "support_group": "Web Hosting",
     "owner": "Nour Hamdan", "owner_mail": "nour.hamdan@example.com", "support_group_cmdb": "Web Hosting"},
    {"severity": "High", "worst_qds": 82, "n_critical": 0, "n_high": 3, "n_medium": 2, "n_low": 0, "cvss": 8.1,
     "software": "OpenSSH", "installed_version": "8.9p1", "fixed_version": "9.6p1", "fix": "Upgrade OpenSSH to 9.6p1",
     "vuln_ids": "CVE-2023-48795, QID 38913", "status": "In Progress", "confirmed": "Confirmed",
     "reported_by": "Qualys", "first_found": "2026-09-14", "last_found": "2026-11-25", "exposure": "Internal",
     "asset": "PRD-LNX-014", "asset_type": "Linux server", "environment": "Production", "ticket_ref": "INC4409876",
     "ticket_state": "In Progress", "support_group": "Linux Platform", "owner": "Maya Rahman",
     "owner_mail": "maya.rahman@example.com", "support_group_cmdb": "Linux Platform"},
    {"severity": "Medium", "worst_qds": 55, "n_critical": 0, "n_high": 0, "n_medium": 4, "n_low": 1, "cvss": 6.5,
     "software": "Microsoft Windows Server 2019", "installed_version": "10.0.17763.4252",
     "fixed_version": "10.0.17763.5329", "fix": "Install the latest cumulative update", "vuln_ids": "CVE-2024-21338",
     "status": "New", "confirmed": "Potential", "reported_by": "Defender", "first_found": "2026-11-01",
     "last_found": "2026-11-25", "exposure": "Internal", "asset": "PRD-WIN-031", "asset_type": "Windows server",
     "environment": "Production", "ticket_ref": None, "ticket_state": None, "support_group": "Windows Server Team",
     "owner": "Sara Khalil", "owner_mail": "sara.khalil@example.com", "support_group_cmdb": "Windows Server Team"},
    {"severity": "Critical", "worst_qds": 91, "n_critical": 1, "n_high": 0, "n_medium": 0, "n_low": 0, "cvss": 10.0,
     "software": "Cisco IOS XE", "installed_version": "17.6.3", "fixed_version": "17.9.4a",
     "fix": "Upgrade IOS XE per Cisco advisory", "vuln_ids": "CVE-2023-20198, QID 317349", "status": "New",
     "confirmed": "Confirmed", "reported_by": "Qualys", "first_found": "2026-11-18", "last_found": "2026-11-25",
     "exposure": "External", "asset": "PRD-NET-002", "asset_type": "Network device", "environment": "Production",
     "ticket_ref": "INC4412001", "ticket_state": "New", "support_group": "Network Operations",
     "owner": "Omar Haddad", "owner_mail": "omar.haddad@example.com", "support_group_cmdb": "Network Operations"},
    {"severity": "Low", "worst_qds": 22, "n_critical": 0, "n_high": 0, "n_medium": 0, "n_low": 3, "cvss": 3.7,
     "software": "curl", "installed_version": "7.81.0", "fixed_version": "8.4.0", "fix": "Upgrade curl to 8.4.0",
     "vuln_ids": "CVE-2023-38545", "status": "Resolved", "confirmed": "Confirmed", "reported_by": "Defender",
     "first_found": "2026-08-20", "last_found": "2026-11-10", "exposure": "Internal", "asset": "DEV-LNX-007",
     "asset_type": "Linux server", "environment": "Development", "ticket_ref": "INC4398120",
     "ticket_state": "Resolved", "support_group": "Linux Platform", "owner": "Karim Aziz",
     "owner_mail": "karim.aziz@example.com", "support_group_cmdb": "Linux Platform"},
    {"severity": "High", "worst_qds": 74, "n_critical": 0, "n_high": 1, "n_medium": 1, "n_low": 0, "cvss": 7.5,
     "software": "PostgreSQL", "installed_version": "13.9", "fixed_version": "13.14",
     "fix": "Minor version upgrade to 13.14", "vuln_ids": "CVE-2024-0985", "status": "Risk Accepted",
     "confirmed": "Confirmed", "reported_by": "Qualys", "first_found": "2026-07-03", "last_found": "2026-11-25",
     "exposure": "Internal", "asset": "PRD-DB-005", "asset_type": "Database server", "environment": "Production",
     "ticket_ref": "INC4380555", "ticket_state": "Pending Vendor", "support_group": "Database Services",
     "owner": "Hadi Mansour", "owner_mail": "hadi.mansour@example.com", "support_group_cmdb": "Database Services"},
    {"severity": "High", "worst_qds": 88, "n_critical": 0, "n_high": 2, "n_medium": 0, "n_low": 0, "cvss": 8.8,
     "software": "nginx", "installed_version": "1.22.0", "fixed_version": "1.24.0", "fix": "Upgrade nginx to 1.24.0",
     "vuln_ids": "CVE-2022-41741, CVE-2022-41742", "status": "New", "confirmed": "Confirmed, Potential",
     "reported_by": "Defender, Qualys", "first_found": "2026-10-28", "last_found": "2026-11-25",
     "exposure": "External", "asset": "PRD-WEB-012", "asset_type": "Web server", "environment": "Production",
     "ticket_ref": None, "ticket_state": None, "support_group": "Web Hosting", "owner": "Samir Daher",
     "owner_mail": "samir.daher@example.com", "support_group_cmdb": "Web Hosting"},
]


def write_master(path: Path, rows: list[dict[str, Any]], include_mailbox: bool = False,
                 headers: dict[str, str] | None = None) -> Path:
    cols = dict(headers or DEFAULT_COLUMNS)
    if not include_mailbox:
        cols.pop("support_group_mail", None)
    wb = Workbook()
    ws = wb.active
    ws.title = "Findings"
    ws.append(list(cols.values()))
    for n, r in enumerate(rows, start=1):
        vals = {**r, "no": n}
        if include_mailbox and "support_group_mail" not in r and r.get("support_group"):
            vals["support_group_mail"] = f"{r['support_group'].split()[0].lower()}-team@example.com"
        ws.append([vals.get(k) for k in cols])
    path.parent.mkdir(parents=True, exist_ok=True)
    wb.save(path)
    return path


def write_demo_mail(cfg: Any, cycle_id: str) -> None:
    """Drop a few replies, an out-of-office and a bounce into the FakeProvider incoming folder."""
    from datetime import datetime as _dt
    from email.message import EmailMessage
    from email.utils import format_datetime, make_msgid

    from sqlalchemy import select

    from vmtool.store.db import make_session_factory
    from vmtool.store.models import OutboundMessage

    with make_session_factory(cfg)() as s:
        msgs = {m.tracking_id.rsplit("-", 1)[1].rstrip("]"): m for m in s.scalars(
            select(OutboundMessage).where(OutboundMessage.cycle_id == cycle_id, OutboundMessage.kind == "initial",
                                          OutboundMessage.status == "sent"))}
    inc = cfg.data_root / "outbox" / "incoming"
    inc.mkdir(parents=True, exist_ok=True)
    plan = [("WINST", "RE: ", "sara.khalil@example.com", {}, "Working on it."),
            ("WEBH", "RE: ", "nour.hamdan@example.com", {}, "Thanks, patching this week."),
            ("DATS", "RE: ", "hadi.mansour@example.com", {}, "Noted."),
            ("LINP", "Automatic reply: ", "maya.rahman@example.com", {"Auto-Submitted": "auto-replied"}, "Out of office."),
            ("MID", "Undeliverable: ", "MAILER-DAEMON@example.com", {}, "Delivery failed: ziad.kanaan@example.com")]
    for code, prefix, sender, headers, body in plan:
        m0 = msgs.get(code)
        if m0 is None:
            continue
        m = EmailMessage()
        m["From"], m["To"], m["Subject"] = sender, "vmtool@localhost", prefix + m0.subject
        m["Date"], m["Message-ID"] = format_datetime(_dt.now().astimezone()), make_msgid()
        for k, v in headers.items():
            m[k] = v
        m.set_content(body)
        (inc / f"demo_{code}.eml").write_bytes(bytes(m))


def write_all(out_dir: Path, rows: int = 400, seed: int = 7) -> list[Path]:
    syn = build(rows=rows, seed=seed)
    return [
        write_master(out_dir / "sample_master.xlsx", SAMPLE_ROWS),
        write_master(out_dir / "synthetic_master.xlsx", syn.rows),
        write_master(out_dir / "synthetic_master_next.xlsx", next_cycle(syn.rows)),
    ]

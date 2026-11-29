"""Group findings per support group and work out recipients."""

from __future__ import annotations

import difflib
from collections import Counter
from dataclasses import dataclass, field
from typing import Callable

from vmtool.core.findings import Analysis, Finding
from vmtool.core.text import norm_key, parse_emails


@dataclass
class Owner:
    name: str
    email: str


@dataclass
class Group:
    key: str
    name: str
    code: str
    slug: str
    findings: list[Finding] = field(default_factory=list)  # all resolved findings
    spellings: list[str] = field(default_factory=list)  # distinct spellings seen this cycle
    owners: list[Owner] = field(default_factory=list)  # from emailable findings only
    mailboxes: list[str] = field(default_factory=list)
    invalid_mailboxes: list[str] = field(default_factory=list)

    @property
    def emailable(self) -> list[Finding]:
        return [f for f in self.findings if f.emailable]

    @property
    def recipients(self) -> list[str]:
        out: list[str] = []
        for addr in [o.email for o in self.owners] + self.mailboxes:
            if addr not in out:
                out.append(addr)
        return out


# key, display name -> (code, slug, stored display name)
GroupIdentity = Callable[[str, str], tuple[str, str, str]]


def consolidate(analysis: Analysis, identity: GroupIdentity) -> list[Group]:
    by_key: dict[str, list[Finding]] = {}
    for f in analysis.ready:
        assert f.group_key and f.group_name
        by_key.setdefault(f.group_key, []).append(f)

    groups: list[Group] = []
    for key, items in by_key.items():
        spellings = Counter(f.group_name for f in items)
        # Most common spelling wins; ties go to the first one seen.
        display = max(spellings, key=lambda s: (spellings[s], -list(spellings).index(s)))
        code, slug, name = identity(key, display)
        g = Group(key=key, name=name, code=code, slug=slug, findings=items, spellings=sorted(spellings))

        seen: set[str] = set()
        for f in g.emailable:
            for addr in f.owner_emails:
                if addr not in seen:
                    seen.add(addr)
                    g.owners.append(Owner(name=f.owner or "", email=addr))
        g.owners.sort(key=lambda o: (o.name.casefold(), o.email))

        if g.emailable:
            for f in items:
                valid, invalid = parse_emails(f.f.get("support_group_mail"))
                g.mailboxes += [a for a in valid if a not in g.mailboxes]
                g.invalid_mailboxes += [a for a in invalid if a not in g.invalid_mailboxes]
        groups.append(g)

    groups.sort(key=lambda g: g.name.casefold())
    return groups


def _abbreviates(short: str, long: str) -> bool:
    """'ops' abbreviates 'operations': same first letter, remaining letters appear in order."""
    if not short or not long or short[0] != long[0]:
        return False
    it = iter(long)
    return all(ch in it for ch in short)


def _token_prefix_match(a: str, b: str) -> bool:
    """'network ops' ~ 'network operations': same word count, each word abbreviates the other."""
    ta, tb = a.split(), b.split()
    if len(ta) != len(tb) or ta == tb:
        return False
    return all(_abbreviates(x, y) or _abbreviates(y, x) for x, y in zip(ta, tb))


def _sibling_names(a: str, b: str) -> bool:
    """Two teams rather than a misspelling: a whole word differs ('... North' / '... South'),
    or one name is the other plus extra words ('Network Operations' / 'Network Operations East')."""
    ta, tb = a.split(), b.split()
    if len(ta) != len(tb):
        short, long = sorted((ta, tb), key=len)
        return long[: len(short)] == short or long[-len(short):] == short
    return any(x != y and not (_abbreviates(x, y) or _abbreviates(y, x))
               and difflib.SequenceMatcher(None, x, y).ratio() < 0.8 for x, y in zip(ta, tb))


def similar_names(names: list[str], ratio: float = 0.85) -> list[tuple[str, str]]:
    """Pairs of distinct group names that look like spelling variants. Reported, never merged."""
    keyed = sorted({norm_key(n): n for n in names}.items())
    pairs: list[tuple[str, str]] = []
    for i, (ka, a) in enumerate(keyed):
        for kb, b in keyed[i + 1:]:
            if _sibling_names(ka, kb):
                continue
            if _token_prefix_match(ka, kb) or difflib.SequenceMatcher(None, ka, kb).ratio() >= ratio:
                pairs.append((a, b))
    return pairs

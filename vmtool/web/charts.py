"""Server-rendered SVG charts. No JavaScript, no external library; colours come from app.css classes
(so the strict CSP needs no inline styles)."""

from __future__ import annotations

from html import escape

from markupsafe import Markup

SEVERITY_CLASS = {"critical": "c-crit", "high": "c-high", "medium": "c-med", "low": "c-low"}
# E-mail states use the status colours, never the severity ones (design system: two vocabularies).
STATE_CLASS = {"replied": "c-ok", "sent": "c-info", "reminded": "c-warn", "no reply (max reminders)": "c-danger",
               "draft only": "c-neutral", "not mailed": "c-neutral"}
PALETTE = ["c-p0", "c-p1", "c-p2", "c-p3", "c-p4", "c-p5"]


def css_class(label: str, i: int) -> str:
    key = label.lower()
    return SEVERITY_CLASS.get(key) or STATE_CLASS.get(key) or PALETTE[i % len(PALETTE)]


def hbar(data: dict[str, int | float], width: int = 380, label_w: int = 120, row_h: int = 22,
         title: str = "") -> Markup:
    """Horizontal bars with the value printed at the end of each bar."""
    items = list(data.items())
    if not items:
        return Markup('<p class="muted">No data.</p>')
    top = max((v for _, v in items), default=0) or 1
    bar_w = width - label_w - 48
    h = row_h * len(items) + 4
    parts = [f'<svg class="chart" viewBox="0 0 {width} {h}" width="{width}" height="{h}" role="img" '
             f'aria-label="{escape(title or "bar chart")}">']
    for i, (label, v) in enumerate(items):
        y = i * row_h + 2
        w = max(0.0, bar_w * (v / top))
        parts.append(f'<text class="lbl" x="{label_w - 6}" y="{y + row_h * 0.68:.1f}" text-anchor="end">'
                     f'{escape(str(label)[:22])}</text>')
        parts.append(f'<rect class="{css_class(str(label), i)}" x="{label_w}" y="{y + 3}" width="{w:.1f}" '
                     f'height="{row_h - 8}" rx="2"><title>{escape(str(label))}: {v}</title></rect>')
        parts.append(f'<text class="val" x="{label_w + w + 5:.1f}" y="{y + row_h * 0.68:.1f}">{v}</text>')
    parts.append("</svg>")
    return Markup("".join(parts))


def stacked_columns(labels: list[str], series: dict[str, list[int]], width: int = 760, height: int = 220) -> Markup:
    """Stacked columns per cycle (oldest left), one segment per series (e.g. severity)."""
    if not labels:
        return Markup('<p class="muted">No cycles yet.</p>')
    n = len(labels)
    totals = [sum(series[k][i] for k in series) for i in range(n)]
    top = max(totals) or 1
    pad_l, pad_b, pad_t = 36, 34, 14
    plot_h = height - pad_b - pad_t
    col_w = (width - pad_l - 10) / n
    bw = min(48.0, col_w * 0.6)
    parts = [f'<svg class="chart" viewBox="0 0 {width} {height}" width="100%" role="img" aria-label="trend">']
    for frac in (0, 0.5, 1):
        y = pad_t + plot_h * (1 - frac)
        parts.append(f'<line class="grid" x1="{pad_l}" x2="{width - 6}" y1="{y:.1f}" y2="{y:.1f}"/>'
                     f'<text class="axis" x="{pad_l - 4}" y="{y + 4:.1f}" text-anchor="end">{round(top * frac)}</text>')
    for i, lab in enumerate(labels):
        x = pad_l + i * col_w + (col_w - bw) / 2
        y = pad_t + plot_h
        for j, (name, vals) in enumerate(series.items()):
            v = vals[i]
            if not v:
                continue
            hgt = plot_h * v / top
            y -= hgt
            parts.append(f'<rect class="{css_class(name, j)}" x="{x:.1f}" y="{y:.1f}" width="{bw:.1f}" '
                         f'height="{hgt:.1f}"><title>{escape(lab)} {escape(name)}: {v}</title></rect>')
        parts.append(f'<text class="val" x="{x + bw / 2:.1f}" y="{y - 3:.1f}" text-anchor="middle">{totals[i]}</text>')
        parts.append(f'<text class="axis" x="{x + bw / 2:.1f}" y="{height - pad_b + 14}" text-anchor="middle">'
                     f'{escape(lab[2:8] + "-" + lab[9:] if len(lab) == 11 else lab)}</text>')
    parts.append("</svg>")
    legend = "".join(f'<span class="key"><i class="sw {css_class(k, j)}"></i>{escape(k)}</span>'
                     for j, k in enumerate(series))
    return Markup("".join(parts) + f'<div class="legend">{legend}</div>')

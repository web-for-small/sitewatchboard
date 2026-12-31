"""Small server-side SVG charts, drawn without JavaScript.

One blue line/bar per chart, status red/amber reserved for thresholds and failures. Only `lines` has several series.
Hover = native SVG <title> tooltips on hit areas larger than the marks.
"""
import html
import math

from markupsafe import Markup

BLUE = "#338ced"        # categorical slot 1, dark-mode step
BLUE_BAND = "#338ced33"
CRIT = "#dc3c3d"        # status critical
WARN = "#fbb315"        # status warning
# for several lines in one chart: this order was checked for colour-blind people on the dark background. Never add a ninth
SERIES = ("#338ced", "#e76624", "#00a888", "#d28e05", "#e24d8b", "#0aac23", "#9887ef", "#eb6263")
GRID = "#262c36"
INK2 = "#8b949e"        # secondary text
ROOM = 7                # so many units between two values are needed for a dot on each of them
E = lambda x: html.escape(str(x))


def nice_max(v):
    if v <= 0:
        return 1
    exp = 10 ** math.floor(math.log10(v))
    for m in (1, 1.2, 1.5, 2, 2.5, 3, 4, 5, 6, 8, 10):
        if v <= m * exp:
            return m * exp
    return 10 * exp


def _frame(w, h, pad, ymax, unit, ticks=2, ymin=0):
    """Recessive grid: baseline + `ticks` horizontal lines with labels on the left."""
    l, r, t, b = pad
    out = []
    for i in range(ticks + 1):
        v = ymin + (ymax - ymin) * i / ticks
        y = t + (h - t - b) * (1 - i / ticks)
        out.append(f'<line x1="{l}" x2="{w - r}" y1="{y:.1f}" y2="{y:.1f}" stroke="{GRID}" stroke-width="1"/>')
        if i or ymin:
            out.append(f'<text x="{l - 4}" y="{y + 3.5:.1f}" text-anchor="end" font-size="10" fill="{INK2}">{round(v, 4):.6g}{unit}</text>')
    return out


def empty(w, h, msg):
    return (f'<svg class="ch" viewBox="0 0 {w} {h}" width="100%" role="img" aria-label="{E(msg)}">'
            f'<rect x="0.5" y="0.5" width="{w - 1}" height="{h - 1}" rx="6" fill="none" stroke="{GRID}" stroke-dasharray="4 4"/>'
            f'<text x="{w / 2}" y="{h / 2 + 4}" text-anchor="middle" font-size="11" fill="{INK2}">{E(msg)}</text></svg>')


def line(points, w=300, h=90, ymax=None, unit="", label="", xlabels=None, refs=(), fails=(), band=None, ymin=0, pad=(34, 6, 8, 16), few=2, dots=False):
    """points: [(x_index, value or None, tooltip)] on a fixed x grid of len(points).
    refs: [(value, color, text)] threshold lines. fails: x indexes to mark red at the baseline.
    band: [(lo, hi)] per point (light band behind the line). dots: mark every value, if there is room."""
    vals = [p[1] for p in points if p[1] is not None]
    if len(vals) < few:
        return empty(w, h, "Collecting data")
    l, r, t, b = pad
    ymax = ymax or nice_max(max(vals + [rv for rv, _, _ in refs]) * 1.1)
    n = len(points)
    X = lambda i: l + (w - l - r) * (i / (n - 1) if n > 1 else 0.5)
    Y = lambda v: t + (h - t - b) * (1 - (min(max(v, ymin), ymax) - ymin) / (ymax - ymin))
    out = [f'<svg class="ch" viewBox="0 0 {w} {h}" width="100%" role="img" aria-label="{E(label)}">']
    out += _frame(w, h, pad, ymax, unit, ymin=ymin)
    for rv, col, txt in refs:
        y = Y(rv)
        out.append(f'<line x1="{l}" x2="{w - r}" y1="{y:.1f}" y2="{y:.1f}" stroke="{col}" stroke-width="1" stroke-dasharray="3 3"/>'
                   f'<text x="{w - r - 2}" y="{y - 3:.1f}" text-anchor="end" font-size="9.5" fill="{col}">{E(txt)}</text>')
    if band:
        top = [(X(i), Y(hi)) for i, (lo, hi) in enumerate(band) if lo is not None]
        bot = [(X(i), Y(lo)) for i, (lo, hi) in enumerate(band) if lo is not None]
        if len(top) > 1:
            pts = " ".join(f"{x:.1f},{y:.1f}" for x, y in top + bot[::-1])
            out.append(f'<polygon points="{pts}" fill="{BLUE_BAND}" stroke="none"/>')
    # line, broken at gaps
    seg, segs = [], []
    for i, v, _ in points:
        if v is not None:
            seg.append(f"{X(i):.1f},{Y(v):.1f}")
        elif seg:
            segs.append(seg)
            seg = []
    if seg:
        segs.append(seg)
    for s in segs:
        if len(s) == 1:
            x, y = s[0].split(",")
            out.append(f'<circle cx="{x}" cy="{y}" r="2" fill="{BLUE}"/>')
        else:
            out.append(f'<polyline points="{" ".join(s)}" fill="none" stroke="{BLUE}" stroke-width="2" stroke-linejoin="round" stroke-linecap="round"/>')
    if dots and (w - l - r) / max(n - 1, 1) >= ROOM:
        out += [f'<circle cx="{X(i):.1f}" cy="{Y(v):.1f}" r="2.5" fill="{BLUE}"/>' for i, v, _ in points if v is not None]
    # end point marker + direct value label
    last = next(((i, v) for i, v, _ in reversed(points) if v is not None), None)
    if last:
        out.append(f'<circle cx="{X(last[0]):.1f}" cy="{Y(last[1]):.1f}" r="3.5" fill="{BLUE}" stroke="#161b22" stroke-width="2"/>')
    for i in fails:
        out.append(f'<rect x="{X(i) - 2:.1f}" y="{h - b - 6}" width="4" height="6" rx="1" fill="{CRIT}"/>')
    if xlabels:
        for i, txt in xlabels:
            anchor = "start" if i == 0 else "end" if i == n - 1 else "middle"
            out.append(f'<text x="{X(i):.1f}" y="{h - 3}" text-anchor="{anchor}" font-size="10" fill="{INK2}">{E(txt)}</text>')
    # hover hit areas (full column height, wider than the mark)
    cw = (w - l - r) / max(n - 1, 1)
    for i, v, tip in points:
        if tip:
            out.append(f'<rect x="{X(i) - cw / 2:.1f}" y="{t}" width="{cw:.1f}" height="{h - t - b}" fill="transparent"><title>{E(tip)}</title></rect>')
    out.append("</svg>")
    return "".join(out)


def _apart(wanted, low, high, gap):
    """Move heights so that they are `gap` apart and stay between low and high."""
    order, out = sorted(range(len(wanted)), key=lambda i: wanted[i]), list(wanted)
    for before, i in zip([None, *order], order):
        out[i] = max(out[i], low if before is None else out[before] + gap)
    for after, i in zip([None, *order[::-1]], order[::-1]):
        out[i] = min(out[i], high if after is None else out[after] - gap)
    return out


def lines(series, titles, show, ymin, ymax, w=1100, h=300, unit="", label="", xlabels=(), names=True, pad=(46, 8, 8, 16)):
    """Several lines on one scale. series: [(name, [value or None for each of the titles])], at most eight.
    names: write the name at the end of each line. show: turns a value into text for the tooltip."""
    l, r, t, b = pad
    r = 170 if names else r
    n = len(titles)
    X = lambda i: l + (w - l - r) * (i / (n - 1) if n > 1 else 0.5)
    Y = lambda v: t + (h - t - b) * (1 - (min(max(v, ymin), ymax) - ymin) / (ymax - ymin))
    out = [f'<svg class="ch" viewBox="0 0 {w} {h}" width="100%" role="img" aria-label="{E(label)}">', *_frame(w - r + 8, h, (l, 8, t, b), ymax, unit, ticks=4, ymin=ymin)]
    ends, dots = [], (w - l - r) / max(n - 1, 1) >= ROOM
    for (name, values), colour in zip(series, SERIES, strict=False):
        path, open_ = [], False
        for i, v in enumerate(values):
            if v is not None:
                path.append(f"{'L' if open_ else 'M'}{X(i):.1f},{Y(v):.1f}")
            open_ = v is not None
        there = [i for i, v in enumerate(values) if v is not None]
        alone = [i for i in there if (i == 0 or values[i - 1] is None) and (i == n - 1 or values[i + 1] is None)]
        out.append(f'<path d="{" ".join(path)}" fill="none" stroke="{colour}" stroke-width="2" stroke-linejoin="round" stroke-linecap="round"/>')
        out += [f'<circle cx="{X(i):.1f}" cy="{Y(values[i]):.1f}" r="2.5" fill="{colour}"/>' for i in (there if dots else alone)]
        ends.append((name, colour, X(there[-1]), Y(values[there[-1]])))
    if names:
        for (name, colour, x, y), to in zip(ends, _apart([e[3] for e in ends], t + 4, h - b - 2, 14), strict=True):
            text = name if len(name) <= 22 else name[:21].rstrip() + "…"
            out.append(f'<polyline points="{x + 3:.1f},{y:.1f} {w - r + 12},{y:.1f} {w - r + 24},{to:.1f}" fill="none" stroke="{colour}" stroke-width="1" opacity=".6"/>'
                       f'<circle cx="{w - r + 27}" cy="{to:.1f}" r="3" fill="{colour}"/><text x="{w - r + 34}" y="{to + 3.5:.1f}" font-size="11" fill="{INK2}">{E(text)}</text>')
    for i, txt in xlabels:
        out.append(f'<text x="{X(i):.1f}" y="{h - 3}" text-anchor="{"start" if i == 0 else "end" if i == n - 1 else "middle"}" font-size="10" fill="{INK2}">{E(txt)}</text>')
    # one tooltip for all lines, the highest value first, and a thin line that shows where it belongs
    cw = (w - l - r) / max(n - 1, 1)
    for i, title in enumerate(titles):
        found = sorted(((values[i], name) for name, values in series if values[i] is not None), key=lambda f: -f[0])
        tip = "\n".join([title, *(f"{show(v)}  {name}" for v, name in found)]) if found else f"{title} · no value"
        out.append(f'<g class="hit"><line x1="{X(i):.1f}" x2="{X(i):.1f}" y1="{t}" y2="{h - b}" stroke="{INK2}" stroke-width="1"/><rect x="{X(i) - cw / 2:.1f}" y="{t}" width="{cw:.1f}" height="{h - t - b}" fill="transparent"><title>{E(tip)}</title></rect></g>')
    out.append("</svg>")
    return "".join(out)


def both(points, wide, **options):
    """A wide chart twice: the page shows the one that fits. Shrinking the wide one would make its text too small to read on a phone."""
    return Markup(f'<div class="big-screen">{line(points, w=wide[0], h=wide[1], **options)}</div><div class="phone">{line(points, w=330, h=130, **options)}</div>')


def bars(items, w=300, h=90, ymax=None, unit="", label="", xlabels=None, refs=(), color_fn=None, pad=(34, 6, 8, 16), few=2):
    """items: [(value or None, tooltip)] one bar per slot, rounded top, 2px gap between bars."""
    items = [(it[0], it[1], it[2] if len(it) > 2 else None) for it in items]
    vals = [v for v, _, _ in items if v is not None]
    if len(vals) < few:
        return empty(w, h, "Collecting data")
    l, r, t, b = pad
    ymax = ymax or nice_max(max(vals) * 1.1)
    n = len(items)
    slot = (w - l - r) / n
    bw = min(max(slot - 2, 1), 24)          # a few days do not become thick blocks
    Y = lambda v: t + (h - t - b) * (1 - min(v, ymax) / ymax)
    out = [f'<svg class="ch" viewBox="0 0 {w} {h}" width="100%" role="img" aria-label="{E(label)}">']
    out += _frame(w, h, pad, ymax, unit)
    for rv, col, _ in refs:
        y = Y(rv)
        out.append(f'<line x1="{l}" x2="{w - r}" y1="{y:.1f}" y2="{y:.1f}" stroke="{col}" stroke-width="1" stroke-dasharray="3 3"/>')
    for i, (v, tip, own) in enumerate(items):
        x = l + i * slot + (slot - bw) / 2
        if v is not None and v > 0:
            y = Y(v)
            hh = h - b - y
            rr = min(2, bw / 2, hh)
            col = own or (color_fn(v) if color_fn else BLUE)
            out.append(f'<path d="M{x:.1f},{h - b} V{y + rr:.1f} Q{x:.1f},{y:.1f} {x + rr:.1f},{y:.1f} H{x + bw - rr:.1f} '
                       f'Q{x + bw:.1f},{y:.1f} {x + bw:.1f},{y + rr:.1f} V{h - b} Z" fill="{col}"/>')
        if tip:
            out.append(f'<rect x="{l + i * slot:.1f}" y="{t}" width="{slot:.1f}" height="{h - t - b}" fill="transparent"><title>{E(tip)}</title></rect>')
    if xlabels:
        for i, txt in xlabels:
            cx = l + i * slot + slot / 2
            anchor = "start" if i == 0 else "end" if i == n - 1 else "middle"
            cx = l if i == 0 else (w - r if i == n - 1 else cx)
            out.append(f'<text x="{cx:.1f}" y="{h - 3}" text-anchor="{anchor}" font-size="10" fill="{INK2}">{E(txt)}</text>')
    out.append("</svg>")
    return "".join(out)

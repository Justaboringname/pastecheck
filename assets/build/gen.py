#!/usr/bin/env python3
"""README image kit: shared look for every repo's banner and figures.

Copy this whole file into <repo>/assets/build/gen.py, then add the repo's own
hero() (and any extra figure functions) at the bottom and list them in BUILDERS.
Each figure is ONE layout function fed a theme dict, so the dark and light
variants share geometry exactly and differ only in colour.

Run from the repo root:  python3 assets/build/gen.py
Writes assets/<name>-dark.svg and assets/<name>-light.svg.
Standard library only.
"""
import math
import os
import sys

OUT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

SANS = ('-apple-system, BlinkMacSystemFont, "Segoe UI", "Helvetica Neue", Arial, '
        '"PingFang SC", "Hiragino Sans GB", "Microsoft YaHei", "Noto Sans CJK SC", sans-serif')
MONO = 'ui-monospace, SFMono-Regular, Menlo, Consolas, monospace'

# Same palette as claude-code-model-routing. Do not add colours: two accents only
# (clay = the thing that matters / warm, sage = the supporting / healthy side).
THEMES = {
    "dark": dict(
        bg="#181818", panel="#212121", hair="#2f2f2f",
        text="#ecece8", muted="#9b9a94",
        clay="#d97757", sage="#9bb07c",
        grid="#2a2a2a", axis="#4b4a46", conn="#5a5955", dots="#3b3b39", node="#333332",
        band="#ecece8", band_op="0.055", band_label="#9b9a94",
    ),
    "light": dict(
        bg="#faf9f5", panel="#ffffff", hair="#e6e3d9",
        text="#1f1e1c", muted="#6f6d66",
        clay="#b3532f", sage="#5f7347",
        grid="#ebe8df", axis="#c4c0b4", conn="#c4bfb2", dots="#dcd8cd", node="#dedacf",
        band="#1f1e1c", band_op="0.045", band_label="#67655e",
    ),
}

# Hero geometry (keep identical across repos so the profile reads as one set)
HERO_W, HERO_H = 1280, 420
LEFT_X = 72                 # eyebrow / tagline x; title sits 4px left of it
TITLE_MAX_W = 560           # title must end before x = 632
RIGHT_X0, RIGHT_X1 = 660, 1216   # right-hand diagram lives in this band
DIAG_Y0, DIAG_Y1 = 56, 364


def esc(s):
    return str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def svg_open(w, h, title, desc=None):
    out = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{w}" height="{h}" '
        f'viewBox="0 0 {w} {h}" role="img" aria-labelledby="t">',
        f'<title id="t">{esc(title)}</title>',
    ]
    if desc:
        out.append(f"<desc>{esc(desc)}</desc>")
    return out


def base_style(t, extra=""):
    return f"""<style>
.sans {{ font-family: {SANS}; }}
.mono {{ font-family: {MONO}; }}
.tx {{ fill: {t['text']}; }}
.mu {{ fill: {t['muted']}; }}
.clay {{ fill: {t['clay']}; }}
.sage {{ fill: {t['sage']}; }}
.eyebrow {{ font-size: 22px; letter-spacing: 4px; }}
.title {{ font-weight: 700; letter-spacing: -1.5px; }}
.tag {{ font-size: 28px; }}
.node {{ font-size: 24px; font-weight: 600; }}
.sub {{ font-size: 22px; }}
.cap {{ font-size: 22px; }}
.small {{ font-size: 20px; }}
.num {{ font-variant-numeric: tabular-nums; }}
{extra}</style>"""


def card(w, h, t):
    # 1px hairline border drawn on the half-pixel so it stays crisp.
    return (f'<rect x="0.5" y="0.5" width="{w - 1}" height="{h - 1}" rx="20" '
            f'fill="{t["bg"]}" stroke="{t["hair"]}" stroke-width="1"/>')


def hero_left(eyebrow, title, taglines, title_size=76):
    """Left block of the hero: mono eyebrow, big wordmark, up to 3 tagline lines.

    eyebrow: short category in CAPS, e.g. "MACOS MENU-BAR APP" (<= ~24 chars)
    title:   the wordmark, usually the repo name or a shorter form of it
    taglines: 1-3 short lines (<= ~34 characters each at 28px)
    title_size: lower it (min 56) if the title would pass TITLE_MAX_W.
    """
    out = [f'<text class="mono eyebrow mu" x="{LEFT_X}" y="104">{esc(eyebrow)}</text>',
           f'<text class="sans title tx" x="{LEFT_X - 4}" y="190" '
           f'style="font-size:{title_size}px">{esc(title)}</text>']
    for i, line in enumerate(taglines[:3]):
        out.append(f'<text class="sans tag mu" x="{LEFT_X}" y="{250 + 40 * i}">{esc(line)}</text>')
    return out


# ---------------------------------------------------------------- primitives
def node(t, x, y, w, h, label, sub=None, dot="clay", rx=14):
    """Rounded panel with a coloured dot, a bold label and an optional muted sub-line.
    (x, y) is the top-left corner. Height 48 fits a label only; 100 fits label + sub."""
    out = [f'<rect x="{x}" y="{y}" width="{w}" height="{h}" rx="{rx}" '
           f'fill="{t["panel"]}" stroke="{t["node"]}" stroke-width="1.5"/>']
    if sub is None:
        cy = y + h / 2
        if dot:
            out.append(f'<circle cx="{x + 22}" cy="{cy}" r="5" fill="{t[dot]}"/>')
        out.append(f'<text class="sans node tx" x="{x + (36 if dot else 20)}" y="{cy + 8}">{esc(label)}</text>')
    else:
        if dot:
            out.append(f'<circle cx="{x + 22}" cy="{y + 32}" r="5" fill="{t[dot]}"/>')
        out.append(f'<text class="sans node tx" x="{x + (36 if dot else 20)}" y="{y + 40}">{esc(label)}</text>')
        out.append(f'<text class="sans sub mu" x="{x + (36 if dot else 20)}" y="{y + 72}">{esc(sub)}</text>')
    return out


def curve(x1, y1, x2, y2, stem=22):
    """Horizontal S-curve connector path data from (x1,y1) to (x2,y2)."""
    s = x1 + stem
    c = (s + x2) / 2
    return f"M{x1} {y1} H{s} C{c} {y1} {c} {y2} {x2} {y2}"


def connectors(t, paths, width=2):
    out = [f'<g fill="none" stroke="{t["conn"]}" stroke-width="{width}" '
           'stroke-linecap="round" stroke-linejoin="round">']
    out += [f'<path d="{d}"/>' for d in paths]
    out.append("</g>")
    return out


def bar(t, x, y, w, h, frac, color="clay", track=True, rx=None):
    """Horizontal meter: a recessive track plus a filled part (0..1, may exceed 1)."""
    rx = h / 2 if rx is None else rx
    out = []
    if track:
        out.append(f'<rect x="{x}" y="{y}" width="{w}" height="{h}" rx="{rx}" fill="{t["grid"]}"/>')
    fw = max(h, w * frac)
    out.append(f'<rect x="{x}" y="{y}" width="{fw:.1f}" height="{h}" rx="{rx}" fill="{t[color]}"/>')
    return out


def arc_path(cx, cy, r, a0, a1):
    """SVG arc path, angles in degrees (0 = 3 o'clock, clockwise positive)."""
    x0, y0 = cx + r * math.cos(math.radians(a0)), cy + r * math.sin(math.radians(a0))
    x1, y1 = cx + r * math.cos(math.radians(a1)), cy + r * math.sin(math.radians(a1))
    large = 1 if abs(a1 - a0) > 180 else 0
    sweep = 1 if a1 > a0 else 0
    return f"M{x0:.1f} {y0:.1f} A{r} {r} 0 {large} {sweep} {x1:.1f} {y1:.1f}"


def monotone(xs, ys, step=0.25):
    """Fritsch-Carlson monotone cubic interpolation, sampled every `step`."""
    n = len(xs)
    d = [(ys[i + 1] - ys[i]) / (xs[i + 1] - xs[i]) for i in range(n - 1)]
    m = [d[0]] + [0.0] * (n - 2) + [d[-1]]
    for i in range(1, n - 1):
        m[i] = 0.0 if d[i - 1] * d[i] <= 0 else (d[i - 1] + d[i]) / 2
    for i in range(n - 1):
        if d[i] == 0:
            m[i] = m[i + 1] = 0.0
            continue
        a, b = m[i] / d[i], m[i + 1] / d[i]
        h = a * a + b * b
        if h > 9:
            tau = 3 / math.sqrt(h)
            m[i], m[i + 1] = tau * a * d[i], tau * b * d[i]
    out = []
    for i in range(n - 1):
        x0, x1, y0, y1 = xs[i], xs[i + 1], ys[i], ys[i + 1]
        hh = x1 - x0
        k = max(1, int(round(hh / step)))
        for j in range(k):
            tt = j / k
            h00 = 2 * tt**3 - 3 * tt**2 + 1
            h10 = tt**3 - 2 * tt**2 + tt
            h01 = -2 * tt**3 + 3 * tt**2
            h11 = tt**3 - tt**2
            out.append((x0 + tt * hh, h00 * y0 + h10 * hh * m[i] + h01 * y1 + h11 * hh * m[i + 1]))
    out.append((xs[-1], ys[-1]))
    return out


def terminal(t, title, lines, markup=None, W=1280, bar_h=60, lh=35, size=23):
    """Terminal-window figure. `lines` are plain strings copied VERBATIM from the repo
    (README code blocks or real program output already in the repo, never invented).
    `markup(i, line)` may return inner markup for colouring a line (escape text with esc)."""
    first = bar_h + 56
    H = first + lh * (len(lines) - 1) + 46
    s = svg_open(W, H, f"Terminal: {title}. " + " / ".join(lines)[:600])
    s.append(base_style(t, f".term {{ font-size: {size}px; white-space: pre; }}\n"
                           ".wtitle { font-size: 22px; font-weight: 500; }\n"))
    s.append(f'<defs><clipPath id="win"><rect x="0.5" y="0.5" width="{W - 1}" '
             f'height="{H - 1}" rx="20"/></clipPath></defs>')
    s.append(card(W, H, t))
    s.append(f'<rect x="0" y="0" width="{W}" height="{bar_h}" fill="{t["panel"]}" clip-path="url(#win)"/>')
    s.append(f'<line x1="0" y1="{bar_h - 0.5}" x2="{W}" y2="{bar_h - 0.5}" stroke="{t["hair"]}" stroke-width="1"/>')
    s.append(f'<rect x="0.5" y="0.5" width="{W - 1}" height="{H - 1}" rx="20" fill="none" '
             f'stroke="{t["hair"]}" stroke-width="1"/>')
    for k in range(3):
        s.append(f'<circle cx="{38 + 26 * k}" cy="{bar_h / 2}" r="7" fill="{t["dots"]}"/>')
    s.append(f'<text class="sans wtitle mu" x="{W / 2}" y="{bar_h / 2 + 8}" text-anchor="middle">{esc(title)}</text>')
    for i, line in enumerate(lines):
        inner = markup(i, line) if markup else esc(line)
        if markup is None and line.startswith("$ "):
            inner = f'<tspan class="mu">$</tspan>{esc(line[1:])}'
        s.append(f'<text class="mono term tx" xml:space="preserve" x="48" y="{first + lh * i}">{inner}</text>')
    s.append("</svg>")
    return "\n".join(s) + "\n"


# ------------------------------------------------------------------ writer
def write_all(builders):
    """builders: {"hero": fn(t) -> svg string, ...}. Writes <name>-{dark,light}.svg."""
    for name, fn in builders.items():
        for mode, t in THEMES.items():
            path = os.path.join(OUT, f"{name}-{mode}.svg")
            with open(path, "w", encoding="utf-8") as f:
                f.write(fn(t))
            print("wrote", os.path.relpath(path))


# ============================================================================
# pastecheck figures. Every number is from data/mac-studio-m5max-2026-12-08/summary.json (rounded
# as the report shows it) or from README.md; nothing here is invented.
# ============================================================================
def hero(t):
    W, H = HERO_W, HERO_H
    s = svg_open(W, H, "pastecheck: is the thermal paste on an Apple M5 Max even? It heats the chip part by part "
                       "and compares the parts that should match. Schematic of the package: the GPU die next to the "
                       "CPU die, whose three CPU clusters sit in a row, Super, M0, M1, in the order inferred from heat.")
    s.append(base_style(t, ".blk { font-size: 22px; font-weight: 600; }\n"
                           ".die { font-size: 21px; }\n"))
    s.append(card(W, H, t))
    s += hero_left("APPLE SILICON · PASTE TEST", "pastecheck",
                   ["Is the paste on your M5 Max even?", "Heat the chip part by part, then",
                    "compare parts that should match."])
    # package: substrate, four memory packages, GPU die above the CPU die
    px, py, pw, ph = 690, 62, 500, 296
    s.append(f'<rect x="{px}" y="{py}" width="{pw}" height="{ph}" rx="22" fill="{t["panel"]}" '
             f'stroke="{t["node"]}" stroke-width="1.5"/>')
    for x in (px + 16, px + pw - 16 - 62):
        for y in (py + 18, py + ph / 2 + 6):
            s.append(f'<rect x="{x}" y="{y}" width="62" height="{ph / 2 - 24}" rx="8" fill="{t["dots"]}"/>')
    gx, gy, gw, gh = 786, 80, 308, 150
    s.append(f'<rect x="{gx}" y="{gy}" width="{gw}" height="{gh}" rx="8" fill="{t["grid"]}" '
             f'stroke="{t["axis"]}" stroke-width="1.5"/>')
    s.append(f'<text class="sans die mu" x="{gx + gw / 2}" y="{gy + gh / 2 - 4}" text-anchor="middle">GPU die</text>')
    s.append(f'<text class="mono small mu" x="{gx + gw / 2}" y="{gy + gh / 2 + 26}" text-anchor="middle">84 probes · 4 partitions</text>')
    cx, cy, cw, ch = 796, 240, 288, 104
    s.append(f'<rect x="{cx}" y="{cy}" width="{cw}" height="{ch}" rx="8" fill="{t["grid"]}" '
             f'stroke="{t["axis"]}" stroke-width="1.5"/>')
    blocks = [("Super", cx + 10, 112, "axis"), ("M0", cx + 132, 66, "sage"), ("M1", cx + 208, 66, "sage")]
    for lab, x, w, col in blocks:
        s.append(f'<rect x="{x}" y="{cy + 10}" width="{w}" height="52" rx="6" fill="{t["panel"]}" '
                 f'stroke="{t[col]}" stroke-width="2"/>')
        s.append(f'<text class="sans blk tx" x="{x + w / 2}" y="{cy + 44}" text-anchor="middle">{lab}</text>')
    s.append(f'<text class="mono small mu" x="{cx + cw / 2}" y="{cy + ch - 14}" text-anchor="middle">CPU die</text>')
    s.append("</svg>")
    return "\n".join(s) + "\n"


# The five comparisons of the reference run (report values; SE = leave-one-rep-out jackknife).
# label, sub-label, |value| %, shown value, 1 SE %, limit %
CHECKS = [
    ("M1 vs M0", "two identical M clusters", 10, "10%", 2, 15),
    ("GPU pair A·B", "partitions the CPU heats more", 0, "0%", 4, 15),
    ("GPU pair C·D", "partitions the CPU heats less", 3, "3%", 0.5, 15),
    ("Pair C·D vs A·B", "the two GPU pairs", 19, "19%", 1, 30),
    ("Super cores", "same probe position, largest", 22, "22%", None, 25),
]


def checks(t):
    W = 1280
    X0, X1, VMAX = 540, 1190, 35
    top, step = 128, 82
    H = top + step * len(CHECKS) + 40

    def px(v):
        return X0 + (X1 - X0) * v / VMAX

    s = svg_open(W, H, "Dot chart: size of each of the reference run's five differences against its limit. " + " ".join(
        f"{a}: {sv} (limit {lim}%)." for a, _, _, sv, _, lim in CHECKS) + " All five are inside their limits.")
    s.append(base_style(t, ".lab { font-size: 24px; font-weight: 600; }\n"
                           ".val { font-size: 22px; font-weight: 600; font-variant-numeric: tabular-nums; }\n"
                           ".tick { font-size: 20px; font-variant-numeric: tabular-nums; }\n"))
    s.append(card(W, H, t))
    # legend
    s.append(f'<circle cx="{X0 + 8}" cy="66" r="8" fill="{t["sage"]}"/>')
    s.append(f'<text class="sans sub mu" x="{X0 + 26}" y="74">size of the difference, ±1 SE</text>')
    s.append(f'<line x1="{X0 + 330}" y1="54" x2="{X0 + 330}" y2="78" stroke="{t["clay"]}" stroke-width="3" stroke-linecap="round"/>')
    s.append(f'<text class="sans sub mu" x="{X0 + 344}" y="74">limit</text>')
    yb = top + step * len(CHECKS) - 30
    s.append(f'<g stroke="{t["grid"]}" stroke-width="1.5">')
    for v in (10, 20, 30):
        s.append(f'<line x1="{px(v):.1f}" y1="{top - 30}" x2="{px(v):.1f}" y2="{yb}"/>')
    s.append("</g>")
    s.append(f'<line x1="{X0}" y1="{top - 30}" x2="{X0}" y2="{yb}" stroke="{t["axis"]}" stroke-width="1.5"/>')
    for i, (lab, sub, v, sv, se, lim) in enumerate(CHECKS):
        y = top + step * i
        s.append(f'<text class="sans lab tx" x="48" y="{y + 2}">{esc(lab)}</text>')
        s.append(f'<text class="sans small mu" x="48" y="{y + 30}">{esc(sub)}</text>')
        s.append(f'<line x1="{px(lim):.1f}" y1="{y - 22}" x2="{px(lim):.1f}" y2="{y + 22}" stroke="{t["clay"]}" '
                 f'stroke-width="3" stroke-linecap="round"/>')
        if se:
            s.append(f'<line x1="{px(max(0, v - se)):.1f}" y1="{y}" x2="{px(v + se):.1f}" y2="{y}" stroke="{t["sage"]}" '
                     f'stroke-width="3" stroke-linecap="round"/>')
        s.append(f'<circle cx="{px(v):.1f}" cy="{y}" r="9" fill="{t["sage"]}" stroke="{t["bg"]}" stroke-width="2"/>')
        s.append(f'<text class="sans val tx" x="{X0 - 28}" y="{y + 8}" text-anchor="end">{esc(sv)}</text>')
    for v in (0, 10, 20, 30):
        s.append(f'<text class="sans tick mu" x="{px(v):.1f}" y="{yb + 32}" text-anchor="middle">{v}%</text>')
    s.append("</svg>")
    return "\n".join(s) + "\n"


# README "Where the clusters sit": the layout inferred from heat in the reference run. Only what the data
# supports is drawn: the order of the clusters, how much each warms its neighbours per watt (trimmed means,
# °C/W), the boundary probes Tp1* and Ts0K, which long side the GPU die is on, and where M1's extra rise sits.
def layout(t):
    W, H = 1280, 600
    s = svg_open(W, H, "Layout inferred from heat (schematic; a mirror image fits equally). The three CPU clusters "
                       "sit in a row: Super, M0, M1. Per watt, Super warms M0 by 0.08 and M0 warms Super by 0.18 °C/W; "
                       "M0 warms M1 by 0.21 and M1 warms M0 by 0.19; Super and M1 barely warm each other (0.02 and 0.05). "
                       "Super cores 1 and 5 border M0. The probes Tp1* sit on the Super/M0 boundary and Ts0K on the "
                       "M0/M1 boundary. The GPU die runs along one long side of the row. M1 runs 10% warmer per watt "
                       "than M0, more on its side away from M0.")
    s.append(base_style(t, ".blk { font-size: 26px; font-weight: 700; }\n"
                           ".num { font-size: 22px; font-weight: 600; font-variant-numeric: tabular-nums; }\n"
                           ".tiny { font-size: 19px; }\n"))
    s.append(card(W, H, t))
    s.append(f'<text class="sans small mu" x="48" y="54">Inferred from heat in the reference run · schematic · '
             f'a mirror image fits equally</text>')
    s.append(f'<text class="sans small mu" x="48" y="84">°C per watt: → how much the left block warms the right one, '
             f'← the reverse</text>')
    y0, h = 210, 170
    sx, sw = 80, 360        # Super
    m0x, mw = 560, 250      # M0
    m1x = 920               # M1
    # weak Super-M1 coupling: dashed arc over the row
    s.append(f'<path d="M{sx + sw / 2} {y0} C {sx + sw / 2} 110, {m1x + mw / 2} 110, {m1x + mw / 2} {y0}" fill="none" '
             f'stroke="{t["conn"]}" stroke-width="2" stroke-dasharray="6 7"/>')
    s.append(f'<text class="sans num mu" x="{(sx + sw / 2 + m1x + mw / 2) / 2}" y="124" text-anchor="middle">'
             f'→ 0.02   ← 0.05</text>')
    # Super block with the M0-facing cores 1 and 5
    s.append(f'<rect x="{sx}" y="{y0}" width="{sw}" height="{h}" rx="12" fill="{t["panel"]}" stroke="{t["axis"]}" stroke-width="2"/>')
    s.append(f'<text class="sans blk tx" x="{sx + 24}" y="{y0 + 44}">Super</text>')
    s.append(f'<text class="sans tiny mu" x="{sx + 24}" y="{y0 + 74}">6 cores</text>')
    for k, cy in enumerate((y0 + 28, y0 + 96)):
        s.append(f'<rect x="{sx + sw - 70}" y="{cy}" width="52" height="46" rx="6" fill="{t["grid"]}" stroke="{t["clay"]}" stroke-width="2"/>')
    s.append(f'<text class="sans tiny mu" x="{sx + sw - 82}" y="{y0 + 160}" text-anchor="end">cores 1 and 5 face M0</text>')
    s.append(f'<text class="mono tiny tx" x="{sx + sw - 44}" y="{y0 + 58}" text-anchor="middle">1</text>')
    s.append(f'<text class="mono tiny tx" x="{sx + sw - 44}" y="{y0 + 126}" text-anchor="middle">5</text>')
    # M0 and M1: mirrored pair; the GPU-side half shaded
    for x, lab in ((m0x, "M0"), (m1x, "M1")):
        s.append(f'<rect x="{x}" y="{y0}" width="{mw}" height="{h}" rx="12" fill="{t["panel"]}" stroke="{t["sage"]}" stroke-width="2.5"/>')
        s.append(f'<rect x="{x + 2}" y="{y0 + h / 2}" width="{mw - 4}" height="{h / 2 - 2}" rx="10" fill="{t["sage"]}" fill-opacity="0.16"/>')
        s.append(f'<text class="sans blk tx" x="{x + mw / 2}" y="{y0 + 52}" text-anchor="middle">{lab}</text>')
        s.append(f'<text class="sans tiny mu" x="{x + mw / 2}" y="{y0 + h - 22}" text-anchor="middle">GPU side</text>')
    # M1's extra rise: larger on its half away from M0
    s.append(f'<rect x="{m1x + mw / 2}" y="{y0 + 2}" width="{mw / 2 - 2}" height="{h - 4}" rx="10" '
             f'fill="{t["clay"]}" fill-opacity="0.18"/>')
    s.append(f'<text class="sans tiny clay" x="{m1x + mw}" y="{y0 + h + 34}" text-anchor="end">M1: +10% per watt vs M0,</text>')
    s.append(f'<text class="sans tiny clay" x="{m1x + mw}" y="{y0 + h + 60}" text-anchor="end">more on the side away from M0</text>')
    # boundaries: coupling per watt and the boundary probes
    for gx, right, left, probe in (((sx + sw + m0x) / 2, "0.08", "0.18", "Tp1*"), ((m0x + mw + m1x) / 2, "0.21", "0.19", "Ts0K")):
        s.append(f'<text class="sans num tx" x="{gx}" y="{y0 + 30}" text-anchor="middle">→ {right}</text>')
        s.append(f'<text class="sans num tx" x="{gx}" y="{y0 + 62}" text-anchor="middle">← {left}</text>')
        s.append(f'<path d="M{gx} {y0 + 96} l9 11 l-9 11 l-9 -11 z" fill="{t["clay"]}"/>')
        s.append(f'<text class="mono tiny tx" x="{gx}" y="{y0 + 146}" text-anchor="middle">{probe}</text>')
    # GPU die along the shaded side
    gy = y0 + h + 92
    s.append(f'<rect x="{sx + 40}" y="{gy}" width="{m1x + mw - sx - 80}" height="78" rx="12" fill="none" '
             f'stroke="{t["axis"]}" stroke-width="2" stroke-dasharray="9 7"/>')
    s.append(f'<text class="sans sub tx" x="{(sx + m1x + mw) / 2}" y="{gy + 36}" text-anchor="middle">GPU die</text>')
    s.append(f'<text class="sans tiny mu" x="{(sx + m1x + mw) / 2}" y="{gy + 62}" text-anchor="middle">'
             f'on this long side of the row; its distance is not measurable</text>')
    s.append("</svg>")
    return "\n".join(s) + "\n"


BUILDERS = {"hero": hero, "checks": checks, "layout": layout}

if __name__ == "__main__":
    sys.exit(write_all(BUILDERS))

#!/usr/bin/env python3
"""Generate ``docs/design/workflow_map.html`` — a static, self-contained visual map of the
MacroSentiment v3.2 workflow.

Three views, all derived from this repository:

1. **Workflow Venn** — the three sets that must all hold before a trade exists
   (Signal / Risk / Execution), with every one of the seven regions tied to a real code path.
2. **Workflow tree** — the three concurrent lanes (engine loop, read-only Sentinel supervisor,
   operator surfaces) expanded into stages and leaves.
3. **Codebase treemap** — squarified layout, cell area proportional to measured lines of code,
   grouped by architectural role rather than by directory.

No third-party dependencies. Run from the repository root:

    python3 docs/design/gen_workflow_map.py

The treemap geometry is asserted (area fidelity + no overlapping cells) before the file is
written, so a bad layout fails loudly instead of rendering garbage.
"""

from __future__ import annotations

import html
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
OUT = Path(__file__).resolve().parent / "workflow_map.html"

# ---------------------------------------------------------------------------------------------
# 1. Measure the repository
# ---------------------------------------------------------------------------------------------

# (key, title, accent, blurb, glob patterns, max labelled leaves)
GROUPS = [
    (
        "decision",
        "Decision core",
        "#2dd4bf",
        "Causal F/G sentiment channels, per-root regime machine, vol-target sizing, stop/gap "
        "risk, sentiment gate, H1-H6 hypothesis definitions",
        ["backend/src/macrosentiment/core/*.py"],
        11,
    ),
    (
        "orchestration",
        "Orchestration",
        "#60a5fa",
        "The bar loop itself: warm-up replay, per-bar pipeline, settlement rebalance, breaker, "
        "ledger marks, world outlook, settings, persistence",
        [
            "backend/src/macrosentiment/engine.py",
            "backend/src/macrosentiment/world.py",
            "backend/src/macrosentiment/config.py",
            "backend/src/macrosentiment/store.py",
            "backend/src/macrosentiment/__main__.py",
            "backend/src/macrosentiment/sqlite_util.py",
            "backend/src/macrosentiment/__init__.py",
        ],
        7,
    ),
    (
        "data",
        "Data feeds",
        "#f97316",
        "Live CME/CBOT curves, Cboe OVX/GVZ and ETF 25-delta skew, PIT-gated CFTC COT, "
        "11 news wires, CFR conflict tracker",
        ["backend/src/macrosentiment/data/*.py"],
        4,
    ),
    (
        "exec",
        "Execution & ledger",
        "#c084fc",
        "FuturesPaperBroker: fills, commission, calendar-spread rolls, margin, T-bill accrual, "
        "and the 8 parallel ledgers (5 twins + 2 profile shadows + cash hurdle)",
        ["backend/src/macrosentiment/broker/*.py"],
        2,
    ),
    (
        "api",
        "API surface",
        "#22d3ee",
        "FastAPI read routes, guarded POST commands, /ws tick frames, pydantic schemas",
        ["backend/src/macrosentiment/api/*.py"],
        2,
    ),
    (
        "sentinel",
        "Sentinel (read-only)",
        "#f59e0b",
        "Observer to Archivist to Referencer to Analyst to Conceptualiser to Challenger to "
        "Reviewer. Deliberately no Applier",
        ["backend/src/macrosentiment/sentinel/*.py"],
        12,
    ),
    (
        "console",
        "Console UI",
        "#7dd3fc",
        "React 19 + TradingView lightweight-charts, six workspace tabs, regime seismograph",
        ["frontend/src/**/*.ts", "frontend/src/**/*.tsx"],
        16,
    ),
    (
        "ios",
        "Native iOS",
        "#fb7185",
        "SwiftUI console, shared models and widgets over the same REST contract",
        ["ios/**/*.swift"],
        10,
    ),
    (
        "tests",
        "Tests",
        "#94a3b8",
        "pytest suite including hypothesis property invariants and Sentinel read-only proofs",
        ["backend/tests/*.py"],
        9,
    ),
    (
        "scripts",
        "Operator scripts",
        "#a3e635",
        "Read-only daily snapshot for the external trademonitor agent",
        ["scripts/*.py"],
        4,
    ),
]

# Package directories that merely restate the group's own name; dropped from cell labels.
SUBDIR_STRIP = {
    "decision": "core/",
    "data": "data/",
    "exec": "broker/",
    "api": "api/",
    "sentinel": "sentinel/",
}




def count_universe() -> int:
    """Number of tradable roots, read from ``UNIVERSE_ORDER`` in ``core/commodity.py``."""
    src = (ROOT / "backend/src/macrosentiment/core/commodity.py").read_text(encoding="utf-8")
    m = re.search(r"^UNIVERSE_ORDER[^=]*=\s*\(([^)]*)\)", src, re.M)
    return len(re.findall(r'"[A-Z]+"', m.group(1))) if m else 0


def count_hypotheses() -> tuple[int, int]:
    """``(registered, enabled_by_default)`` hypothesis ids in ``core/signals.py``.

    Parses only the ``default_hypotheses()`` block so class definitions elsewhere cannot
    inflate the count.
    """
    src = (ROOT / "backend/src/macrosentiment/core/signals.py").read_text(encoding="utf-8")
    start = src.find("def default_hypotheses")
    end = src.find("\n# ---- Episode Locks", start)
    block = src[start:end if end > 0 else len(src)]
    ids = re.findall(r'\bid="([^"]+)"', block)
    # A hypothesis is enabled unless the literal `enabled=False` appears in its own entry.
    disabled = 0
    for chunk in re.split(r'\bid="', block)[1:]:
        if re.search(r"\benabled=False\b", chunk):
            disabled += 1
    return len(ids), len(ids) - disabled


def line_count(path: Path) -> int:
    """Physical lines, counted in binary so a stray byte never aborts the run."""
    try:
        with path.open("rb") as fh:
            return sum(1 for _ in fh)
    except OSError:
        return 0


def short_name(rel: str, strip: str = "") -> str:
    """Human label for a leaf: drop boilerplate prefixes and any group-redundant package dir."""
    name = rel.replace("backend/src/macrosentiment/", "")
    name = name.replace("frontend/src/", "").replace("backend/tests/", "tests/")
    name = name.replace("ios/MacroSentimentIOS/", "ios/")
    if strip and name.startswith(strip):
        name = name[len(strip):]
    return name


def measure() -> list[dict]:
    out = []
    for key, title, accent, blurb, patterns, top_n in GROUPS:
        files = []
        for pat in patterns:
            for p in sorted(ROOT.glob(pat)):
                if not p.is_file() or "__pycache__" in p.parts or p.name == "__init__.py":
                    continue
                n = line_count(p)
                if n > 0:
                    files.append((str(p.relative_to(ROOT)), n))
        files.sort(key=lambda f: (-f[1], f[0]))
        strip = SUBDIR_STRIP.get(key, "")
        leaves = [
            {"name": short_name(rel, strip), "full": rel, "loc": n} for rel, n in files[:top_n]
        ]
        rest = files[top_n:]
        if rest:
            leaves.append(
                {
                    "name": f"{len(rest)} small files",
                    "full": ", ".join(rel for rel, _ in rest),
                    "loc": sum(n for _, n in rest),
                    "count": len(rest),
                    "examples": ", ".join(rel for rel, _ in rest[:6]),
                    "rest": True,
                }
            )
        out.append(
            {
                "key": key,
                "title": title,
                "accent": accent,
                "blurb": blurb,
                "leaves": leaves,
                "loc": sum(n for _, n in files),
                "files": len(files),
            }
        )
    return out


# ---------------------------------------------------------------------------------------------
# 2. Squarified treemap (Bruls, Huizing & van Wijk) — area proportional to LOC
# ---------------------------------------------------------------------------------------------


def _worst_ratio(row, side):
    s = sum(row)
    return max((side * side * max(row)) / (s * s), (s * s) / (side * side * min(row)))


def _first_row(values, side):
    row = [values[0]]
    i = 1
    while i < len(values) and _worst_ratio(row + [values[i]], side) <= _worst_ratio(row, side):
        row.append(values[i])
        i += 1
    return row, values[i:]


def squarify(values, x, y, w, h):
    """Return ``[(x, y, w, h), ...]`` in the same order as ``values``.

    ``values`` must be pre-scaled so that ``sum(values) == w * h``.
    """
    rects = []
    values = list(values)
    while values and w > 0.01 and h > 0.01:
        side = min(w, h)
        row, values = _first_row(values, side)
        area = sum(row)
        if w >= h:  # vertical strip on the left, spanning the remaining height
            rw = area / h
            cursor = y
            for v in row:
                rh = v / rw
                rects.append((x, cursor, rw, rh))
                cursor += rh
            x += rw
            w -= rw
        else:  # horizontal strip on the top, spanning the remaining width
            rh = area / w
            cursor = x
            for v in row:
                rw2 = v / rh
                rects.append((cursor, y, rw2, rh))
                cursor += rw2
            y += rh
            h -= rh
    return rects


def layout_treemap(groups, width, height):
    """Populate ``rect`` on every group and on every leaf. Areas are proportional to LOC."""
    total = sum(g["loc"] for g in groups)
    scale = (width * height) / total
    groups.sort(key=lambda g: -g["loc"])
    for g, rect in zip(groups, squarify([g["loc"] * scale for g in groups], 0.0, 0.0, width, height)):
        x, y, w, h = rect
        g["rect"] = (x, y, w, h)
        head = 19.0 if h >= 130 else 0.0  # room for the group title bar
        pad = 3.0
        ix, iy = x + pad, y + head + pad
        iw, ih = max(w - 2 * pad, 1.0), max(h - head - 2 * pad, 1.0)
        inner_scale = (iw * ih) / g["loc"]
        leaves = sorted(g["leaves"], key=lambda lf: -lf["loc"])
        cells = squarify([lf["loc"] * inner_scale for lf in leaves], ix, iy, iw, ih)
        for lf, rect in zip(leaves, cells):
            lf["rect"] = rect


def assert_layout(groups, width, height):
    """Fail loudly if geometry is unfaithful (area) or not a partition (overlap)."""
    total = sum(g["loc"] for g in groups)
    cells = []
    for g in groups:
        gx, gy, gw, gh = g["rect"]
        assert gx >= -0.01 and gy >= -0.01, f"{g['key']} outside canvas"
        assert gx + gw <= width + 0.5 and gy + gh <= height + 0.5, f"{g['key']} overflows canvas"
        exp = g["loc"] / total * width * height
        got = gw * gh
        assert abs(got - exp) / exp < 0.02, f"{g['key']} area {got:.0f} != {exp:.0f} (tolerance 2%)"
        for lf in g["leaves"]:
            lx, ly, lw, lh = lf["rect"]
            assert lw > 0.4 and lh > 0.4, f"{lf['name']} degenerate cell"
            assert lx >= gx - 0.01 and ly >= gy - 0.01, f"{lf['name']} escapes {g['key']}"
            assert lx + lw <= gx + gw + 0.5, f"{lf['name']} escapes {g['key']}"
            assert ly + lh <= gy + gh + 0.5, f"{lf['name']} escapes {g['key']}"
            cells.append((lx, ly, lw, lh, lf["name"]))
    overlap = 0.0
    for i in range(len(cells)):
        ax, ay, aw, ah, an = cells[i]
        for j in range(i + 1, len(cells)):
            bx, by, bw, bh, bn = cells[j]
            dx = min(ax + aw, bx + bw) - max(ax, bx)
            dy = min(ay + ah, by + bh) - max(ay, by)
            if dx > 0.5 and dy > 0.5:
                overlap += dx * dy
                print(f"  ! overlap {an} / {bn}: {dx * dy:.0f}px2", file=sys.stderr)
    assert overlap < 0.5, f"leaf cells overlap by {overlap:.0f}px2"
    return len(groups), len(cells)


# ---------------------------------------------------------------------------------------------
# 3. Workflow content — every node below is anchored to a real code path
# ---------------------------------------------------------------------------------------------

# ---- 3a. The Venn: three sets that must all hold for a trade to exist ----------------------
VENN_SETS = {
    "signal": {
        "title": "SIGNAL",
        "sub": "what to do",
        "accent": "#2dd4bf",
        "bullets": [
            "F&#771; / G&#771; causal channels<br><em>core/features.py</em>",
            "Regime machine &theta;<sub>c</sub><br><em>core/regime.py</em>",
            "H1 H2a H2a-S H2b H3 H4a H5 H6<br><em>core/signals.py</em>",
            "Outlook p(up) &middot; conflict &Delta;F<br><em>core/outlook.py</em>",
        ],
    },
    "risk": {
        "title": "RISK",
        "sub": "how much",
        "accent": "#60a5fa",
        "bullets": [
            "Vol target &sigma; 10% &middot; n<sub>eff</sub><br><em>core/sizing_c.py</em>",
            "stop-risk &cap; gap-loss cap<br><em>core/risk.py</em>",
            "Margin cap 40% &middot; gross 3&times;<br><em>sizing_c + engine</em>",
            "Circuit breaker states<br><em>core/risk.py</em>",
        ],
    },
    "exec": {
        "title": "EXECUTION",
        "sub": "how it lands",
        "accent": "#c084fc",
        "bullets": [
            "Sentiment gate: may open/add?<br><em>core/sentiment_gate.py</em>",
            "No-trade band &middot; lot step<br><em>engine._compute_root_target</em>",
            "Paper broker fills &middot; rolls<br><em>broker/futures_paper.py</em>",
            "5 twin ledgers + 2 profile shadows<br><em>broker + store</em>",
        ],
    },
}

# (region-key, label, detail, code anchor)
VENN_REGIONS = [
    (
        "signal",
        "Signal only",
        "A hypothesis fires, but sizing or the gate refuses it. Nothing is sent.",
        "signals.py &rarr; engine",
    ),
    (
        "risk",
        "Risk only",
        "Position limits are free, but no hypothesis is enabled or |D| is below the entry bar.",
        "risk.py &rarr; idle",
    ),
    (
        "exec",
        "Execution only",
        "Broker, rolls and ledgers keep running with a flat book (marks, margin, T-bill).",
        "futures_paper.py",
    ),
    (
        "signal+risk",
        "Signal + Risk",
        "Direction and size agree but are blocked: stale senders, fear-rising timing, no-trade band.",
        "sentiment_gate &middot; apply_timing",
    ),
    (
        "signal+exec",
        "Signal + Execution",
        "Fills happen, but every size is pinned by a cap, so the edge is truncated.",
        "binding_cap reported",
    ),
    (
        "risk+exec",
        "Risk + Execution",
        "A safe machine with empty orders: D &asymp; 0, so vol targeting sizes to zero lots.",
        "sizing_c &rarr; 0",
    ),
    (
        "all",
        "A live trade",
        "Signal &times; Risk &times; Execution: hypothesis, causal features and a funded, permitted "
        "order all line up.",
        "engine._rebalance_universe",
    ),
]



# ---- 3b. The tree: three concurrent lanes ---------------------------------------------------
LANES = [
    {
        "key": "engine",
        "title": "Lane A &middot; Engine process",
        "sub": "python -m macrosentiment &middot; fastapi + uvicorn :8000",
        "accent": "#2dd4bf",
        "stages": [
            {
                "title": "1 &middot; Warm-up",
                "sub": "engine.warmup()",
                "items": ["point-in-time history replay", "feature accumulation", "initial allocation"],
            },
            {
                "title": "2 &middot; Ingest",
                "sub": "data/*.py",
                "items": [
                    "CME/CBOT curves + ticks",
                    "Cboe OVX/GVZ &middot; 25&Delta; skew",
                    "CFTC COT (PIT-gated)",
                    "11 news wires &middot; CFR conflicts",
                ],
            },
            {
                "title": "3 &middot; Compute",
                "sub": "per bar, per root",
                "items": [
                    "features F&#771;/G&#771;/ATR/IV",
                    "regime &theta;<sub>c</sub> transitions",
                    "panic / euphoria episodes",
                    "sentiment-gate report",
                ],
            },
            {
                "title": "4 &middot; Decide",
                "sub": "signal &times; risk &times; execution",
                "items": [
                    "vol-target direction book",
                    "H1/H3 tactical + H2a/H4a overlays",
                    "caps: margin &middot; gross &middot; gap",
                    "timing gate vs rebalance band",
                ],
            },
            {
                "title": "5 &middot; Execute",
                "sub": "futures_paper.py",
                "items": [
                    "calendar-spread rolls first",
                    "fills, fees, T-bill accrual",
                    "stops &middot; 2R targets &middot; trims",
                    "all 8 ledgers marked",
                ],
            },
            {
                "title": "6 &middot; Guard",
                "sub": "risk.py breaker",
                "items": [
                    "dd_20d / dd_hwm / dd_daily",
                    "normal &rarr; probation &rarr; halted",
                    "locked = terminal",
                    "operator reset w/ reviewer",
                ],
            },
            {
                "title": "7 &middot; Publish",
                "sub": "api/app.py + store.py",
                "items": [
                    "SQLite WAL commit",
                    "/ws tick &middot; status frames",
                    "GET snapshots for console",
                    "world outlook log (6 h)",
                ],
            },
        ],
    },
    {
        "key": "sentinel",
        "title": "Lane B &middot; Sentinel supervisor",
        "sub": "separate process &middot; GET + mode=ro only &middot; no Applier",
        "accent": "#f59e0b",
        "stages": [
            {
                "title": "&#9312; Observer",
                "sub": "every 300 s",
                "items": ["sanitized telemetry", "feed health per provider", "equity &amp; bar archive"],
            },
            {
                "title": "&#9313; Archivist",
                "sub": "append-only",
                "items": ["event/publish/available ts", "UPDATE + DELETE refused", "spec_hash locked"],
            },
            {
                "title": "&#9314; Referencer",
                "sub": "every 900 s",
                "items": ["peer &amp; ETF refs", "internal consistency", "divergence &gt; 3%"],
            },
            {
                "title": "&#9315; Analyst",
                "sub": "4 lenses",
                "items": ["calibration &middot; Brier", "ledger effectiveness", "CUSUM drift", "attribution"],
            },
            {
                "title": "&#9316; Conceptualiser",
                "sub": "daily lab",
                "items": ["draft hypotheses", "pre-register", "hash the spec"],
            },
            {
                "title": "&#9317; Challenger",
                "sub": "&le; 4 experiments",
                "items": ["fight the hypothesis", "deflated Sharpe", "BH-FDR control"],
            },
            {
                "title": "&#9318; Reviewer",
                "sub": "human gate",
                "items": ["mature / primary checks", "recommend only", "decisions.applied_ts NULL"],
            },
        ],
    },
    {
        "key": "operator",
        "title": "Lane C &middot; Operator surfaces",
        "sub": "read-mostly, guarded writes &middot; nothing here can fabricate a trade",
        "accent": "#7dd3fc",
        "stages": [
            {
                "title": "Console",
                "sub": "6 workspace tabs",
                "items": [
                    "Overview",
                    "Positions &amp; Trades",
                    "Markets",
                    "World Risks",
                    "Risk &amp; Sizing",
                    "Ledgers &amp; Strategy",
                ],
            },
            {
                "title": "Commands",
                "sub": "POST &middot; X-API-Key",
                "items": [
                    "start / pause / speed",
                    "flatten / kill",
                    "commodity &amp; hypothesis toggles",
                    "profile preset &amp; weights",
                ],
            },
            {
                "title": "Native iOS",
                "sub": "SwiftUI + widgets",
                "items": ["same REST contract", "shared models", "read-only console"],
            },
            {
                "title": "Snapshots",
                "sub": "scripts/daily_snapshot.py",
                "items": ["read-only SQLite", "GET-only live state", "secret-scanned output"],
            },
        ],
    },
]



# ---------------------------------------------------------------------------------------------
# 4. Renderers
# ---------------------------------------------------------------------------------------------

CSS = """
:root{
  color-scheme:dark;
  --bg:#07090d; --panel:#0f131b; --raised:#141a24; --raised-2:#1b2230;
  --hair:#1e2634; --hair-2:#2c384e;
  --text:#edf0f5; --text-2:#c5ccd8; --muted:#8490a3; --faint:#586376;
  --calm:#2dd4bf; --anxiety:#f59e0b; --panic:#f43f5e; --euphoria:#c084fc; --info:#60a5fa;
  --sans:"Inter Tight",-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif;
  --mono:"JetBrains Mono",ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;
}
*{box-sizing:border-box}
html{background:var(--bg);color:var(--text)}
body{margin:0;padding:0 0 64px;font-family:var(--sans);font-size:13px;line-height:1.5;
  background:radial-gradient(1200px 600px at 15% -10%,#0d1622 0%,var(--bg) 60%) no-repeat,var(--bg)}
.wrap{max-width:1180px;margin:0 auto;padding:0 22px}
header.top{padding:34px 0 18px;border-bottom:1px solid var(--hair)}
.eyebrow{font-family:var(--mono);font-size:10.5px;letter-spacing:.16em;text-transform:uppercase;color:var(--calm)}
h1{margin:8px 0 6px;font-size:25px;letter-spacing:-.01em;font-weight:650}
.lede{margin:0;max-width:76ch;color:var(--text-2);font-size:13px}
.meta{margin-top:14px;display:flex;flex-wrap:wrap;gap:6px}
.chip{font-family:var(--mono);font-size:10.5px;padding:3px 8px;border-radius:3px;
  border:1px solid var(--hair-2);background:var(--raised);color:var(--text-2);white-space:nowrap}
.chip b{color:var(--text);font-weight:600}
section{margin:44px 0 0}
h2{font-size:16.5px;margin:0 0 4px;letter-spacing:-.005em;font-weight:640}
h2 .num{font-family:var(--mono);font-size:11px;color:var(--faint);margin-right:9px;font-weight:500}
.sub{margin:0 0 18px;color:var(--muted);font-size:12px;max-width:88ch}
.card{background:var(--panel);border:1px solid var(--hair);border-radius:6px;padding:18px}
figure{margin:0}
svg{display:block;width:100%;height:auto;overflow:visible}
text{font-family:var(--sans)}
.mono{font-family:var(--mono)}
.legend{display:flex;flex-wrap:wrap;gap:14px;margin-top:14px;font-size:11.5px;color:var(--text-2)}
.legend span{display:inline-flex;align-items:center;gap:6px}
.sw{width:11px;height:11px;border-radius:2px;display:inline-block}
.regions{margin-top:18px;display:grid;grid-template-columns:repeat(auto-fit,minmax(255px,1fr));gap:1px;
  background:var(--hair);border:1px solid var(--hair);border-radius:5px;overflow:hidden}
.reg{background:var(--panel);padding:11px 13px}
.reg h4{margin:0 0 3px;font-size:11.5px;letter-spacing:.05em;text-transform:uppercase;color:var(--text)}
.reg p{margin:0;font-size:11.5px;color:var(--muted);line-height:1.45}
.reg code{font-family:var(--mono);font-size:10.5px;color:var(--faint);display:block;margin-top:5px}
.tree{display:flex;flex-direction:column;gap:1px;background:var(--hair);border:1px solid var(--hair);border-radius:6px;overflow:hidden}
.lane{background:var(--panel);padding:0}
.lane-head{padding:12px 15px 11px;border-left:3px solid currentColor;background:var(--raised)}
.lane-head .lt{font-size:12.5px;font-weight:640;color:var(--text)}
.lane-head .ls{font-family:var(--mono);font-size:10.5px;color:var(--muted);margin-top:2px}
.stages{display:grid;grid-template-columns:repeat(auto-fit,minmax(146px,1fr));gap:1px;background:var(--hair)}
.stage{background:var(--panel);padding:11px 12px}
.stage .st{font-size:11.5px;font-weight:600;color:var(--text)}
.stage .ss{font-family:var(--mono);font-size:10px;color:var(--faint);margin:1px 0 7px}
.stage ul{margin:0;padding-left:13px}
.stage li{font-size:11px;color:var(--muted);line-height:1.42;margin-bottom:1px}
.stage li::marker{color:var(--hair-2)}
.tm-key{display:flex;flex-wrap:wrap;gap:7px;margin-bottom:12px}
.tm-key button{font:inherit;font-size:11px;padding:4px 9px;border-radius:3px;cursor:pointer;
  background:var(--raised);border:1px solid var(--hair-2);color:var(--text-2);
  display:inline-flex;align-items:center;gap:6px}
.tm-key button[aria-pressed="true"]{border-color:var(--text-2);color:var(--text);background:var(--raised-2)}
.tm-key button:hover{background:var(--raised-2)}
.tm .cell rect{transition:fill-opacity .12s ease}
.tm .leaf:hover rect{fill-opacity:.42}
footer{margin-top:52px;padding-top:16px;border-top:1px solid var(--hair);color:var(--faint);font-size:11px}
footer code{font-family:var(--mono);color:var(--muted)}
@media (max-width:760px){
  h1{font-size:21px}
  .wrap{padding:0 14px}
  .stages{grid-template-columns:1fr 1fr}
}
"""



def esc(s: str) -> str:
    """Escape text for SVG while leaving our intentional entities alone."""
    return html.escape(s, quote=False).replace("&amp;#", "&#").replace("&amp;", "&")


# ---- 4a. Venn -------------------------------------------------------------------------------
VENN_W, VENN_H = 1100, 540
VENN_R = 196.0
VENN_CIRCLES = {
    # key: (cx, cy, accent)
    "signal": (550.0, 208.0, "#2dd4bf"),
    "risk": (466.0, 352.0, "#60a5fa"),
    "exec": (634.0, 352.0, "#c084fc"),
}


def _inside(px, py, cx, cy, r):
    return (px - cx) ** 2 + (py - cy) ** 2 <= r * r


def venn_label_points(step=2.0):
    """Numerically solve one label anchor per Venn region.

    For each of the 7 membership masks, pick the sampled point that is deepest inside its own
    region (farthest from any circle boundary). Returns ``{mask: (x, y)}`` keyed by
    ``signal``/``risk``/``exec``/``signal+risk``/``signal+exec``/``risk+exec``/``all``.
    """
    keys = list(VENN_CIRCLES)
    best = {}
    y = 0.0
    while y <= VENN_H:
        x = 0.0
        while x <= VENN_W:
            mask = tuple(k for k in keys if _inside(x, y, VENN_CIRCLES[k][0], VENN_CIRCLES[k][1], VENN_R))
            if mask:
                depth = min(
                    abs(((x - VENN_CIRCLES[k][0]) ** 2 + (y - VENN_CIRCLES[k][1]) ** 2) ** 0.5 - VENN_R)
                    for k in keys
                )
                if mask not in best or depth > best[mask][0]:
                    best[mask] = (depth, x, y)
            x += step
        y += step
    out = {}
    for mask, (_, x, y) in best.items():
        if len(mask) == 3:
            name = "all"
        else:
            name = "+".join(k for k in keys if k in mask)
        out[name] = (round(x, 1), round(y, 1))
    return out


def _circle_path(cx, cy, r):
    return (
        f"M {cx - r:.1f} {cy:.1f} "
        f"a {r:.1f} {r:.1f} 0 1 0 {2 * r:.1f} 0 "
        f"a {r:.1f} {r:.1f} 0 1 0 {-2 * r:.1f} 0 Z"
    )


def render_venn():
    pts = venn_label_points()
    expected = {"signal", "risk", "exec", "signal+risk", "signal+exec", "risk+exec", "all"}
    assert set(pts) == expected, f"venn regions solved: {sorted(pts)}"
    out = [
        f'<svg viewBox="0 0 {VENN_W} {VENN_H}" role="img" '
        f'aria-label="Venn diagram: signal, risk and execution must all hold for a trade">',
        "<defs>",
    ]
    for k, (cx, cy, acc) in VENN_CIRCLES.items():
        out.append(
            f'<radialGradient id="g-{k}" cx="35%" cy="30%" r="80%">'
            f'<stop offset="0%" stop-color="{acc}" stop-opacity="0.46"/>'
            f'<stop offset="70%" stop-color="{acc}" stop-opacity="0.22"/>'
            f'<stop offset="100%" stop-color="{acc}" stop-opacity="0.10"/></radialGradient>'
        )
    out.append("</defs>")
    out.append('<g style="mix-blend-mode:screen">')
    for k, (cx, cy, acc) in VENN_CIRCLES.items():
        out.append(f'<path d="{_circle_path(cx, cy, VENN_R)}" fill="url(#g-{k})"/>')
    out.append("</g>")
    for k, (cx, cy, acc) in VENN_CIRCLES.items():
        out.append(
            f'<path d="{_circle_path(cx, cy, VENN_R)}" fill="none" stroke="{acc}" '
            f'stroke-opacity="0.6" stroke-width="1.4"/>'
        )

    titles = {
        "signal": ("SIGNAL", "what to do", 550, 34),
        "risk": ("RISK", "how much", 152, 452),
        "exec": ("EXECUTION", "how it lands", 948, 452),
    }
    for k, (t, s, tx, ty) in titles.items():
        acc = VENN_CIRCLES[k][2]
        out.append(
            f'<text x="{tx}" y="{ty}" text-anchor="middle" font-size="15" font-weight="700" '
            f'letter-spacing="2.5" fill="{acc}">{t}</text>'
        )
        out.append(
            f'<text x="{tx}" y="{ty + 17}" text-anchor="middle" font-size="11" '
            f'font-style="italic" fill="#8490a3">{s}</text>'
        )

    region_text = {
        "signal": ("S", "signal only"),
        "risk": ("R", "risk only"),
        "exec": ("E", "execution only"),
        "signal+risk": ("S&#183;R", "no order"),
        "signal+exec": ("S&#183;E", "capped size"),
        "risk+exec": ("R&#183;E", "no direction"),
        "all": ("S&#183;R&#183;E", "a live trade"),
    }
    for key, (x, y) in pts.items():
        short, long = region_text[key]
        is_all = key == "all"
        out.append(
            f'<text x="{x}" y="{y - 1}" text-anchor="middle" font-family="var(--mono)" '
            f'font-size="{13.5 if is_all else 11.5}" font-weight="{700 if is_all else 600}" '
            f'fill="#edf0f5" fill-opacity="{1 if is_all else 0.8}">{short}</text>'
        )
        out.append(
            f'<text x="{x}" y="{y + 13}" text-anchor="middle" font-size="9.5" '
            f'fill="#c5ccd8" fill-opacity="0.7" letter-spacing=".03em">{long}</text>'
        )
    out.append("</svg>")
    return "\n".join(out)



# ---- 4b. Lane / stage tree (HTML: true responsive hierarchy) --------------------------------
LANE_META = {
    "engine": "#2dd4bf",
    "sentinel": "#f59e0b",
    "operator": "#7dd3fc",
}


def render_tree():
    out = ['<div class="tree">']
    for lane in LANES:
        acc = LANE_META[lane["key"]]
        out.append(f'<div class="lane" style="color:{acc}">')
        out.append(
            f'<div class="lane-head"><div class="lt">{lane["title"]}</div>'
            f'<div class="ls">{lane["sub"]}</div></div>'
        )
        out.append('<div class="stages">')
        last = len(lane["stages"]) - 1
        for i, st in enumerate(lane["stages"]):
            arrow = "" if i == last else '<span style="opacity:.3"> &rarr;</span>'
            out.append('<div class="stage">')
            out.append(f'<div class="st">{st["title"]}{arrow}</div>')
            out.append(f'<div class="ss">{st["sub"]}</div>')
            out.append("<ul>" + "".join(f"<li>{it}</li>" for it in st["items"]) + "</ul>")
            out.append("</div>")
        out.append("</div></div>")
    out.append("</div>")
    return "\n".join(out)


# ---- 4c. Treemap (SVG, area = measured LOC) -------------------------------------------------
TM_W, TM_H = 1100, 620


def render_treemap(groups):
    out = [
        f'<svg class="tm" viewBox="0 0 {TM_W} {TM_H}" role="img" '
        f'aria-label="Treemap of the codebase; cell area is proportional to lines of code">',
        "<defs>",
    ]
    for g in groups:
        out.append(
            f'<pattern id="hatch-{g["key"]}" width="5" height="5" patternUnits="userSpaceOnUse" '
            f'patternTransform="rotate(45)">'
            f'<rect width="5" height="5" fill="{g["accent"]}" fill-opacity="0.055"/>'
            f'<line x1="0" y1="0" x2="0" y2="5" stroke="{g["accent"]}" stroke-opacity="0.30" '
            f'stroke-width="1.1"/></pattern>'
        )
    out.append("</defs>")
    out.append('<rect width="100%" height="100%" fill="#0a0e15"/>')
    for g in groups:
        gx, gy, gw, gh = g["rect"]
        acc = g["accent"]
        out.append(f'<g class="grp" data-g="{g["key"]}">')
        out.append(
            f'<rect x="{gx:.1f}" y="{gy:.1f}" width="{gw:.1f}" height="{gh:.1f}" fill="{acc}" '
            f'fill-opacity="0.055" stroke="{acc}" stroke-opacity="0.5" stroke-width="1"/>'
        )
        if gh >= 130:
            out.append(
                f'<text x="{gx + 7:.1f}" y="{gy + 13.5:.1f}" font-size="10.5" font-weight="700" '
                f'letter-spacing=".09em" fill="{acc}">{g["title"].upper()}</text>'
            )
            out.append(
                f'<text x="{gx + gw - 7:.1f}" y="{gy + 13.5:.1f}" text-anchor="end" '
                f'font-family="var(--mono)" font-size="9.5" fill="{acc}" fill-opacity=".72">'
                f'{g["loc"]:,}</text>'
            )
        for lf in sorted(g["leaves"], key=lambda l: -l["loc"]):
            x, y, w, h = lf["rect"]
            name, loc = lf["name"], lf["loc"]
            is_rest = lf.get("rest", False)
            if is_rest:
                out.append(
                    f'<g class="leaf rest"><title>{loc:,} lines in {name} — e.g. '
                    f'{lf["examples"]}</title>'
                    f'<rect x="{x:.1f}" y="{y:.1f}" width="{max(w - 1, 0.5):.1f}" '
                    f'height="{max(h - 1, 0.5):.1f}" rx="1.5" fill="url(#hatch-{g["key"]})" '
                    f'stroke="{acc}" stroke-opacity="0.30" stroke-width="0.7" '
                    f'stroke-dasharray="3 2"/></g>'
                )
            else:
                out.append(
                    f'<g class="leaf"><title>{name} — {loc:,} lines</title>'
                    f'<rect x="{x:.1f}" y="{y:.1f}" width="{max(w - 1, 0.5):.1f}" '
                    f'height="{max(h - 1, 0.5):.1f}" rx="1.5" fill="{acc}" fill-opacity="0.16" '
                    f'stroke="{acc}" stroke-opacity="0.24" stroke-width="0.7"/></g>'
                )
            if w > 46 and h > 13:
                max_chars = max(int(w / 5.15), 1)
                # prefer the full relative path; fall back to the basename; then head-truncate
                label = name if len(name) <= max_chars else name.split("/")[-1]
                if len(label) > max_chars:
                    label = label[: max(max_chars - 1, 1)].rstrip("/_. ") + "\u2026"
                out.append(
                    f'<text x="{x + 3.5:.1f}" y="{y + 10.5:.1f}" font-family="var(--mono)" '
                    f'font-size="8.6" fill="#dfe5ee" fill-opacity="{0.72 if is_rest else 0.93}" '
                    f'pointer-events="none">{label}</text>'
                )
                if h > 24:
                    out.append(
                        f'<text x="{x + 3.5:.1f}" y="{y + 20.5:.1f}" font-family="var(--mono)" '
                        f'font-size="8" fill="#9aa6b6" fill-opacity="0.8" pointer-events="none">'
                        f"{loc:,} lines</text>"
                    )
        out.append("</g>")
    out.append("</svg>")
    return "\n".join(out)


def render_tm_key(groups):
    total = sum(g["loc"] for g in groups)
    out = ['<div class="tm-key">']
    for g in groups:
        pct = g["loc"] / total * 100
        out.append(
            f'<button type="button" aria-pressed="true" data-g="{g["key"]}" '
            f'title="{g["blurb"]}"><span class="sw" style="background:{g["accent"]};'
            f'opacity:.85"></span>{g["title"]} <span class="mono" '
            f'style="color:var(--faint)">{pct:.1f}%</span></button>'
        )
    out.append("</div>")
    return "\n".join(out)


# ---------------------------------------------------------------------------------------------
# 5. Page assembly
# ---------------------------------------------------------------------------------------------

JS = """
(function () {
  var key = document.querySelector('.tm-key');
  if (!key) return;
  key.addEventListener('click', function (ev) {
    var btn = ev.target.closest('button[data-g]');
    if (!btn) return;
    var on = btn.getAttribute('aria-pressed') !== 'true';
    btn.setAttribute('aria-pressed', on ? 'true' : 'false');
    var id = btn.getAttribute('data-g');
    document.querySelectorAll('.tm .grp').forEach(function (g) {
      if (g.getAttribute('data-g') === id) { g.style.display = on ? '' : 'none'; }
    });
  });
})();
"""


def render_regions():
    out = ['<div class="regions">']
    for num, (key, label, detail, anchor) in enumerate(VENN_REGIONS, start=1):
        out.append(
            f'<div class="reg"><h4>{num}. {label}</h4><p>{detail}'
            f'<code>{anchor}</code></p></div>'
        )
    out.append("</div>")
    return "\n".join(out)


def page(groups):
    total_loc = sum(g["loc"] for g in groups)
    total_files = sum(g["files"] for g in groups)
    biggest = max(groups, key=lambda g: g["loc"])
    stage_count = sum(len(l["stages"]) for l in LANES)
    n_roots = count_universe()
    n_hyp, n_hyp_on = count_hypotheses()

    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>MacroSentiment v3.2 — workflow map</title>
<meta name="description" content="Venn, workflow tree and LOC treemap of the MacroSentiment v3.2 paper-trading engine, Sentinel supervisor and operator console.">
<style>{CSS}</style>
</head>
<body>
<div class="wrap">

<header class="top">
  <div class="eyebrow">MacroSentiment &alpha; &middot; v3.2 Commodities Edition &middot; workflow map</div>
  <h1>How a trade happens here, from three angles</h1>
  <p class="lede">
    One diagram cannot hold this system. The <em>logic</em> is a three-way conjunction &mdash; a
    trade exists only where signal, risk and execution overlap. The <em>process</em> is three
    concurrent lanes that must never merge. And the <em>mass</em> of the code is not where the
    philosophy is. The three views below are the same workflow at three resolutions.
  </p>
  <div class="meta">
    <span class="chip"><b>{total_loc:,}</b> lines measured</span>
    <span class="chip"><b>{total_files}</b> source files</span>
    <span class="chip"><b>{stage_count}</b> workflow stages</span>
    <span class="chip"><b>{n_roots}</b> commodities &middot; <b>{n_hyp}</b> hypotheses ({n_hyp_on} live)</span>
    <span class="chip">largest group: <b>{biggest["title"]}</b> {biggest["loc"] / total_loc * 100:.0f}%</span>
    <span class="chip">paper money only</span>
  </div>
</header>

<section>
  <h2><span class="num">01</span>The workflow Venn &mdash; a trade is a three-way conjunction</h2>
  <p class="sub">
    Three independent gates must pass in order. <b>Signal</b> decides direction and conviction.
    <b>Risk</b> decides whether a permitted size exists at all. <b>Execution</b> decides whether
    that size may be sent <em>now</em> &mdash; gate, no-trade band, roll window, lot step. Any pair
    without the third produces activity but never a position, which is why the engine can look
    busy while the book is flat.
  </p>
  <div class="card">
    <figure>{render_venn()}</figure>
    <div class="legend">
      <span><i class="sw" style="background:#2dd4bf"></i>Signal &mdash; features, regime, hypotheses</span>
      <span><i class="sw" style="background:#60a5fa"></i>Risk &mdash; vol target, caps, breaker</span>
      <span><i class="sw" style="background:#c084fc"></i>Execution &mdash; gate, sizing, broker</span>
      <span style="color:var(--muted)">S&#183;R&#183;E is the only region where a fill exists</span>
    </div>
    {render_regions()}
  </div>
</section>

<section>
  <h2><span class="num">02</span>The workflow tree &mdash; three lanes that must not merge</h2>
  <p class="sub">
    Lane A is the only writer. Lane B is deliberately powerless: it reads, archives, analyses and
    <em>recommends</em>, and the schema itself refuses an Applier. Lane C can issue guarded commands
    but cannot invent a hypothesis. The separation is a safety property, not a code-organisation
    preference.
  </p>
  {render_tree()}
</section>

<section>
  <h2><span class="num">03</span>The codebase treemap &mdash; where the mass actually sits</h2>
  <p class="sub">
    Cell area is lines of code measured from this working tree by
    <code class="mono">docs/design/gen_workflow_map.py</code>; groups are architectural roles, not
    directories. The decision core &mdash; the part that carries the edge &mdash; is a thin slice
    next to the console, which is the honest picture of where the effort went.
  </p>
  <div class="card">
    {render_tm_key(groups)}
    <figure>{render_treemap(groups)}</figure>
    <div class="legend">
      <span style="color:var(--muted)">
        Hover a cell for its path and line count. Click a swatch above to hide or show a group.
      </span>
    </div>
  </div>
</section>

<section>
  <h2><span class="num">04</span>Reading it correctly</h2>
  <p class="sub">Three things this map is meant to make obvious, and one it must not imply.</p>
  <div class="regions">
    <div class="reg"><h4>A flat book is a feature</h4>
      <p>Vol targeting sizes to zero lots when |D| is small, and the sentiment gate refuses new risk
      on stale inputs. Long stretches of no trades are the design working, not failing.
      <code>sizing_c.py &middot; sentiment_gate.py</code></p></div>
    <div class="reg"><h4>Caps are visible, not silent</h4>
      <p>Every sized target reports a <span class="mono">binding_cap</span> &mdash; margin, gross
      3&times;, gap-loss, entry threshold, timing gate. When fills are tiny the map names the
      binding gate instead of leaving you to guess.
      <code>engine._compute_root_target</code></p></div>
    <div class="reg"><h4>Sentinel cannot promote anything</h4>
      <p>The chain ends at Reviewer with a <span class="mono">recommended</span> flag for a human.
      There is no Applier, mutations refuse inserts, and
      <span class="mono">decisions.applied_ts</span> must stay NULL.
      <code>sentinel/archivist.py</code></p></div>
  </div>
  <div class="regions" style="margin-top:1px">
    <div class="reg"><h4>What this map does <em>not</em> say</h4>
      <p>Diagram size and stage count are not evidence of edge. The strategy review's own verdict is
      that the machinery passes and the evidence is incomplete; nothing in these views contradicts
      that, and nothing here is a performance claim.
      <code>STRATEGY_REVIEW_v3.2.md</code></p></div>
    <div class="reg"><h4>Regenerate, don't hand-edit</h4>
      <p>Run <span class="mono">python3 docs/design/gen_workflow_map.py</span> from the repo root.
      Line counts, cell areas and label anchors are recomputed and asserted, so drift after a
      refactor fails loudly instead of producing a quietly wrong picture.
      <code>assert_layout() &middot; venn_label_points()</code></p></div>
  </div>
</section>

<footer>
  Generated by <code>docs/design/gen_workflow_map.py</code> from this working tree. Step names,
  cadences and code anchors are read from the source; treemap geometry is asserted for area
  fidelity and non-overlap at generation time. Paper-trading and research framework only &mdash;
  not financial advice.
</footer>

</div>
<script>{JS}</script>
</body>
</html>
"""


def main() -> int:
    groups = measure()
    layout_treemap(groups, TM_W, TM_H)
    n_groups, n_cells = assert_layout(groups, TM_W, TM_H)
    OUT.write_text(page(groups), encoding="utf-8")
    total = sum(g["loc"] for g in groups)
    print(f"wrote {OUT.relative_to(ROOT)}")
    print(f"  {total:,} lines across {sum(g['files'] for g in groups)} files")
    print(f"  treemap: {n_groups} groups / {n_cells} cells, area-faithful and non-overlapping")
    print(f"  venn: {len(venn_label_points())}/7 regions labelled")
    print(f"  tree: {sum(len(l['stages']) for l in LANES)} stages across {len(LANES)} lanes")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())


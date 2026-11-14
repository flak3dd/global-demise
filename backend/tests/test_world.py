"""GROK World: CFR conflict tracker parsing/fail-safety, exposure, outlook + forecast log, API contract.

All offline — saved, hand-made HTML fixtures mimic the CFR page structure; no network access.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from macrosentiment.api.app import create_app
from macrosentiment.config import Settings
from macrosentiment.core.outlook import ForecastLog, OutlookInputs, compute_outlook
from macrosentiment.data.conflict_tracker import (
    CONFLICT_URL,
    INDEX_URL,
    Conflict,
    ConflictNews,
    ConflictTracker,
    conflict_pressure,
    exposure_for,
    parse_conflict_page,
    parse_index,
    severity,
    world_stability,
)
from macrosentiment.data.sentiment_live import _NATION_COMMODITY_EXPOSURE
from macrosentiment.engine import Engine, Hub
from macrosentiment.store import Store

FIX = Path(__file__).parent / "fixtures" / "cfr"
NOW = datetime(2026, 11, 14, 0, 0, tzinfo=UTC)


def _read(name: str) -> str:
    return (FIX / name).read_text()


class FakeWeb:
    """Serves fixture pages; supports ETag → 304 and scripted failures."""

    def __init__(self) -> None:
        self.pages: dict[str, str] = {
            INDEX_URL: _read("index.html"),
            CONFLICT_URL.format(slug="war-yemen"): _read("war-yemen.html"),
            CONFLICT_URL.format(slug="conflict-ukraine"): _read("conflict-ukraine.html"),
            # Taiwan page missing (404) → that conflict is kept but flagged stale
        }
        self.calls: list[tuple[str, dict[str, str]]] = []
        self.fail_all = False

    def __call__(self, url: str, headers: dict[str, str]) -> tuple[int, bytes, dict[str, str]]:
        self.calls.append((url, dict(headers)))
        if self.fail_all:
            raise OSError("network down")
        body = self.pages.get(url)
        if body is None:
            return 404, b"", {}
        etag = f'"{abs(hash(body))}"'
        if headers.get("If-None-Match") == etag:
            return 304, b"", {"etag": etag}
        return 200, body.encode(), {"etag": etag, "last-modified": "Fri, 13 Nov 2026 00:00:00 GMT"}


def _tracker(tmp_path: Path, web: FakeWeb, clock: list[datetime]) -> tuple[ConflictTracker, list[float]]:
    sleeps: list[float] = []
    tr = ConflictTracker(tmp_path / "world.sqlite3", fetcher=web, sleep=sleeps.append, clock=lambda: clock[0])
    return tr, sleeps


# ---- parsing --------------------------------------------------------------------------------------


def test_parse_index_fixture():
    items = parse_index(_read("index.html"))
    assert [i["slug"] for i in items] == ["war-yemen", "conflict-ukraine", "confrontation-over-taiwan"]
    y = items[0]
    assert y["status"] == "Worsening" and y["us_impact"] == "Medium" and y["types"] == ["Civil War"]
    assert (y["lat"], y["lon"]) == (15.5, 47.5)
    assert y["overview_snippet"].count(".") == 2  # two-sentence snippet only
    uk = items[1]
    assert uk["lat"] is not None and uk["lon"] is not None  # static centroid fallback when CFR gives none


def test_parse_conflict_page_news_and_links():
    d = parse_conflict_page(_read("war-yemen.html"), "war-yemen")
    assert d["status"] == "Worsening" and d["us_impact"] == "Medium"
    n = d["latest_news"][0]
    assert n.title == "Fixture: shipping attacks resume"
    assert n.date.startswith("2026-11-12")
    assert n.bullets[0] == "Fixture bullet about vessels being targeted."  # "(Source)" anchor stripped
    assert len(n.source_names) == len(n.source_urls) == 2
    assert n.url.endswith("/conflict/war-yemen/alerts")
    with pytest.raises(ValueError):
        parse_conflict_page(_read("broken.html"), "x")
    with pytest.raises(ValueError):
        parse_index(_read("broken.html"))


# ---- tracker: polling, cache, fail-safety ----------------------------------------------------------


def test_tracker_refresh_polite_cached_and_failsafe(tmp_path):
    web = FakeWeb()
    clock = [NOW]
    tr, sleeps = _tracker(tmp_path, web, clock)
    assert tr.due() and tr.snapshot() == []

    assert tr.refresh() is True
    snap = {c.slug: c for c in tr.snapshot()}
    assert set(snap) == {"war-yemen", "conflict-ukraine", "confrontation-over-taiwan"}
    assert len(snap["war-yemen"].latest_news) == 2 and not snap["war-yemen"].stale
    assert snap["confrontation-over-taiwan"].stale  # 404 page → kept from index, flagged stale
    assert tr.health.startswith("partial")
    assert sleeps and all(s >= 2.0 for s in sleeps)  # polite spacing between page requests
    assert len(web.calls) == 4 and tr.version == 1

    # Not due again inside the poll interval → no requests
    clock[0] = NOW + timedelta(hours=1)
    assert tr.refresh() is False and len(web.calls) == 4

    # Due again: conditional GETs (ETag) → 304s reuse previous parse
    clock[0] = NOW + timedelta(hours=7)
    n_before = len(web.calls)
    tr.refresh()
    assert any("If-None-Match" in h for _, h in web.calls[n_before:])
    assert {c.slug: c for c in tr.snapshot()}["war-yemen"].latest_news[0].title.startswith("Fixture: shipping")

    # Status change → logged once; daily snapshot remains one row per slug per day
    web.pages[CONFLICT_URL.format(slug="conflict-ukraine")] = _read("conflict-ukraine.html").replace(
        "<span>Unchanging</span>", "<span>Worsening</span>"
    )
    clock[0] = NOW + timedelta(hours=14)
    tr.refresh()
    ch = tr.status_changes()
    assert ch and ch[0]["slug"] == "conflict-ukraine" and ch[0]["new_status"] == "Worsening"
    rows = tr._db.execute("SELECT COUNT(*), COUNT(DISTINCT slug) FROM conflict_snapshots").fetchone()
    assert rows == (3, 3)

    # Total outage: never raises, keeps last good data and marks it stale
    web.fail_all = True
    clock[0] = NOW + timedelta(hours=21)
    assert tr.refresh() is False
    snap2 = tr.snapshot()
    assert len(snap2) == 3 and all(c.stale for c in snap2)
    assert tr.health.startswith("degraded")

    # Garbage index page → same fail-safe behaviour
    web.fail_all = False
    web.pages[INDEX_URL] = _read("broken.html")
    clock[0] = NOW + timedelta(hours=28)
    assert tr.refresh() is False and len(tr.snapshot()) == 3
    tr.close()

    # Cache survives restart (offline start shows last good data)
    tr2, _ = _tracker(tmp_path, FakeWeb(), clock)
    assert len(tr2.snapshot()) == 3 and tr2.version >= 1
    tr2.close()


# ---- exposure + scores -----------------------------------------------------------------------------


def test_exposure_reuses_g1_table_and_sides():
    w, side = exposure_for("conflict-ukraine")
    for root, x in _NATION_COMMODITY_EXPOSURE["RU"][1].items():
        assert w[root] >= x  # G1 nation weights are preserved (max-merge)
    assert side["ZW"] == 1
    w, side = exposure_for("confrontation-over-taiwan")
    assert w["HG"] > 0 and side["HG"] == -1  # demand-side shock
    w, side = exposure_for("confrontation-between-united-states-and-iran")
    assert side.get("GC") == 1  # haven always escalation → up
    assert exposure_for("instability-haiti") == ({}, {})


def _c(status: str, impact: str, news_days: list[float]) -> Conflict:
    return Conflict(
        slug="x",
        name="X",
        url="",
        region="",
        types=[],
        us_impact=impact,
        status=status,
        overview_snippet="",
        latest_news=[
            ConflictNews(
                date=(NOW - timedelta(days=d)).isoformat(),
                title="t",
                bullets=[],
                source_names=[],
                source_urls=[],
                url="",
            )
            for d in news_days
        ],
    )


def test_severity_stability_pressure_ranges():
    hot = severity(_c("Worsening", "Critical", [0.5, 1, 2, 3, 4]), NOW)["severity"]
    cold = severity(_c("Improving", "Low", []), NOW)["severity"]
    assert 0 <= cold < hot <= 100
    assert world_stability([]) == 100.0
    assert world_stability([hot] * 5) < world_stability([cold] * 5)
    p = conflict_pressure([(hot, {"CL": 0.9}), (hot, {"CL": 0.5, "GC": 0.3})])
    assert 0 < p["GC"] < p["CL"] <= 1


# ---- outlook + forecast log ------------------------------------------------------------------------


def _inputs(**kw) -> OutlookInputs:
    base = dict(
        root="CL",
        price=70.0,
        panama=70.0,
        iv30_pct=32.0,
        rv_ann=0.28,
        f_tilde=0.5,
        carry=0.2,
        trend=0.3,
        cot_rank=0.5,
        conflict_pressure=0.2,
        conflict_dir=0.1,
    )
    base.update(kw)
    return OutlookInputs(**base)


def test_outlook_bands_and_bounds():
    out = compute_outlook(_inputs())
    for h in out["horizons"]:
        assert h["lo95"] < h["lo68"] < h["mid"] < h["hi68"] < h["hi95"]
    d1, d5 = out["horizons"]
    assert d5["hi95"] - d5["lo95"] > d1["hi95"] - d1["lo95"]
    assert -1 <= out["lean"] <= 1 and 0.44 <= out["p_up"] <= 0.56  # small edge only, by design
    calm = compute_outlook(_inputs(f_tilde=0.0, conflict_pressure=0.0))
    tense = compute_outlook(_inputs(f_tilde=2.5, conflict_pressure=0.8))
    assert tense["vol_ann_pct"] > calm["vol_ann_pct"]
    assert {d["key"] for d in out["vol_drivers"]} and {d["key"] for d in out["direction_drivers"]}


def test_forecast_log_scores_coverage(tmp_path):
    log = ForecastLog(tmp_path / "w.sqlite3", feed="synthetic", session="s1")
    t = NOW
    px = 70.0
    for _ in range(40):  # 10 days of 6-hourly steps, flat-ish drift
        out = compute_outlook(_inputs(price=px, panama=px))
        log.score("CL", t, px)
        log.maybe_log(t, t, out, px)
        log.flush()
        t += timedelta(hours=6)
        px *= 1.001
    rec = log.track_record("CL")
    h1 = next(h for h in rec["horizons"] if h["horizon"] == "1d")
    assert h1["n"] > 20 and h1["cover95"] == 1.0  # small moves sit inside the 95% band
    assert h1["dir_n"] > 0 and h1["dir_hit"] is not None
    assert rec["pending"] > 0
    # Only logs every 6h of market time per root
    assert not log.maybe_log(t - timedelta(hours=1), t, compute_outlook(_inputs()), 70.0)
    log.close()


# ---- engine/API contract ---------------------------------------------------------------------------


def _settings(tmp_path: Path, name: str) -> Settings:
    return Settings(
        db_path=tmp_path / name / "main.sqlite3",
        feed="synthetic",
        active_roots=("CL", "GC"),
        warmup_days=50,
        autostart=False,
        api_token="tok",
    )


def test_conflicts_api_contract(tmp_path):
    # Populate a world DB offline from fixtures (fetched "now", i.e. after the synthetic replay), then point an
    # engine at it. Trading impact of the conflict channel is covered in test_conflict_channel.py.
    s1 = _settings(tmp_path, "with")
    s1.db_path.parent.mkdir(parents=True)
    tr, _ = _tracker(s1.db_path.parent, FakeWeb(), [datetime.now(UTC)])
    tr.refresh()
    tr.close()
    assert (s1.db_path.parent / "world.sqlite3").exists()
    s1 = Settings(**{**s1.__dict__, "world_db_path": s1.db_path.parent / "world.sqlite3"})

    eng = Engine(s1, Store(s1.db_path), hub=Hub())
    eng.warmup()

    app = create_app(s1, engine=eng)
    with TestClient(app) as client:
        res = client.get("/api/conflicts").json()
        assert res["summary"]["display_only"] is False and res["summary"]["n_conflicts"] == 3
        ch = res["summary"]["channel"]
        assert ch["enabled"] is True and ch["cap"] == 0.15 and set(ch["roots"]) >= {"CL", "GC"}
        # Evaluated at engine market time (Aug 2026), before the data existed → nothing applied (point-in-time).
        assert all(v["delta_f"] == 0.0 for v in ch["roots"].values())
        assert set(res["headlines"]) >= {"CL", "GC"} and "n_wire_items" in res
        y = next(c for c in res["conflicts"] if c["slug"] == "war-yemen")
        cl = next(a for a in y["affected"] if a["root"] == "CL")
        assert cl["regime"] in {"calm", "anxiety", "panic", "euphoria"} and cl["active_trading"] is True
        assert cl["conflict_df"] == 0.0
        assert y["latest_news"][0]["source_urls"][0].startswith("https://")
        assert y["sentiment_note"].startswith("Worsening → CL")
        assert client.get("/api/conflicts/war-yemen").json()["slug"] == "war-yemen"
        assert client.get("/api/conflicts/nope").status_code == 404

        snap = client.get("/api/state").json()
        assert snap["world"]["n_conflicts"] == 3 and 0 <= snap["world"]["stability"] <= 100
        assert snap["commodities"]["CL"]["conflict_df"] == 0.0
        assert snap["outlook"]["root"] == snap["engine"]["selected_root"]
        assert snap["outlook"]["horizons"][0]["horizon"] == "1d"
        o = client.get("/api/outlook/gc").json()
        assert o["root"] == "GC" and "_sd" not in o["horizons"][0]
        assert o["track_record"]["horizons"][0]["n"] >= 0 and o["track_record"]["persistent"] is True


def test_world_disabled_by_default_no_network(tmp_path, monkeypatch):
    import macrosentiment.data.conflict_tracker as ct

    def boom(*a, **k):  # pragma: no cover - would only run on a regression
        raise AssertionError("network used in tests")

    monkeypatch.setattr(ct, "http_fetch", boom)
    s = _settings(tmp_path, "off")
    assert s.conflicts_enabled is False
    eng = Engine(s, Store(s.db_path), hub=Hub())
    with TestClient(create_app(s, engine=eng)) as client:
        res = client.get("/api/conflicts").json()
        assert res["conflicts"] == [] and res["summary"]["stability"] == 100.0

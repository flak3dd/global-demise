"""GROK World glue: CFR conflicts ⨝ live engine sentiment, the conflict trading channel, and the outlook log.

Conflict data reaches trading through exactly one door: :class:`ConflictChannel` (a capped, point-in-time
addition to fear F, see ``core/conflict_channel.py``), which this module keeps in sync with the CFR cache.
Everything else here (map analytics, wire matching, GROK outlook) is analysis for the UI.
"""

from __future__ import annotations

import contextlib
import math
import threading
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

from macrosentiment.api.schemas import (
    CalibrationView,
    CommoditySnapshot,
    ConflictAffectedView,
    ConflictChannelRootView,
    ConflictChannelView,
    ConflictNewsView,
    ConflictsResponse,
    ConflictView,
    DriverView,
    NewsItemView,
    OutlookHorizonView,
    OutlookView,
    StatusChangeView,
    TrackRecordView,
    WorldSummaryView,
    WorldTopView,
)
from macrosentiment.core.commodity import SPECS, UNIVERSE_ORDER
from macrosentiment.core.conflict_channel import (
    CONFLICT_CHANNEL_VERSION,
    DEFAULT_WEIGHT,
    ConflictChannel,
    ConflictObservation,
    WorseningChange,
    fear_pressure,
)
from macrosentiment.core.outlook import ForecastLog, OutlookInputs, compute_outlook
from macrosentiment.data.conflict_tracker import (
    CONFLICT_MODEL_VERSION,
    INDEX_URL,
    Conflict,
    ConflictTracker,
    actor_regex,
    conflict_pressure,
    exposure_for,
    pressure_strength,
    severity,
    world_stability,
)
from macrosentiment.data.sentiment_live import ScoredNewsItem

REGIME_RANK = {"calm": 0, "euphoria": 1, "anxiety": 2, "panic": 3}
LIVE_WIRE_MAX = 6


LIVE_HEADLINES_MAX = 12


class WorldIntel:
    def __init__(
        self,
        db_path: Path,
        feed: str,
        conflict_trading: bool = False,
        conflict_weight: float = DEFAULT_WEIGHT,
        roots: tuple[str, ...] = UNIVERSE_ORDER,
    ) -> None:
        self.roots: tuple[str, ...] = tuple(dict.fromkeys(r for r in roots if r in SPECS)) or UNIVERSE_ORDER
        self.tracker = ConflictTracker(db_path)
        self.forecasts = ForecastLog(db_path, feed=feed, session=uuid.uuid4().hex[:12])
        self.channel = ConflictChannel(enabled=conflict_trading, weight=conflict_weight)
        self._chan_lock = threading.Lock()
        self._chan_src = -1
        self._cache_key: tuple[int, int] | None = None
        self._sev: dict[str, dict[str, float]] = {}
        self._exp: dict[str, tuple[dict[str, float], dict[str, int]]] = {}
        self.pressure: dict[str, float] = {}
        self.conflict_dir: dict[str, float] = {}
        self.outlooks: dict[str, dict] = {}
        self.outlook_ts: datetime | None = None
        self.sync_channel()

    # ---- conflict trading channel (point-in-time) -----------------------------------------------
    def sync_channel(self) -> bool:
        """Rebuild the channel's PIT observations when the CFR cache changed. Cheap no-op otherwise."""
        if self.tracker.version == self._chan_src:
            return False
        with self._chan_lock:
            v = self.tracker.version
            if v == self._chan_src:
                return False
            obs_raw, changes = self.tracker.channel_history()
            obs = []
            for ts, conflicts in obs_raw:
                rows = []
                for c in conflicts:
                    w, side = exposure_for(c.slug)
                    rows.append((severity(c, ts)["severity"], w, side))
                obs.append(ConflictObservation(ts, fear_pressure(rows)))
            worse = []
            for ch in changes:
                ts = _ts(ch["available_ts"])
                if ts is not None and ch["new_status"].strip().lower() == "worsening":
                    worse.append(WorseningChange(ts, ch["slug"], exposure_for(ch["slug"])[0]))
            self.channel.load(obs, worse)
            self._chan_src = v
        return True

    def channel_view(self, at: datetime | None) -> ConflictChannelView:
        ts = at or datetime.now(UTC)
        roots = {}
        for r in self.roots:
            c = self.channel.contribution(r, ts)
            roots[r] = ConflictChannelRootView(
                pressure=c.pressure,
                worsening=c.worsening,
                delta_f=round(c.delta_f, 4),
                capped=c.capped,
                as_of=c.as_of.isoformat() if c.as_of else None,
            )
        return ConflictChannelView(
            enabled=self.channel.enabled,
            version=CONFLICT_CHANNEL_VERSION,
            weight=self.channel.weight,
            cap=self.channel.cap,
            n_observations=self.channel.n_observations,
            evaluated_at=ts.isoformat(),
            roots=roots,
        )

    # ---- conflict analytics (recomputed when data changes, or every 10 min for recency decay) ----
    def _refresh(self) -> list[Conflict]:
        conflicts = self.tracker.snapshot()
        now = datetime.now(UTC)
        key = (self.tracker.version, int(now.timestamp() // 600))
        if key == self._cache_key:
            return conflicts
        self._cache_key = key
        self._sev = {c.slug: severity(c, now) for c in conflicts}
        self._exp = {c.slug: exposure_for(c.slug) for c in conflicts}
        self.pressure = conflict_pressure([(self._sev[c.slug]["severity"], self._exp[c.slug][0]) for c in conflicts])
        dirs: dict[str, float] = {}
        for c in conflicts:
            sev = pressure_strength(self._sev[c.slug]["severity"])
            w, side = self._exp[c.slug]
            for r, x in w.items():
                dirs[r] = dirs.get(r, 0.0) + sev * x * side.get(r, 1)
        self.conflict_dir = {r: round(math.tanh(v), 3) for r, v in dirs.items()}
        return conflicts

    def summary(self, at: datetime | None = None) -> WorldSummaryView:
        """``at`` = engine market time, so the channel view shows what trading is using right now."""
        self.sync_channel()
        conflicts = self._refresh()
        sevs = [self._sev[c.slug]["severity"] for c in conflicts]
        ranked = sorted(conflicts, key=lambda c: -self._sev[c.slug]["severity"])
        top = [
            WorldTopView(
                slug=c.slug,
                name=c.name,
                status=c.status,
                severity=self._sev[c.slug]["severity"],
                roots=sorted(self._exp[c.slug][0], key=lambda r: -self._exp[c.slug][0][r]),
            )
            for c in ranked[:8]
        ]
        last = self.tracker.last_success
        return WorldSummaryView(
            model_version=CONFLICT_MODEL_VERSION,
            source_url=INDEX_URL,
            stability=world_stability(sevs),
            n_conflicts=len(conflicts),
            n_worsening=sum(1 for c in conflicts if c.status.lower() == "worsening"),
            updated_at=last.isoformat() if last else None,
            health=self.tracker.health,
            stale=any(c.stale for c in conflicts)
            or (last is not None and datetime.now(UTC) - last > timedelta(hours=18)),
            version=self.tracker.version,
            pressure=dict(self.pressure),
            top=top,
            display_only=not self.channel.enabled,
            channel=self.channel_view(at),
        )

    def conflicts_response(
        self,
        comms: dict[str, CommoditySnapshot],
        news: list[ScoredNewsItem],
        active_roots: set[str],
        slug: str | None = None,
        at: datetime | None = None,
    ) -> ConflictsResponse:
        summary = self.summary(at)
        conflicts = self._refresh()
        chan = summary.channel
        recent = sorted(news[-300:], key=lambda n: n.publish_ts, reverse=True)  # newest first
        rx_by_slug = {c.slug: actor_regex(c.slug) for c in conflicts}
        links: dict[str, list[str]] = {}
        for n in recent:
            hits = [s for s, rx in rx_by_slug.items() if rx is not None and rx.search(n.headline)]
            if hits:
                links[n.item_id] = hits
        views: list[ConflictView] = []
        for c in conflicts:
            if slug and c.slug != slug:
                continue
            weights, side = self._exp[c.slug]
            affected: list[ConflictAffectedView] = []
            for r in sorted(weights, key=lambda k: -weights[k]):
                cs = comms.get(r)
                if cs is None:
                    continue
                affected.append(
                    ConflictAffectedView(
                        root=r,
                        name=SPECS[r].name if r in SPECS else r,
                        weight=weights[r],
                        side=side.get(r, 1),
                        regime=cs.regime.state,
                        f=cs.f,
                        f_tilde=cs.f_tilde,
                        f_fast=cs.f_fast,
                        f_slow=cs.f_slow,
                        news_shock=cs.news_shock,
                        active_trading=r in active_roots,
                        conflict_df=chan.roots[r].delta_f if chan and r in chan.roots else 0.0,
                    )
                )
            worst = max((a.regime for a in affected), key=lambda g: REGIME_RANK.get(g, 0), default=None)
            wire: list[NewsItemView] = []
            for n in recent:
                if c.slug in links.get(n.item_id, ()):
                    wire.append(_news_view(n, links.get(n.item_id)))
                    if len(wire) >= LIVE_WIRE_MAX:
                        break
            views.append(
                ConflictView(
                    slug=c.slug,
                    name=c.name,
                    url=c.url,
                    region=c.region,
                    types=c.types,
                    us_impact=c.us_impact,
                    status=c.status,
                    overview_snippet=c.overview_snippet,
                    date_modified=c.date_modified,
                    lat=c.lat,
                    lon=c.lon,
                    severity=self._sev[c.slug]["severity"],
                    severity_parts={k: float(v) for k, v in self._sev[c.slug].items()},
                    stale=c.stale,
                    latest_news=[ConflictNewsView(**n.__dict__) for n in c.latest_news],
                    exposure=weights,
                    affected=affected,
                    worst_regime=worst,
                    live_wire=wire,
                    sentiment_note=_note(c, affected, chan.enabled if chan else False),
                )
            )
        changes = [StatusChangeView(**x) for x in self.tracker.status_changes(30)]
        # Live headlines per market: wire items tagged with the root, or naming an actor of a conflict exposed to it.
        exposed = {c.slug: self._exp[c.slug][0] for c in conflicts}
        headlines: dict[str, list[NewsItemView]] = {}
        for r in self.roots:
            out: list[NewsItemView] = []
            for n in recent:
                linked = links.get(n.item_id, [])
                if r in n.commodities or any(exposed.get(s, {}).get(r, 0.0) > 0 for s in linked):
                    out.append(_news_view(n, linked))
                    if len(out) >= LIVE_HEADLINES_MAX:
                        break
            headlines[r] = out
        return ConflictsResponse(
            summary=summary,
            conflicts=views,
            status_changes=changes,
            headlines=headlines,
            n_wire_items=len(recent),
        )

    # ---- outlook ---------------------------------------------------------------------------------
    def step(self, now: datetime, inputs: dict[str, OutlookInputs], phase: str = "forward") -> None:
        """Called once per processed bar batch: score matured forecasts, log new ones (every 6h market time)."""
        self._refresh()
        wall = datetime.now(UTC)
        for root, x in inputs.items():
            x = OutlookInputs(
                **{
                    **x.__dict__,
                    "conflict_pressure": self.pressure.get(root, 0.0),
                    "conflict_dir": self.conflict_dir.get(root, 0.0),
                }
            )
            self.forecasts.score(root, now, x.panama, wall)
            cal = self.forecasts.calibrator(root)
            out = compute_outlook(x, calibrator=cal)
            self.outlooks[root] = out
            inputs_rec = {
                **{k: (round(v, 6) if isinstance(v, float) else v) for k, v in x.__dict__.items()},
                "conflict_model": CONFLICT_MODEL_VERSION,
                "conflict_channel": CONFLICT_CHANNEL_VERSION if self.channel.enabled else "off",
                "conflict_df": round(self.channel.fear_add(root, now), 4),
            }
            self.forecasts.maybe_log(now, wall, out, x.panama, phase=phase, inputs=inputs_rec)
        self.forecasts.flush()
        self.outlook_ts = now

    def outlook_view(self, root: str) -> OutlookView | None:
        out = self.outlooks.get(root)
        if out is None:
            return None
        cal_dict = out.get("calibration") or self.forecasts.calibrator(root).as_dict()
        return OutlookView(
            root=root,
            model_version=out["model_version"],
            made_ts=self.outlook_ts,
            price=out["price"],
            vol_ann_pct=out["vol_ann_pct"],
            base_vol_ann_pct=out["base_vol_ann_pct"],
            vol_scale=float(out.get("vol_scale", 1.0)),
            iv_standin=out["iv_standin"],
            conflict_pressure=self.pressure.get(root, 0.0),
            vol_drivers=[DriverView(**d) for d in out["vol_drivers"]],
            lean=out["lean"],
            p_up=out["p_up"],
            p_up_raw=out.get("p_up_raw", out["p_up"]),
            p_up_calibrated=out.get("p_up_calibrated"),
            direction_drivers=[DriverView(**d) for d in out["direction_drivers"]],
            horizons=[
                OutlookHorizonView(**{k: v for k, v in h.items() if not k.startswith("_")}) for h in out["horizons"]
            ],
            track_record=TrackRecordView(**self.forecasts.track_record(root)),
            track_record_all=TrackRecordView(**self.forecasts.track_record(None)),
            calibration=CalibrationView(**cal_dict),
        )

    def close(self) -> None:
        for closer in (self.tracker.close, self.forecasts.close):
            with contextlib.suppress(Exception):  # shutdown must not raise
                closer()


def _ts(s: str | None) -> datetime | None:
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def _news_view(n: ScoredNewsItem, conflicts: list[str] | None = None) -> NewsItemView:
    return NewsItemView(
        item_id=n.item_id,
        source=n.source,
        tier1=n.tier1,
        publish_ts=n.publish_ts,
        headline=n.headline,
        channel=n.channel,
        commodities=list(n.commodities),
        fear_pressure=n.fear_pressure,
        price_direction=n.price_direction,
        urgency=n.urgency,
        is_rumor=n.is_rumor,
        is_retraction=n.is_retraction,
        cluster_id=n.cluster_id,
        url=n.url,
        conflicts=list(conflicts or []),
    )


def _note(c: Conflict, affected: list[ConflictAffectedView], trading: bool = False) -> str:
    """e.g. 'Worsening → CL Anxiety, fear +1.20 (news +0.40); NG Calm, fear −0.30'."""
    if not affected:
        return f"{c.status or 'Status n/a'} → no tracked commodity exposure"
    parts = []
    for a in affected[:3]:
        news = f", news {a.news_shock:+.2f}" if abs(a.news_shock) >= 0.01 else ""
        cdf = f", conflict {a.conflict_df:+.2f}" if trading and a.conflict_df >= 0.005 else ""
        parts.append(f"{a.root} {a.regime.capitalize()} (F {a.f:+.2f}, fast {a.f_fast:+.2f}{news}{cdf})")
    return f"{c.status or 'Status n/a'} → " + "; ".join(parts)

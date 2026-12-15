"""Tests for strictly causal GDELT escalation-change & de-escalation detector."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from macrosentiment.core.escalation_shock import TheaterEscalationTracker
from macrosentiment.data.gdelt_archive import GdeltBucket


def _bucket(
    theater: str,
    ts: datetime,
    *,
    all_urls: int = 250,
    sup_ev: int = 30,
    sup_urls: int = 15,
    sup_doms: int = 10,
    sup_mc: int = 2,
    sup_kin: int = 1,
    sup_yc: int = 2,
    sup_gs: float = 1.0,
    sup_tn: float = -1.5,
    core_urls: int = 8,
    core_mc: int = 1,
    core_kin: int = 0,
) -> GdeltBucket:
    return GdeltBucket(
        theater=theater,
        bucket_utc=ts - timedelta(minutes=15),
        available_ts=ts,
        ev_cnt=all_urls * 2,
        url_cnt=all_urls,
        dom_cnt=max(1, all_urls // 2),
        mentions=all_urls * 4,
        goldstein_sum=sup_gs * all_urls * 2,
        goldstein_w_sum=sup_gs * all_urls * 4,
        goldstein_min=-2.0,
        tone_sum=sup_tn * all_urls * 2,
        tone_w_sum=sup_tn * all_urls * 4,
        tone_min=-5.0,
        mat_conf_urls=sup_mc * 3,
        mat_conf_doms=sup_mc * 2,
        mat_conf_mentions=sup_mc * 6,
        kinetic_urls=sup_kin * 2,
        kinetic_doms=sup_kin * 2,
        kinetic_mentions=sup_kin * 4,
        coerce_urls=1,
        verb_conf_urls=2,
        coop_urls=sup_yc * 2,
        coop_doms=sup_yc,
        yield_coop_urls=sup_yc * 2,
        yield_coop_doms=sup_yc,
        sup_ev_cnt=sup_ev,
        sup_url_cnt=sup_urls,
        sup_dom_cnt=sup_doms,
        sup_mentions=sup_ev * 2,
        sup_goldstein_sum=sup_gs * sup_ev,
        sup_goldstein_w_sum=sup_gs * sup_ev * 2,
        sup_tone_sum=sup_tn * sup_ev,
        sup_tone_w_sum=sup_tn * sup_ev * 2,
        sup_mat_conf_urls=sup_mc,
        sup_mat_conf_doms=sup_mc,
        sup_kinetic_urls=sup_kin,
        sup_kinetic_doms=sup_kin,
        sup_coerce_urls=1,
        sup_coop_urls=sup_yc,
        sup_yield_coop_urls=sup_yc,
        sup_yield_coop_doms=sup_yc,
        core_url_cnt=core_urls,
        core_dom_cnt=core_urls,
        core_mentions=core_urls * 2,
        core_goldstein_sum=sup_gs * core_urls,
        core_tone_sum=sup_tn * core_urls,
        core_mat_conf_doms=core_mc,
        core_kinetic_doms=core_kin,
        core_yield_coop_doms=sup_yc,
    )


def test_escalation_shock_and_weekend_capture_with_deescalation():
    tr = TheaterEscalationTracker("GULF_RED_SEA", baseline_days=60, min_baseline=20)
    t0 = datetime(2023, 1, 2, 19, 30, tzinfo=UTC)
    # 25 calm baseline days
    for d in range(25):
        day_ts = t0 + timedelta(days=d)
        tr.ingest(_bucket("GULF_RED_SEA", day_ts - timedelta(hours=1)))
        snap = tr.evaluate_session(day_ts, day_ts - timedelta(days=1))
        if d >= 20:
            assert snap.escalation_score < 1.0

    # Weekend shock on Saturday morning (54h before Monday settle)
    fri_ts = t0 + timedelta(days=25)
    tr.ingest(_bucket("GULF_RED_SEA", fri_ts - timedelta(hours=1)))
    tr.evaluate_session(fri_ts, fri_ts - timedelta(days=1))

    sat_shock_ts = fri_ts + timedelta(hours=18)  # Saturday 13:30 UTC
    tr.ingest(
        _bucket(
            "GULF_RED_SEA",
            sat_shock_ts,
            sup_ev=200,
            sup_urls=120,
            sup_doms=90,
            sup_mc=80,
            sup_kin=60,
            sup_yc=1,
            sup_gs=-7.5,
            sup_tn=-6.5,
            core_urls=80,
            core_mc=60,
            core_kin=50,
        )
    )
    mon_ts = fri_ts + timedelta(days=3)
    tr.ingest(_bucket("GULF_RED_SEA", mon_ts - timedelta(hours=1)))  # back to normal by Monday
    mon_snap = tr.evaluate_session(mon_ts, fri_ts)
    assert mon_snap.escalation_score >= 4.0
    assert mon_snap.d_sup_goldstein < -3.0
    assert mon_snap.d_sup_tone < -2.0
    assert mon_snap.deescalation_score == 0.0  # negative Goldstein spike must never score as de-escalation

    # Next day diplomatic ceasefire / de-escalation spike
    tue_ts = mon_ts + timedelta(days=1)
    tr.ingest(
        _bucket(
            "GULF_RED_SEA",
            tue_ts - timedelta(hours=2),
            sup_ev=120,
            sup_urls=80,
            sup_doms=60,
            sup_mc=2,
            sup_kin=0,
            sup_yc=55,
            sup_gs=5.5,
            sup_tn=2.5,
        )
    )
    tue_snap = tr.evaluate_session(tue_ts, mon_ts)
    assert tue_snap.deescalation_score >= 4.0
    assert tue_snap.escalation_score < 1.0


def test_outage_guard_prevents_false_low_coverage_shock():
    tr = TheaterEscalationTracker("BLACK_SEA", baseline_days=60, min_baseline=10)
    t0 = datetime(2023, 3, 1, 19, 15, tzinfo=UTC)
    for d in range(15):
        ts = t0 + timedelta(days=d)
        tr.ingest(_bucket("BLACK_SEA", ts - timedelta(hours=1), all_urls=300))
        tr.evaluate_session(ts, ts - timedelta(days=1))

    # GDELT outage day (almost zero URLs)
    outage_ts = t0 + timedelta(days=15)
    tr.ingest(_bucket("BLACK_SEA", outage_ts - timedelta(hours=1), all_urls=2, sup_ev=1, sup_gs=-10.0))
    out_snap = tr.evaluate_session(outage_ts, outage_ts - timedelta(days=1))
    assert out_snap.coverage_ok is False
    assert out_snap.escalation_score == 0.0

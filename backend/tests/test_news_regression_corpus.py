"""World-risk hardening item 3: labelled headline regression corpus + event-shock containment rules."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from macrosentiment.data.sentiment_live import NEWS_CLASSIFIER_VERSION, NarrativeClusterTracker, classify_commodity_item

CORPUS = json.loads((Path(__file__).parent / "fixtures" / "news_regression_corpus.json").read_text())


@pytest.mark.parametrize("case", CORPUS["items"], ids=[c["id"] for c in CORPUS["items"]])
def test_corpus_case(case):
    r = classify_commodity_item(case["headline"], case["source"], case["tier1"])
    exp = case["expect"]
    rel = set(r["relevant"])
    assert rel <= set(r["commodities"])
    if "channel" in exp:
        assert r["channel"] == exp["channel"], r
    for ch in exp.get("channel_not", []):
        assert r["channel"] != ch, r
    if exp.get("relevant_empty"):
        assert rel == set(), r
    assert set(exp.get("relevant_include", [])) <= rel, r
    assert not (set(exp.get("relevant_exclude", [])) & rel), r


def test_corpus_has_both_reported_false_positives():
    ids = {c["id"] for c in CORPUS["items"]}
    assert {"fp-fed-payment-services", "fp-state-drug-trafficking"} <= ids


def test_tracker_stamps_version_relevance_and_tier1_on_clusters():
    from datetime import UTC, datetime

    t = NarrativeClusterTracker()
    now = datetime(2026, 11, 18, 18, 30, tzinfo=UTC)
    item, _ = t.ingest(
        headline="U.S. Sanctions Hizballah Front Organization and Iran-Backed Financial Network",
        source="us_state_dept", tier1=True, publish_ts=now, available_ts=now,
    )
    assert item is not None and item.classifier_version == NEWS_CLASSIFIER_VERSION
    assert item.relevant == ("CL",)
    (cl,) = t.active_summaries(now)
    assert cl.tier1 and cl.relevant == ("CL",)
    item2, _ = t.ingest(
        headline=(
            "Sanctioning Major International Drug Trafficking Organizations Linked to Foreign Terrorist Organizations"
        ),
        source="us_state_dept", tier1=True, publish_ts=now, available_ts=now,
    )
    assert item2 is not None and item2.relevant == ()

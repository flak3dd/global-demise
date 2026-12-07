"""Effective-config audit trail: hash in ``runs.config``, change events, token-file loading, Makefile pin."""

from __future__ import annotations

import json
import sqlite3

import pytest

from macrosentiment.config import (
    PROFILE_ENV,
    Settings,
    config_diff,
    config_hash,
    effective_config,
)
from macrosentiment.engine import Engine, Hub
from macrosentiment.store import Store


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for var in ("MSA_STRATEGY_PROFILE", "MSA_API_TOKEN", "MSA_API_TOKEN_FILE", *PROFILE_ENV.values()):
        monkeypatch.delenv(var, raising=False)


def _engine(tmp_path):
    s = Settings(
        db_path=tmp_path / "c.sqlite3", feed="synthetic", active_roots=("CL",), warmup_days=10, autostart=False
    )
    return Engine(s, Store(s.db_path), hub=Hub()), s


def test_runs_config_records_effective_values_and_hash(tmp_path):
    eng, s = _engine(tmp_path)
    eng.store.commit()
    row = sqlite3.connect(s.db_path).execute("select config from runs order by id desc limit 1").fetchone()
    cfg = json.loads(row[0])
    assert cfg["config_hash"] == eng.config_hash and len(eng.config_hash) == 16
    assert cfg["sigma_target_eff"] == pytest.approx(s.eff_sigma_target)
    assert cfg["config"]["sigma_target_ann"] == pytest.approx(0.10)
    assert cfg["config"]["book_risk_frac"] == pytest.approx(0.006)
    assert eng.snapshot().engine.config_hash == eng.config_hash


def test_hash_is_stable_and_moves_with_profile_edits(tmp_path):
    eng, _ = _engine(tmp_path)
    h0 = eng.config_hash
    assert config_hash(eng.config_snapshot) == h0
    eng.update_profile({"max_margin_frac": 0.35})  # tightening edit is still a *change* and must be audited
    assert eng.config_hash != h0
    ev = [e for e in eng.events if e.kind == "config_change"]
    assert ev and ev[-1].data["old_hash"] == h0 and ev[-1].data["new_hash"] == eng.config_hash
    assert "profile.max_margin_frac" in ev[-1].data["diff"]
    h1 = eng.config_hash
    eng.update_profile({"max_margin_frac": 0.35})  # no-op edit: no new event, same hash
    assert eng.config_hash == h1 and len([e for e in eng.events if e.kind == "config_change"]) == 1


def test_config_diff_flattens_nested_changes():
    a = {"x": 1, "p": {"m": 0.4, "k": 3}}
    b = {"x": 1, "p": {"m": 0.7, "k": 3}, "n": 2}
    assert config_diff(a, b) == {"p.m": (0.4, 0.7), "n": (None, 2)}


def test_hash_ignores_secrets_and_paths():
    base = Settings(feed="synthetic")
    other = Settings(feed="synthetic", api_token="secret", port=9999)
    kw = dict(profile_name="balanced", profile_weights={}, profile_effective={}, profile_base={})
    assert config_hash(effective_config(base, **kw)) == config_hash(effective_config(other, **kw))


def test_api_token_file_is_preferred_and_unreadable_file_fails_closed(tmp_path, monkeypatch):
    f = tmp_path / "tok"
    f.write_text("file-token\n")
    monkeypatch.setenv("MSA_API_TOKEN", "env-token")
    monkeypatch.setenv("MSA_API_TOKEN_FILE", str(f))
    assert Settings.from_env().api_token == "file-token"
    monkeypatch.setenv("MSA_API_TOKEN_FILE", str(tmp_path / "missing"))
    with pytest.raises(SystemExit):
        Settings.from_env()
    f.write_text("\n")
    monkeypatch.setenv("MSA_API_TOKEN_FILE", str(f))
    with pytest.raises(SystemExit):
        Settings.from_env()

"""Shared pytest fixtures for MacroSentiment Alpha v3.2 Commodities Edition."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest


@pytest.fixture
def t0() -> datetime:
    return datetime(2026, 1, 5, 14, 30, tzinfo=UTC)


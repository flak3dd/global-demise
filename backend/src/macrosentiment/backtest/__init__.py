"""True stitched historical futures backtester & OOS promotion validator for MacroSentiment α v3.2."""

from macrosentiment.backtest.runner import (
    BacktestConfig,
    BacktestResult,
    run_sentinel_replay,
    run_stitched_backtest,
)
from macrosentiment.backtest.stitched_data import (
    StitchedUniverseMetadata,
    fetch_historical_stitched_universe,
    fetch_pit_cot_history,
    load_contracts_from_csv_dir,
    stitch_continuous_roll_adjusted,
    stitch_multi_contract_series,
)

__all__ = [
    "BacktestConfig",
    "BacktestResult",
    "StitchedUniverseMetadata",
    "fetch_historical_stitched_universe",
    "fetch_pit_cot_history",
    "load_contracts_from_csv_dir",
    "run_sentinel_replay",
    "run_stitched_backtest",
    "stitch_continuous_roll_adjusted",
    "stitch_multi_contract_series",
]

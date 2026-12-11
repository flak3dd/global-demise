.PHONY: run run-active run-patient install dev dev-synthetic backend frontend build serve live synthetic backtest backtest-stitched backtest-cv backtest-signal-suite backtest-ablate-anxiety backtest-stress backtest-baseline backtest-status backtest-stop burnin-status burnin-preflight independent-audit ibkr-smoke test lint sentinel sentinel-stop sentinel-status sentinel-once ios-build ios-test ios-sim ios-open

# Plain `make` = `make run` = build the UI and start LIVE paper trading (real CME/CFTC/Cboe data + live
# news wires, CFR conflicts feeding the capped conflict channel). `make synthetic` = offline replay.
.DEFAULT_GOAL := run

run: live

install:
	cd backend && uv sync --python 3.11 --extra dev
	cd frontend && npm install

# Default backend CLI launches live real-world CME/CFTC/Cboe/RSS paper-testing (MSA_FEED=live)
backend:
	cd backend && MSA_FEED=live MSA_SIGMA_TARGET=$${MSA_SIGMA_TARGET:-0.10} MSA_BOOK_RISK_FRAC=$${MSA_BOOK_RISK_FRAC:-0.006} uv run python -m macrosentiment

frontend:
	cd frontend && npm run dev

# Live backend on :8000 and Vite dev server on :5173 (proxying /api and /ws). Ctrl+C stops both.
dev:
	@trap 'kill 0' INT TERM; \
	(cd backend && MSA_FEED=live MSA_SIGMA_TARGET=$${MSA_SIGMA_TARGET:-0.10} MSA_BOOK_RISK_FRAC=$${MSA_BOOK_RISK_FRAC:-0.006} uv run python -m macrosentiment) & \
	(cd frontend && npm run dev) & \
	wait

# Offline deterministic synthetic 8-commodity replay on :8000 + Vite :5173
dev-synthetic:
	@trap 'kill 0' INT TERM; \
	(cd backend && MSA_FEED=synthetic uv run python -m macrosentiment) & \
	(cd frontend && npm run dev) & \
	wait

build:
	cd frontend && npm run build

# Build production UI and run live real-world paper-testing at http://127.0.0.1:8000
# (fails fast if :8000 is already taken by another instance — stop that one first or set MSA_PORT)
live: build
	cd backend && MSA_FEED=live MSA_SIGMA_TARGET=$${MSA_SIGMA_TARGET:-0.10} MSA_BOOK_RISK_FRAC=$${MSA_BOOK_RISK_FRAC:-0.006} uv run python -m macrosentiment

serve: live

# Strategy profiles (MSA_STRATEGY_PROFILE; `make run` = balanced). Same live feed and base risk settings;
# the profile scales size/thresholds/stops/horizons (see README "Strategy profiles"). Uses :8000 and the
# default DB like `make run` — stop the balanced instance first, or set MSA_PORT + MSA_DB_PATH to run side by side.
run-active: build
	cd backend && MSA_FEED=live MSA_STRATEGY_PROFILE=active MSA_SIGMA_TARGET=$${MSA_SIGMA_TARGET:-0.10} MSA_BOOK_RISK_FRAC=$${MSA_BOOK_RISK_FRAC:-0.006} uv run python -m macrosentiment

run-patient: build
	cd backend && MSA_FEED=live MSA_STRATEGY_PROFILE=patient MSA_SIGMA_TARGET=$${MSA_SIGMA_TARGET:-0.10} MSA_BOOK_RISK_FRAC=$${MSA_BOOK_RISK_FRAC:-0.006} uv run python -m macrosentiment

# Build production UI and run offline synthetic 8-commodity simulation at http://127.0.0.1:8000
synthetic: build
	cd backend && MSA_FEED=synthetic uv run python -m macrosentiment

# ---- Offline backtest (deterministic seed-42 synthetic replay) ---------------------------------------
# Same engine/broker/breaker, replayed headless on 5-min synthetic bars (78 bars per session) beside
# the live engine: isolated port + DB + world DB per run. `backtest` replays the EXACT boosted live
# boot env (3x/3x, sigma 0.90, active profile, 90d warmup); `backtest-baseline` replays the legacy
# wrapper defaults (sigma 0.10, balanced 1.0/1.0). Identical MSA_SEED => both walk the SAME price
# paths, so any fill/PnL divergence is pure sizing config. MSA_BAR_INTERVAL_S=0.05 ~ 0.1 s/bar wall.
# Progress: `make backtest-status` (or `python3 scripts/backtest_report.py`). Stop: `make backtest-stop`.
backtest:
	@mkdir -p $(CURDIR)/data/backtest
	@cd backend && MSA_FEED=synthetic MSA_PORT=8001 MSA_WARMUP_DAYS=90 \
		MSA_DB_PATH=$(CURDIR)/data/backtest/boosted.sqlite3 \
		MSA_WORLD_DB_PATH=$(CURDIR)/data/backtest/world_boosted.sqlite3 \
		MSA_SIZE_MULT=3.0 MSA_RISK_MULT=3.0 MSA_SIGMA_TARGET=0.90 MSA_BOOK_RISK_FRAC=0.006 \
		MSA_STRATEGY_PROFILE=active MSA_BAR_INTERVAL_S=0.05 MSA_CONFLICTS=0 \
		nohup uv run --no-sync python -m macrosentiment \
		>> $(CURDIR)/data/backtest/boosted.log 2>&1 < /dev/null &
	@echo "backtest(BOOSTED) launching on :8001 -> data/backtest/boosted.log"

backtest-baseline:
	@mkdir -p $(CURDIR)/data/backtest
	@cd backend && MSA_FEED=synthetic MSA_PORT=8002 MSA_WARMUP_DAYS=90 \
		MSA_DB_PATH=$(CURDIR)/data/backtest/legacy.sqlite3 \
		MSA_WORLD_DB_PATH=$(CURDIR)/data/backtest/world_legacy.sqlite3 \
		MSA_SIGMA_TARGET=0.10 MSA_BOOK_RISK_FRAC=0.006 MSA_BAR_INTERVAL_S=0.05 MSA_CONFLICTS=0 \
		nohup uv run --no-sync python -m macrosentiment \
		>> $(CURDIR)/data/backtest/legacy.log 2>&1 < /dev/null &
	@echo "backtest(LEGACY baseline) launching on :8002 -> data/backtest/legacy.log"

backtest-status:
	@python3 scripts/backtest_report.py 8001 8002

backtest-stop:
	@for p in 8001 8002; do pid=`lsof -ti tcp:$$p 2>/dev/null`; \
		if [ -n "$$pid" ]; then kill $$pid && echo "stopped pid $$pid (port $$p)"; else echo "port $$p: not running"; fi; done

# True multi-year roll-adjusted stitched CME backtest + PIT CFTC COT / Cboe IV + OOS live promotion gate
backtest-stitched:
	cd backend && uv run python -m macrosentiment.backtest --years 5 --profile balanced --sweep-anxiety --write-gate

# >=5-fold purged walk-forward CV, ANXIETY decoupling ablation (research only), and 2x roll + negative-price stress suite
backtest-cv:
	cd backend && uv run python -m macrosentiment.backtest --years 5 --profile balanced --equity 250000 --whole-lots --walk-forward --folds 5 --purge-days 5

backtest-ablate-anxiety:
	cd backend && uv run python -m macrosentiment.backtest --years 5 --profile balanced --equity 250000 --whole-lots --ablate-anxiety

backtest-stress:
	cd backend && uv run python -m macrosentiment.backtest --years 5 --profile balanced --equity 250000 --whole-lots --stress-test

backtest-signal-suite:
	cd backend && uv run python -m macrosentiment.backtest --years 5 --profile balanced --equity 250000 --whole-lots --margin-model cme --folds 5 --purge-days 5 --signal-suite

# 20-session IBKR Paper shadow burn-in status, Session 1 pre-flight & independent audits
burnin-status:
	cd backend && uv run python -m macrosentiment.core.burnin status

burnin-preflight:
	python3 scripts/ibkr_burnin_preflight.py

independent-audit:
	backend/.venv/bin/python scripts/independent_audit.py

ibkr-smoke:
	backend/.venv/bin/python scripts/ibkr_paper_order_path_test.py

test:
	cd backend && uv run pytest -q
	cd frontend && npm run typecheck

lint:
	cd backend && uv run ruff check src tests

# ---- MSA-Sentinel (read-only supervisor; design v0.1 P0-P2) ------------------------------------------
# Separate process + own PID file (data/sentinel.pid), own store (data/sentinel.sqlite3), log sentinel_run.log.
# GET-only against :8000 and mode=ro on the engine DBs; never restarts or reconfigures the engine.
# HELIUS_API_KEY is stripped from Sentinel's environment (it never needs a secret).
sentinel:
	@cd backend && (env -u HELIUS_API_KEY nohup uv run --no-sync python -m macrosentiment.sentinel run \
		>> ../sentinel_run.log 2>&1 < /dev/null &)
	@sleep 5; cd backend && uv run --no-sync python -m macrosentiment.sentinel status

sentinel-once:
	cd backend && env -u HELIUS_API_KEY uv run --no-sync python -m macrosentiment.sentinel once

sentinel-stop:
	@if [ -f data/sentinel.pid ]; then kill -TERM $$(cat data/sentinel.pid) && echo "sentinel stopping (pid $$(cat data/sentinel.pid))"; else echo "sentinel not running"; fi

sentinel-status:
	@cd backend && uv run --no-sync python -m macrosentiment.sentinel status

sentinel-gate:
	@cd backend && uv run --no-sync python -m macrosentiment.sentinel gate

sentinel-rollback:
	@cd backend && uv run --no-sync python -m macrosentiment.sentinel rollback

# ---- Native iOS App (SwiftUI + Swift Charts, ios/) ---------------------------------------------------
IOS_SIM_DEVICE ?= iPhone 17 Pro

ios-build:
	xcodebuild -project ios/MacroSentimentIOS.xcodeproj -scheme MacroSentimentIOS \
		-destination "platform=iOS Simulator,name=$(IOS_SIM_DEVICE)" \
		-derivedDataPath ios/DerivedData build

ios-test:
	xcodebuild -project ios/MacroSentimentIOS.xcodeproj -scheme MacroSentimentIOS \
		-destination "platform=iOS Simulator,name=$(IOS_SIM_DEVICE)" \
		-derivedDataPath ios/DerivedData test

ios-sim: ios-build
	@SIM_UDID=$$(xcrun simctl list devices available -j | python3 -c 'import json,os,sys; t=os.environ.get("IOS_SIM_DEVICE","iPhone 17 Pro"); d=json.load(sys.stdin)["devices"]; print(next(x["udid"] for devs in d.values() for x in devs if x["name"]==t))'); \
	xcrun simctl boot "$$SIM_UDID" 2>/dev/null || true; \
	open -a Simulator; \
	xcrun simctl install "$$SIM_UDID" ios/DerivedData/Build/Products/Debug-iphonesimulator/MacroSentimentIOS.app; \
	xcrun simctl launch "$$SIM_UDID" ai.macrosentiment.ios

ios-open:
	open ios/MacroSentimentIOS.xcodeproj

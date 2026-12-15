.PHONY: run run-all35 dev-all35 run-pilot run-active run-patient install dev dev-synthetic backend frontend build serve live synthetic backtest backtest-stitched backtest-cv backtest-signal-suite backtest-ablate-anxiety backtest-ablate-trims backtest-calibrate-fear backtest-stress backtest-baseline backtest-status backtest-stop burnin-status burnin-preflight independent-audit ibkr-smoke ics-telemetry ics-summary test lint sentinel sentinel-stop sentinel-status sentinel-once ios-build ios-test ios-sim ios-open

# Plain `make` = `make run` = build the UI and start LIVE paper trading (real CME/CFTC/Cboe data + live
# news wires, CFR conflicts feeding the capped conflict channel). `make synthetic` = offline replay.
.DEFAULT_GOAL := run

run: live

install:
	cd backend && uv sync --python 3.11 --extra dev
	cd frontend && npm install

# Default backend CLI launches live real-world CME/CFTC/Cboe/RSS paper-testing (MSA_FEED=live)
# Universe defaults to Settings core8 (CORE_8_ROOTS); pass MSA_UNIVERSE=all35 (opt-in) to broaden.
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
# Universe defaults to core8; opt in with MSA_UNIVERSE=all35 (or cme31) explicitly if intended.
# (fails fast if :8000 is already taken by another instance — stop that one first or set MSA_PORT)
live: build
	cd backend && MSA_FEED=live MSA_SIGMA_TARGET=$${MSA_SIGMA_TARGET:-0.10} MSA_BOOK_RISK_FRAC=$${MSA_BOOK_RISK_FRAC:-0.006} uv run python -m macrosentiment

serve: live

# Explicit opt-in 35-market UI/paper preview (isolated DB so core8 state stays separate; unvalidated markets!)
run-all35: build
	cd backend && MSA_FEED=live MSA_UNIVERSE=all35 MSA_DB_PATH=$${MSA_DB_PATH:-../data/macrosentiment_v32_all35.sqlite3} MSA_SIGMA_TARGET=$${MSA_SIGMA_TARGET:-0.10} MSA_BOOK_RISK_FRAC=$${MSA_BOOK_RISK_FRAC:-0.006} uv run python -m macrosentiment

dev-all35:
	@trap 'kill 0' INT TERM; \
	(cd backend && MSA_FEED=live MSA_UNIVERSE=all35 MSA_DB_PATH=$${MSA_DB_PATH:-../data/macrosentiment_v32_all35.sqlite3} MSA_SIGMA_TARGET=$${MSA_SIGMA_TARGET:-0.10} MSA_BOOK_RISK_FRAC=$${MSA_BOOK_RISK_FRAC:-0.006} uv run python -m macrosentiment) & \
	(cd frontend && npm run dev) & \
	wait

# Concentrated whole-lot pilot (CL, GC, HG active; NG, SI, ZC, ZS, ZW watch-only; $250k whole-lot)
run-pilot: build
	cd backend && MSA_FEED=live MSA_STARTING_EQUITY=250000 MSA_FRACTIONAL=0 MSA_MARGIN_MODEL=cme MSA_PILOT_CONCENTRATED=1 MSA_SIGMA_TARGET=$${MSA_SIGMA_TARGET:-0.10} MSA_BOOK_RISK_FRAC=$${MSA_BOOK_RISK_FRAC:-0.006} uv run python -m macrosentiment

# Strategy profiles (MSA_STRATEGY_PROFILE; `make run` = balanced). Note: `active` is research-only
# (OOS -7.69% vs T-bills, Sharpe -0.50, 3,424 fills) and blocked from live capital.
run-active: build
	cd backend && MSA_FEED=live MSA_STRATEGY_PROFILE=active MSA_SIGMA_TARGET=$${MSA_SIGMA_TARGET:-0.10} MSA_BOOK_RISK_FRAC=$${MSA_BOOK_RISK_FRAC:-0.006} uv run python -m macrosentiment

run-patient: build
	cd backend && MSA_FEED=live MSA_STRATEGY_PROFILE=patient MSA_SIGMA_TARGET=$${MSA_SIGMA_TARGET:-0.10} MSA_BOOK_RISK_FRAC=$${MSA_BOOK_RISK_FRAC:-0.006} uv run python -m macrosentiment

# Build production UI and run offline synthetic 8-commodity simulation at http://127.0.0.1:8000
synthetic: build
	cd backend && MSA_FEED=synthetic uv run python -m macrosentiment

# ---- Offline backtest (deterministic seed-42 synthetic replay) ---------------------------------------
# Canonical 0.10 vol target (balanced vs patient); the legacy 0.90 / 3x boosted env was removed so
# utilisation is measured and fixed at source instead of compensated by an inflated vol target.
backtest:
	@mkdir -p $(CURDIR)/data/backtest
	@cd backend && MSA_FEED=synthetic MSA_PORT=8001 MSA_WARMUP_DAYS=90 \
		MSA_DB_PATH=$(CURDIR)/data/backtest/balanced.sqlite3 \
		MSA_WORLD_DB_PATH=$(CURDIR)/data/backtest/world_balanced.sqlite3 \
		MSA_SIGMA_TARGET=0.10 MSA_BOOK_RISK_FRAC=0.006 \
		MSA_STRATEGY_PROFILE=balanced MSA_BAR_INTERVAL_S=0.05 MSA_CONFLICTS=0 \
		nohup uv run --no-sync python -m macrosentiment \
		>> $(CURDIR)/data/backtest/balanced.log 2>&1 < /dev/null &
	@echo "backtest(BALANCED canonical 0.10) launching on :8001 -> data/backtest/balanced.log"

backtest-baseline:
	@mkdir -p $(CURDIR)/data/backtest
	@cd backend && MSA_FEED=synthetic MSA_PORT=8002 MSA_WARMUP_DAYS=90 \
		MSA_DB_PATH=$(CURDIR)/data/backtest/patient.sqlite3 \
		MSA_WORLD_DB_PATH=$(CURDIR)/data/backtest/world_patient.sqlite3 \
		MSA_STRATEGY_PROFILE=patient MSA_SIGMA_TARGET=0.10 MSA_BOOK_RISK_FRAC=0.006 MSA_BAR_INTERVAL_S=0.05 MSA_CONFLICTS=0 \
		nohup uv run --no-sync python -m macrosentiment \
		>> $(CURDIR)/data/backtest/patient.log 2>&1 < /dev/null &
	@echo "backtest(PATIENT canonical 0.10) launching on :8002 -> data/backtest/patient.log"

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

backtest-ablate-trims:
	cd backend && uv run python -m macrosentiment.backtest --years 5 --profile balanced --equity 250000 --whole-lots --ablate-trims

backtest-calibrate-fear:
	cd backend && uv run python -m macrosentiment.backtest --years 5 --profile balanced --equity 250000 --whole-lots --calibrate-fear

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

# ---- Passive CME ICS Spread Slippage Telemetry (0 orders, 0 trials) ----------------------------------
ics-telemetry:
	cd backend && uv run python ../scripts/collect_ics_telemetry.py --once

ics-summary:
	cd backend && uv run python ../scripts/collect_ics_telemetry.py --summary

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

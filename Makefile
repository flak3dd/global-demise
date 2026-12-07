.PHONY: run run-active run-patient install dev dev-synthetic backend frontend build serve live synthetic test lint sentinel sentinel-stop sentinel-status sentinel-once ios-build ios-test ios-sim ios-open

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

#!/bin/bash
# Weekly research screen for the Mac mini. Valuation v2 is on inside the
# Python runner only. Install with scripts/com.oasis.weekly-screen.plist.
set -euo pipefail

REPO="${TRADINGAGENTS_REPO:-$HOME/TradingAgents}"
cd "$REPO"
export PYTHONPATH="${REPO}${PYTHONPATH:+:$PYTHONPATH}"
exec python3 scripts/run_weekly_mac_mini.py "$@"

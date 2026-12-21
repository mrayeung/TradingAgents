# Weekly Mac mini screen

The research lane's Monday run. Valuation v2 stays **off** in the repo.
This runner turns it on for its own process only.

```bash
# Layout only. No screen, no LLM, no EODHD, no Alpha Vantage.
scripts/run_weekly_screen.sh --dry-run --tickers EME,INTU

# One or a few names. Still leaves the two vendor keys unset.
scripts/run_weekly_screen.sh --tickers EME,INTU

# Full universe. Same vendor-key policy.
scripts/run_weekly_screen.sh
```

`--enable-eodhd` and `--enable-alpha-vantage` keep a key that is already
in the environment. They do not read a key from the command line.

Artifacts, created if missing:

| Path | What |
|---|---|
| `~/tradingagents-results/screens/YYYY-MM-DD.md` | Screen report. DCF v2 and Non-DCF are separate sections. |
| `~/tradingagents-results/memos/YYYY-MM-DD/` | One Tier 2 packet per promoted name. Code only; the analyst LLMs are not called. |
| `~/tradingagents-results/summary.json` | Compact counts and paths. |
| `~/tradingagents-results/logs/YYYY-MM-DD.log` | One run log. |

`TRADINGAGENTS_REPO` overrides the checkout path. The default is
`$HOME/TradingAgents`.

## launchd

`scripts/com.oasis.weekly-screen.plist` runs the shell script on Monday
at 03:00 local time. The Mac mini should be on Pacific time. Copy it to
`~/Library/LaunchAgents/` and load it:

```bash
cp scripts/com.oasis.weekly-screen.plist ~/Library/LaunchAgents/
launchctl load ~/Library/LaunchAgents/com.oasis.weekly-screen.plist
```

Launchd stdout/stderr go to `/tmp/com.oasis.weekly-screen.*.log`. The
screen and the memos still go to `~/tradingagents-results/`.

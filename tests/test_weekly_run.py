"""Weekly Mac mini runner: dry-run path layout, no screen and no vendor keys."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from tradingagents.research.weekly_run import run_weekly, weekly_paths


@pytest.mark.unit
def test_dry_run_writes_the_results_layout(tmp_path, monkeypatch):
    monkeypatch.setenv("EODHD_API_KEY", "should-stay-in-the-parent")
    monkeypatch.setenv("ALPHA_VANTAGE_API_KEY", "should-stay-in-the-parent")
    monkeypatch.setenv("TRADINGAGENTS_VALUATION_V2", "off")
    summary = run_weekly(
        dry_run=True,
        tickers=["eme", "intu"],
        results_root=tmp_path,
        as_of="2026-12-21",
    )
    paths = weekly_paths(tmp_path, "2026-12-21")
    assert paths["screen"].is_file()
    assert paths["memos"].is_dir()
    assert paths["summary"].is_file()
    assert paths["log"].is_file()
    assert summary["dry_run"] is True
    assert summary["valuation_v2"] == "all"
    assert summary["eodhd_enabled"] is False
    assert summary["alpha_vantage_enabled"] is False
    assert summary["tickers"] == ["EME", "INTU"]
    assert summary["memos_written"] == 0
    report = paths["screen"].read_text(encoding="utf-8")
    assert "dry run" in report
    assert "EME, INTU" in report
    assert "EODHD_API_KEY: unset" in report
    stored = json.loads(paths["summary"].read_text(encoding="utf-8"))
    assert stored["screen"].endswith("screens/2026-12-21.md")
    assert stored["memos"].endswith("memos/2026-12-21")
    # The runner restores the parent environment. The repo default stays off.
    assert os.environ["EODHD_API_KEY"] == "should-stay-in-the-parent"
    assert os.environ["TRADINGAGENTS_VALUATION_V2"] == "off"


@pytest.mark.unit
def test_dry_run_cli(tmp_path):
    repo = Path(__file__).resolve().parents[1]
    env = os.environ.copy()
    env["PYTHONPATH"] = str(repo)
    env["EODHD_API_KEY"] = "parent-key"
    env["ALPHA_VANTAGE_API_KEY"] = "parent-key"
    completed = subprocess.run(
        [
            sys.executable,
            str(repo / "scripts" / "run_weekly_mac_mini.py"),
            "--dry-run",
            "--tickers",
            "SPGI",
            "--as-of",
            "2026-12-21",
            "--results-root",
            str(tmp_path),
        ],
        cwd=repo,
        env=env,
        check=False,
        capture_output=True,
        text=True,
    )
    assert completed.returncode == 0, completed.stderr
    summary = json.loads((tmp_path / "summary.json").read_text(encoding="utf-8"))
    assert summary["dry_run"] is True
    assert summary["tickers"] == ["SPGI"]
    assert summary["eodhd_enabled"] is False
    assert (tmp_path / "screens" / "2026-12-21.md").is_file()
    assert (tmp_path / "memos" / "2026-12-21").is_dir()
    assert "dry_run=True" in completed.stdout

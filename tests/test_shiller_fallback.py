#!/usr/bin/env python3
"""Regression tests for transient Shiller source failures."""

import datetime as dt
import importlib.util
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location(
    "update_snapshot", ROOT / ".github/scripts/update_snapshot.py"
)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


def test_cache_fallback_preserves_chart_history():
    snapshot = {
        "shiller": {
            "current": 38.21,
            "asOf": "2026-11-23",
            "status": "available",
            "source": "Multpl monthly table via Jina Reader",
            "history": [
                {"date": "2026-11-23", "value": 38.21},
                {"date": "2026-10-01", "value": 39.10},
            ],
        },
        "sourceStatus": {"shiller": "ok"},
    }

    restored = module.restore_shiller_from_history(
        snapshot, "2026-12-21", "live source unavailable"
    )

    assert restored is True
    shiller = snapshot["shiller"]
    assert shiller["current"] == 38.21
    assert shiller["asOf"] == "2026-11-23"
    assert shiller["status"] == "stale"
    assert shiller["history"]
    assert shiller["dailyHistory"] == []
    assert snapshot["sourceStatus"]["shiller"] == "snapshot-cache"
    assert shiller["freshness"]["ageDays"] == (
        dt.date(2026, 12, 21) - dt.date(2026, 11, 23)
    ).days


def test_no_cache_remains_fail_closed():
    snapshot = {"shiller": {"history": []}, "sourceStatus": {}}
    restored = module.restore_shiller_from_history(
        snapshot, "2026-12-21", "live source unavailable"
    )
    assert restored is False
    assert snapshot["shiller"]["status"] == "unavailable"
    assert snapshot["shiller"]["history"] == []
    assert snapshot["sourceStatus"]["shiller"] == "failed"


if __name__ == "__main__":
    test_cache_fallback_preserves_chart_history()
    test_no_cache_remains_fail_closed()
    print("PASS Shiller cache fallback and fail-closed tests")

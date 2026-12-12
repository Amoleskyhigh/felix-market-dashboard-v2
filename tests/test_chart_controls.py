#!/usr/bin/env python3
"""Static contract checks for shared chart controls."""

from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
CHARTS = (ROOT / "charts.js").read_text()
FORWARD = (ROOT / "forward-pe.js").read_text()


def main():
    assert "window.__getChartRangeBounds" in CHARTS
    assert "window.__setForwardPeRange?.(rangeBounds())" in CHARTS
    assert "window.__setForwardPeRange = function" in FORWARD
    assert "rangeScaleOptions(activeRange)" in FORWARD
    assert "chart.update('none')" in FORWARD
    print("PASS shared chart range contract includes Forward P/E")


if __name__ == "__main__":
    main()

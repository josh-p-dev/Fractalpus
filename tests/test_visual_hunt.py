"""Unit tests for static HTML defect detection."""

from __future__ import annotations

from fractalpus.cul.defect_ticket import detect_html_defects

REGRESSED_DASHBOARD_HTML = """<!DOCTYPE html>
<html>
<head><title>Dashboard Regression Fixture</title></head>
<body>
  <header><h1>Ops Dashboard</h1></header>
  <button style="color:#fff; background-color:#fff;">Save</button>
  <div style="overflow:hidden; width:20px;">Clipped badge</div>
  <input type="text">
  <img src="status.png">
  <a href="#">Broken link</a>
</body>
</html>
"""


def test_detect_html_defects_ranking() -> None:
    defects = detect_html_defects(REGRESSED_DASHBOARD_HTML)
    assert defects[0].severity == "P0"
    assert defects[0].category == "low_contrast"
    categories = {d.category for d in defects}
    assert {"low_contrast", "clipped_overflow", "missing_aria_label", "missing_alt", "broken_link"}.issubset(
        categories
    )


def test_css_style_block_hidden_control_detected() -> None:
    html = (
        "<html><head><style>#merge-radar-btn { display: none; }</style></head>"
        '<body><button id="merge-radar-btn">Merge Radar</button></body></html>'
    )
    defects = detect_html_defects(html)
    assert any(d.category == "hidden_control" and d.severity == "P0" for d in defects)

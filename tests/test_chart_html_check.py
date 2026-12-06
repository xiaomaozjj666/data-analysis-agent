"""Unit tests for the zero-dependency standalone chart HTML self-check gate."""

from __future__ import annotations

import json
import logging
from pathlib import Path
from unittest.mock import patch

import pandas as pd
import plotly.express as px
import pytest

from data_agent.render.output import _build_echarts_html
from data_agent.tools import build_tools
from data_agent.tools._charts.html_check import (
    DEFAULT_TITLE_MAX_WIDTH_EM,
    HTML_CHECK_RULE_COUNT,
    HTML_CHECK_RULE_GROUP_COUNTS,
    HTML_CHECK_RULE_GROUPS,
    HtmlCheckFinding,
    check_chart_html,
    estimate_visual_width_em,
    should_block_chart,
)
from data_agent.tools._plotly_render import _PLOTLY_DARK_MODE_SCRIPT, _render_plotly_html
from data_agent.workspace import DataWorkspace


def _minimal_valid_html(
    *,
    title: str = "月度销售额趋势",
    head_extra: str = "",
    body_content: str = '<div id="chart" role="img" aria-label="月度销售额趋势"></div>',
) -> str:
    return (
        "<!doctype html>"
        '<html lang="zh-CN">'
        f"<head><meta charset=\"utf-8\"><title>{title}</title>{head_extra}</head>"
        f"<body>{body_content}</body>"
        "</html>"
    )


def test_rule_catalog_counts_stay_in_sync() -> None:
    all_rules = [rule for rules in HTML_CHECK_RULE_GROUPS.values() for rule in rules]
    assert len(all_rules) == len(set(all_rules)), "Duplicate rule_id in HTML_CHECK_RULE_GROUPS"
    assert sum(HTML_CHECK_RULE_GROUP_COUNTS.values()) == HTML_CHECK_RULE_COUNT
    assert HTML_CHECK_RULE_COUNT == len(all_rules)
    assert set(HTML_CHECK_RULE_GROUP_COUNTS) == {
        "document",
        "offline_safety",
        "accessibility",
        "typography",
    }


def test_clean_plotly_html_has_zero_findings() -> None:
    fig = px.bar(x=["华东", "华南", "华北"], y=[120, 180, 95], title="各区域销售额对比")
    div = fig.to_html(full_html=False, include_plotlyjs=False)
    html = _render_plotly_html(
        title="各区域销售额对比",
        script_src="plotly.min.js",
        div=div,
        interpretation_block='<div class="plotly-interpretation">华南最高。</div>',
        dark_script=_PLOTLY_DARK_MODE_SCRIPT,
    )
    findings = check_chart_html(html)
    assert findings == []
    assert should_block_chart(findings) is False
    assert should_block_chart(findings, strict_all=True) is False


def test_clean_echarts_html_has_zero_findings() -> None:
    option = {
        "title": {
            "left": 16,
            "top": 16,
            "textStyle": {"color": "#1a1d29", "fontSize": 18},
            "text": "产品销售对比",
        },
        "xAxis": [{"type": "category", "data": ["音箱", "键盘"]}],
        "yAxis": [{"type": "value"}],
        "series": [{"type": "bar", "data": [100, 200]}],
    }
    html = _build_echarts_html(
        title="产品销售对比",
        option=option,
        script_src="echarts.min.js",
        interpretation="键盘销售额高于音箱。",
    )
    findings = check_chart_html(html)
    assert findings == []


@pytest.mark.parametrize("raw", ["", "   \n\t  "])
def test_empty_html_triggers_doc_empty(raw: str) -> None:
    findings = check_chart_html(raw)
    assert [f.rule_id for f in findings] == ["doc-empty"]
    assert findings[0].severity == "error"
    assert findings[0].fix.startswith("Fix:")
    assert should_block_chart(findings) is True


def test_truncated_html_missing_body_and_html_closers() -> None:
    truncated = '<!doctype html><html><head><title>Chart</title></head><body><div id="chart">'
    findings = check_chart_html(truncated)
    rules = {f.rule_id: f for f in findings}
    assert "doc-truncated" in rules
    assert "</body>" in rules["doc-truncated"].message
    assert "</html>" in rules["doc-truncated"].message
    assert rules["doc-truncated"].severity == "error"
    assert should_block_chart(findings) is True


def test_mojibake_replacement_char_detected() -> None:
    html = _minimal_valid_html(title="销售\ufffd趋势")
    findings = check_chart_html(html)
    rules = {f.rule_id: f for f in findings}
    assert "doc-mojibake" in rules
    assert rules["doc-mojibake"].severity == "error"
    assert "1 Unicode replacement" in rules["doc-mojibake"].message
    assert should_block_chart(findings) is True


def test_remote_assets_detected_and_allowlist_works() -> None:
    html = _minimal_valid_html(
        head_extra=(
            '<script src="https://cdn.jsdelivr.net/npm/echarts/dist/echarts.min.js"></script>'
            '<script src="//evil.example/tracker.js"></script>'
            '<script src="https://evil.example/tracker.js"></script>'
            '<script src="https://evil.example/tracker.js"></script>'
            '<link rel="stylesheet" href="https://fonts.googleapis.com/css2?family=Inter">'
            '<link rel="stylesheet" href="local.css">'
            "<style>"
            "@import url('https://cdn.evil.example/theme.css');"
            "body { background-image: url(//assets.evil.example/bg.png); }"
            "div { background-image: url(data:image/png;base64,AAAA); }"
            "</style>"
        ),
        body_content=(
            '<div id="chart" style="background: url(http://inline.evil.example/x.png)"></div>'
            '<a href="https://docs.example.com/help">Help</a>'
        ),
    )

    strict_findings = check_chart_html(html)
    strict_ids = [f.rule_id for f in strict_findings]
    assert strict_ids.count("offline-remote-src") == 3
    assert strict_ids.count("offline-remote-link") == 1
    assert strict_ids.count("offline-remote-css") == 3
    assert all(f.severity == "error" for f in strict_findings)

    # Whitelisting specific hosts (including subdomain matching) clears only those hosts.
    partially_allowed = check_chart_html(
        html,
        allow_external_hosts=("cdn.jsdelivr.net", "evil.example", "fonts.googleapis.com"),
    )
    assert partially_allowed == []


def test_svg_xmlns_and_inline_js_strings_do_not_false_positive() -> None:
    js_payload = (
        '<script>'
        'var fakeImg = \'<img src="https://evil.example/pixel.gif" onerror="alert(1)">\';'
        'var fakeCss = "@import url(https://evil.example/x.css);";'
        'var svgNs = "http://www.w3.org/2000/svg";'
        'window.onload = function() {};'
        "</script>"
    )
    html = _minimal_valid_html(
        body_content=(
            '<div id="chart">'
            '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24">'
            '<circle cx="12" cy="12" r="8"/>'
            "</svg>"
            "</div>"
            + js_payload
        )
    )
    assert check_chart_html(html) == []


def test_inline_event_handlers_flagged_outside_chart_containers() -> None:
    html = _minimal_valid_html(
        body_content=(
            '<div id="chart" onload="initChart()"></div>'
            '<img src="local.png" onerror="alert(1)">'
            '<svg onload="alert(2)"></svg>'
            '<button onclick="bad()">x</button>'
            '<div id="chart-2" onerror="alert(3)"></div>'
        )
    )
    findings = check_chart_html(html)
    handler_findings = [f for f in findings if f.rule_id == "offline-inline-handler"]
    assert len(handler_findings) == 4
    joined = " | ".join(f.message for f in handler_findings)
    assert "onerror=" in joined and "<img>" in joined
    assert "onload=" in joined and "<svg>" in joined
    assert "onclick=" in joined and "<button>" in joined
    assert "<div>" in joined
    assert should_block_chart(findings) is True


def test_accessibility_rules_detect_missing_title_and_container() -> None:
    # A theme toggle button with an icon <svg> must NOT satisfy chart container check.
    html = (
        "<!doctype html><html><head><title>   </title></head>"
        '<body><button aria-label="切换主题"><svg><path d="M0 0"/></svg></button>'
        "<div>Plain text only</div></body></html>"
    )
    findings = check_chart_html(html)
    ids = {f.rule_id for f in findings}
    assert ids == {"a11y-missing-title", "a11y-missing-container"}
    assert all(f.severity == "warning" for f in findings)
    assert should_block_chart(findings, strict_errors=True, strict_all=False) is False
    assert should_block_chart(findings, strict_errors=True, strict_all=True) is True

    # role="img", container aria-label, <canvas>, and non-button <svg> all pass.
    for body in (
        '<div role="img">chart</div>',
        '<section aria-label="Sales trend"></section>',
        "<canvas></canvas>",
        '<svg xmlns="http://www.w3.org/2000/svg"></svg>',
    ):
        assert check_chart_html(_minimal_valid_html(body_content=body)) == []


def test_cjk_visual_width_budget_and_script_title_extraction() -> None:
    # Exact width metrics: 1.0 em per CJK/Fullwidth, 0.60 em per Latin/narrow.
    assert estimate_visual_width_em("销售趋势") == 4.0
    assert estimate_visual_width_em("Sales") == 3.0
    assert estimate_visual_width_em("销售Sales") == 5.0
    assert estimate_visual_width_em("ＡＢ") == 2.0  # Fullwidth forms

    # Within default 38em budget: 30 CJK chars (30em) and 60 ASCII chars (36em).
    assert check_chart_html(_minimal_valid_html(title="销" * 30)) == []
    assert check_chart_html(_minimal_valid_html(title="A" * 60)) == []

    # Exceeds default 38em budget: 40 CJK chars (40em) and 65 ASCII chars (39em).
    cjk_findings = check_chart_html(_minimal_valid_html(title="华东地区年度销售总额与利润率对比分析" * 3))
    assert [f.rule_id for f in cjk_findings] == ["title-width-budget"]
    assert cjk_findings[0].severity == "warning"
    assert "Fix:" in cjk_findings[0].fix
    assert f"{DEFAULT_TITLE_MAX_WIDTH_EM:.1f}em" in cjk_findings[0].message

    latin_findings = check_chart_html(_minimal_valid_html(title="A" * 65))
    assert [f.rule_id for f in latin_findings] == ["title-width-budget"]

    # Extracts titles from <h1>, Plotly JSON (with nested font + <br><sup> note),
    # and ECharts array titles, while skipping oversized (>250KB) inline library scripts.
    long_cjk = "全渠道季度营收同比增速与客户留存率综合趋势分析总览报告扩展版超长主标题补充说明文字"
    assert estimate_visual_width_em(long_cjk) > DEFAULT_TITLE_MAX_WIDTH_EM
    html_with_script_titles = _minimal_valid_html(
        title="短标题 &amp; &#65;",
        body_content=(
            f"<h1>{long_cjk}</h1>"
            '<div id="chart"></div>'
            '<script>var big = "' + ("x" * 260_000) + '"; var ignore = {"title":{"text":"' + ("长" * 50) + '"}};</script>'
            '<script>Plotly.newPlot("p", [], {"title": {"font": {"size": 18}, "text": "短主标题<br><sup>'
            + ("附注" * 30)
            + '</sup>"}});</script>'
            '<script>var option = {"title": [{"left": 16, "text": "\\u9500\\u552e'
            + ("\\u8d8b\\u52bf" * 22)
            + '"}]};</script>'
        ),
    )
    findings = check_chart_html(html_with_script_titles)
    width_findings = [f for f in findings if f.rule_id == "title-width-budget"]
    # <h1> long_cjk + ECharts escaped long title = 2 findings (Plotly <br><sup> note and >250KB bundle ignored).
    assert len(width_findings) == 2


def test_html_check_edge_branches_and_deduplication() -> None:
    # Covers: empty attributes, duplicate handlers/CSS URLs, duplicate titles across
    # <title> and <script>, non-object title value, escaped quotes & nested braces in script.
    repeated_long = "长" * 40
    html = (
        "<!doctype html><html><head>"
        f"<title>{repeated_long}</title>"
        '<link rel="stylesheet" href="">'
        "<style>"
        "@import url('https://dup.example/a.css');"
        "body{background:url('https://dup.example/a.css');}"
        "</style>"
        "</head><body>"
        '<div id="chart" role="img"></div>'
        '<img src="" onerror="a()" /><img src="" onerror="b()" />'
        '<script>'
        'var a = {"title": "not-an-object"};'
        'var b = {"title": {"nested": {"k": "v"}, "empty": true}};'
        'var c = {"title": {"text": "quoted \\"value\\" ok"}};'
        f'var d = {{"title": {{"text": "{repeated_long}"}}}};'
        'var e = {"title": {"text": "bad\\xescape"}};'
        'var f = {"title": {"unterminated": "x"'
        "</script>"
        "</body></html>"
    )
    findings = check_chart_html(html)
    ids = [f.rule_id for f in findings]
    # Deduplicated: 1 CSS finding, 1 img+onerror finding, 1 title-width-budget finding.
    assert ids.count("offline-remote-css") == 1
    assert ids.count("offline-inline-handler") == 1
    assert ids.count("title-width-budget") == 1


def test_should_block_chart_policy_matrix() -> None:
    warn = HtmlCheckFinding("a11y-missing-title", "warning", "msg", "Fix: x")
    err = HtmlCheckFinding("doc-truncated", "error", "msg", "Fix: y")

    assert should_block_chart([], strict_errors=True, strict_all=True) is False
    assert should_block_chart([warn], strict_errors=True, strict_all=False) is False
    assert should_block_chart([warn], strict_errors=False, strict_all=False) is False
    assert should_block_chart([warn], strict_errors=False, strict_all=True) is True
    assert should_block_chart([err], strict_errors=True, strict_all=False) is True
    assert should_block_chart([err], strict_errors=False, strict_all=False) is False
    assert should_block_chart([err], strict_errors=False, strict_all=True) is True


def test_chart_delivery_wiring_is_non_breaking_for_plotly_and_echarts(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    df = pd.DataFrame({"region": ["华东", "华南", "华北"], "sales": [100, 220, 150]})
    ws = DataWorkspace(tmp_path / "runs", session_id="html_gate_wire")
    ws.save_upload("sales.csv", b"region,sales\nA,1\n")
    ws._df = df
    ws._profile_cache.clear()

    plotly_bundle = ws.artifacts_dir / "plotly.min.js"
    plotly_bundle.write_text("/* mock plotly */", encoding="utf-8")
    echarts_bundle = ws.artifacts_dir / "echarts.min.js"
    echarts_bundle.write_text("/* mock echarts */", encoding="utf-8")

    tools = {t.name: t for t in build_tools(ws)}

    with (
        patch.object(DataWorkspace, "ensure_plotly_bundle", return_value=plotly_bundle),
        patch.object(DataWorkspace, "ensure_echarts_bundle", return_value=echarts_bundle),
    ):
        plotly_res = json.loads(
            tools["create_visualization"].invoke(
                {
                    "chart_type": "bar",
                    "x": "region",
                    "y": "sales",
                    "title": "区域销售对比",
                    "chart_engine": "plotly",
                }
            )
        )
        assert plotly_res["status"] == "ok"
        assert "html_check_warnings" not in plotly_res

        echarts_res = json.loads(
            tools["create_visualization"].invoke(
                {
                    "chart_type": "bar",
                    "x": "region",
                    "y": "sales",
                    "title": "区域销售对比",
                    "chart_engine": "echarts",
                }
            )
        )
        assert echarts_res["status"] == "ok"
        assert "html_check_warnings" not in echarts_res

    # Non-breaking warning path: when inline Plotly fallback runs (write_html omits <title>),
    # generation still succeeds and attaches non-blocking html_check_warnings + warning log.
    with (
        patch.object(DataWorkspace, "ensure_plotly_bundle", return_value=None),
        caplog.at_level(logging.WARNING),
    ):
        fallback_res = json.loads(
            tools["create_visualization"].invoke(
                {
                    "chart_type": "bar",
                    "x": "region",
                    "y": "sales",
                    "title": "区域销售对比",
                    "chart_engine": "plotly",
                }
            )
        )
        assert fallback_res["status"] == "ok"
        assert Path(fallback_res["html"]).is_file()
        assert any(
            w["rule_id"] == "a11y-missing-title"
            for w in fallback_res.get("html_check_warnings", [])
        )
        assert "Chart HTML self-check flagged" in caplog.text

    # Non-breaking warning path for ECharts when an unexpected warning finding is returned.
    fake_finding = HtmlCheckFinding(
        rule_id="title-width-budget",
        severity="warning",
        message="Title too wide",
        fix="Fix: shorten title",
    )
    with (
        patch.object(DataWorkspace, "ensure_echarts_bundle", return_value=None),
        patch("data_agent.tools._charts.html_check.check_chart_html", return_value=[fake_finding]),
        caplog.at_level(logging.WARNING),
    ):
        echarts_warn_res = json.loads(
            tools["create_visualization"].invoke(
                {
                    "chart_type": "bar",
                    "x": "region",
                    "y": "sales",
                    "title": "区域销售对比",
                    "chart_engine": "echarts",
                }
            )
        )
        assert echarts_warn_res["status"] == "ok"
        assert echarts_warn_res["html_check_warnings"][0]["rule_id"] == "title-width-budget"
        assert "ECharts HTML self-check flagged" in caplog.text


def test_inlined_library_script_ufffd_does_not_false_positive_mojibake() -> None:
    """Oversized inlined JS bundles (like plotly.min.js) may contain U+FFFD regexes."""
    big_lib = "var _pad='" + ("x" * 260_000) + "';var _re=/\ufffd/g;"
    html = _minimal_valid_html(
        title="离线地理气泡图",
        head_extra=f"<script>{big_lib}</script>",
    )
    findings = check_chart_html(html)
    assert findings == []
    assert should_block_chart(findings) is False

    # Genuine mojibake outside the library bundle must still be flagged.
    bad_html = _minimal_valid_html(
        title="离线\ufffd气泡图",
        head_extra=f"<script>{big_lib}</script>",
    )
    bad_findings = check_chart_html(bad_html)
    assert [f.rule_id for f in bad_findings] == ["doc-mojibake"]
    assert should_block_chart(bad_findings) is True


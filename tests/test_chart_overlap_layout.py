"""图表文字防重叠的版式契约（标题 / 图例 / 工具箱 / 注记 / 轴名）。

真实浏览器包围盒检测（Playwright，1000×640 与 600×420 两档视口）定位到的
根因逐条钉住：

- ECharts 换肤脚本给**不存在**的 legend/toolbox 传配置，会凭空创建默认图例，
  在顶部正中压住标题（热力图 / 旭日图 / 直方图都中招）；
- ECharts 长标题不避让右上角工具箱 → 模板按容器宽度截断；
- 旭日图 radius 90%、矩形树图默认铺满，外环/色块盖住标题块；
- 旋转类目标签的竖向投影超过固定 nameGap=32，轴名压在标签上；
- 折线大头针直接打印浮点长尾（1244.43786621093），溢出到轴名；
- ECharts 散点「趋势 r=…」与「y 均值」标签同在线右端上方叠成一团；
- Plotly 标题 y=auto 与 modebar 同一水平带；图例 / 「主体尺度」按钮按绘图区
  比例定位，预览尺寸一变就漂移撞上轴标题 / modebar；散点均值注记画在点云内；
- Plotly GL 刷新脚本在纯 3D 图上读 ``_fullLayout.xaxis.range`` 抛 TypeError。
"""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pandas as pd
import plotly.io as pio

from data_agent.echarts_constants import _ECHARTS_DARK_MODE_SCRIPT, _ECHARTS_HTML_TEMPLATE
from data_agent.render.output import _build_echarts_html
from data_agent.render.primitives import _rotated_axis_name_gap, _rotated_label_style
from data_agent.render.series_cartesian import _echarts_bar, _echarts_line
from data_agent.render.series_distribution import _echarts_histogram, _echarts_pie
from data_agent.render.series_hierarchy import _echarts_sunburst
from data_agent.render.series_scatter import _echarts_scatter
from data_agent.tools import build_tools
from data_agent.tools._plotly_render import _PLOTLY_GL_REFRESH_SCRIPT
from data_agent.workspace import DataWorkspace


def _visualize(tmp_path: Path, frame: pd.DataFrame, session: str):
    source = tmp_path / f"{session}.csv"
    frame.to_csv(source, index=False, encoding="utf-8")
    workspace = DataWorkspace(tmp_path / "runs", session_id=session)
    workspace.load(source, copy_into_workspace=True)
    return {tool.name: tool for tool in build_tools(workspace)}["create_visualization"]


def _plotly_layout(result: dict) -> object:
    return pio.from_json(Path(result["plotly_json"]).read_text(encoding="utf-8")).layout


# ---------------------------------------------------------------- ECharts ---


def test_theme_script_never_creates_missing_legend_toolbox_or_title():
    script = _ECHARTS_DARK_MODE_SCRIPT
    assert "if (!(cur.legend && cur.legend.length)) delete update.legend;" in script
    assert "if (!(cur.toolbox && cur.toolbox.length)) delete update.toolbox;" in script
    assert "if (!(cur.title && cur.title.length)) delete update.title;" in script
    # 守卫必须在 setOption 之前生效
    assert script.index("delete update.legend") < script.index("chart.setOption(update)")


def test_template_truncates_title_before_toolbox_and_refits_on_resize():
    html = _build_echarts_html(
        title="t",
        option={"title": {"text": "很长很长的标题" * 6, "left": 16}, "series": []},
        script_src="echarts.min.js",
        interpretation="",
    )
    assert "var _fitTitle = function ()" in html
    assert "overflow: 'truncate'" in html
    assert "chart.resize(); _fitTitle();" in html
    # 模板是 str.format 模板：花括号必须全部正确转义
    assert "{{" not in html and "}}" not in html
    assert "_fitTitle" in _ECHARTS_HTML_TEMPLATE


def test_sunburst_and_treemap_leave_room_for_title_block():
    df = pd.DataFrame({"a": ["x", "x", "y"], "b": ["p", "q", "p"], "v": [1, 2, 3]})
    sunburst = _echarts_sunburst(df, path_columns=["a", "b"], values="v", title="t")["series"][0]
    outer = float(sunburst["radius"][1].rstrip("%"))
    center_y = float(sunburst["center"][1].rstrip("%"))
    # 外环顶端 = 圆心 - 外径/2（占高度百分比）必须留出标题块（≥ 20%）
    assert center_y - outer / 2 >= 20
    treemap = _echarts_sunburst(
        df, path_columns=["a", "b"], values="v", title="t", is_treemap=True
    )["series"][0]
    assert treemap["top"] >= 80 and treemap["bottom"] >= 36


def test_pie_ring_sits_below_title():
    df = pd.DataFrame({"k": ["a", "b", "c"], "v": [1, 2, 3]})
    series = _echarts_pie(df, x="k", values="v", y=None, title="t")["series"][0]
    outer = float(series["radius"][1].rstrip("%"))
    center_y = float(series["center"][1].rstrip("%"))
    assert center_y - outer / 2 >= 25


def test_rotated_category_labels_push_axis_name_below_them():
    labels = [f"{i * 61.6:.1f}-{(i + 1) * 61.6:.1f}" for i in range(15)]
    assert _rotated_axis_name_gap(labels, 0) == 32
    gap = _rotated_axis_name_gap(labels, 35)
    assert gap > 60
    # 截断上限让极长类目的投影有界
    assert _rotated_axis_name_gap(["很长" * 40], 30) <= 96
    assert _rotated_label_style(30) == {"width": 96, "overflow": "truncate"}
    assert _rotated_label_style(0) == {}

    hist = _echarts_histogram(
        pd.DataFrame({"v": np.linspace(0, 1000, 200)}), x="v", color=None, bins=15, title="t"
    )
    axis = hist["xAxis"][0]
    assert axis["nameGap"] > 60 and axis["axisLabel"]["overflow"] == "truncate"

    many = pd.DataFrame({"cat": [f"类目{i}" for i in range(12)], "v": range(12)})
    bar_axis = _echarts_bar(many, x="cat", y="v", color=None, aggregation="none", title="t")[
        "xAxis"
    ][0]
    assert bar_axis["axisLabel"]["rotate"] == 30 and bar_axis["nameGap"] > 32


def test_line_pin_labels_are_formatted_not_raw_floats():
    df = pd.DataFrame({"k": list("abcdef"), "v": [1244.43786621093, 1200.1, 1180.5, 1177.04, 1190, 1230]})
    option = _echarts_line(df, x="k", y="v", color=None, aggregation="mean", title="t")
    code = option["series"][0]["markPoint"]["label"]["formatter"].code
    assert "Math.round(v)" in code and "toFixed(2)" in code
    assert ":v;}" not in code


def test_scatter_trend_and_mean_labels_sit_on_opposite_sides():
    rng = np.random.default_rng(3)
    df = pd.DataFrame({"x": rng.normal(0, 1, 300), "y": rng.normal(0, 1, 300)})
    option = _echarts_scatter(df, x="x", y="y", color=None, size=None, title="t")
    marks = option["series"][0]["markLine"]["data"]
    positions = {}
    for item in marks:
        if isinstance(item, list):
            positions["trend"] = item[0]["label"]["position"]
        elif "yAxis" in item:
            positions["mean_y"] = item["label"]["position"]
    assert positions == {"trend": "insideEndTop", "mean_y": "insideEndBottom"}


# ----------------------------------------------------------------- Plotly ---


def test_plotly_title_clears_modebar_and_legend_is_container_anchored(tmp_path):
    frame = pd.DataFrame(
        {"region": list("ABCDAB"), "channel": list("xyxyxy"), "v": [1, 2, 3, 4, 5, 6]}
    )
    viz = _visualize(tmp_path, frame, "overlap_bar")
    result = json.loads(
        viz.invoke({"chart_type": "bar", "x": "region", "y": "v", "color": "channel", "aggregation": "sum"})
    )
    layout = _plotly_layout(result)
    assert layout.title.yref == "container" and layout.title.yanchor == "top"
    assert layout.title.pad.t >= 30
    assert layout.margin.t >= layout.title.pad.t + 40
    assert layout.legend.yref == "container" and layout.legend.yanchor == "bottom"
    assert layout.legend.orientation == "h"


def test_plotly_scale_buttons_hug_plot_top_instead_of_floating(tmp_path):
    frame = pd.DataFrame({"p": list("ABCDEF"), "r": [900, 1200, 1700, 2100, 3600, 2_990_001]})
    viz = _visualize(tmp_path, frame, "overlap_robust")
    result = json.loads(viz.invoke({"chart_type": "bar", "x": "p", "y": "r", "aggregation": "sum"}))
    layout = _plotly_layout(result)
    menu = layout.updatemenus[0]
    assert result["scale_mode"] == "robust"
    assert menu.y == 1 and menu.yanchor == "bottom"
    assert layout.margin.t >= 110


def test_plotly_scatter_mean_labels_live_outside_the_point_cloud(tmp_path):
    rng = np.random.default_rng(5)
    frame = pd.DataFrame({"a": rng.normal(0, 1, 200), "b": rng.normal(0, 1, 200)})
    viz = _visualize(tmp_path, frame, "overlap_scatter")
    result = json.loads(viz.invoke({"chart_type": "scatter", "x": "a", "y": "b"}))
    layout = _plotly_layout(result)
    notes = {a.text.split(" ")[0] + " 均值": a for a in layout.annotations if "均值" in (a.text or "")}
    y_mean, x_mean = notes["y 均值"], notes["x 均值"]
    assert y_mean.x == 1 and y_mean.xanchor == "left"  # 右侧边距
    assert x_mean.y == 1 and x_mean.yanchor == "bottom"  # 绘图区顶边之上
    assert layout.margin.r >= 100


def test_gl_refresh_script_guards_pure_3d_figures():
    script = _PLOTLY_GL_REFRESH_SCRIPT
    assert "function axes2d(gd)" in script
    # recordRanges / zoomLevel 都先经 axes2d 守卫，纯 3D 图不再读 undefined.range
    assert "fullRanges = { x: fl.xaxis.range, y: fl.yaxis.range };" in script
    assert "if (!axes2d(gd)) return 1;" in script
    assert "fullRanges = { x: gd._fullLayout.xaxis.range" not in script


def test_short_viewport_min_height_and_legacy_legend_anchor():
    from data_agent.demo_artifacts import _figure
    from data_agent.routers._artifacts.inject import (
        _LEGEND_ANCHOR_FIX_SCRIPT,
        _MODEBAR_I18N_SCRIPT,
    )
    from data_agent.tools._plotly_render import _render_plotly_html

    plotly_html = _render_plotly_html(title="t", script_src="plotly.min.js", div="<div/>")
    assert "min-height:240px" in plotly_html and "min-height:440px" not in plotly_html
    assert "html[data-theme='dark'],html[data-theme='dark'] body{background:#141417}" in plotly_html
    assert "min-height: 240px" in _ECHARTS_HTML_TEMPLATE
    assert "gd._fullLayout.showlegend !== false" in _LEGEND_ANCHOR_FIX_SCRIPT
    assert "'legend.yref': 'container'" in _LEGEND_ANCHOR_FIX_SCRIPT
    assert "'legend.yanchor': 'bottom'" in _LEGEND_ANCHOR_FIX_SCRIPT
    assert "if (localize()) obs.disconnect();" in _MODEBAR_I18N_SCRIPT

    demo_fig = _figure(
        {
            "type": "multiline",
            "title": "趋势对比",
            "labels": ["1月", "2月"],
            "series": [{"name": "A", "values": [1, 2]}, {"name": "B", "values": [2, 3]}],
        }
    )
    assert demo_fig.layout.legend.orientation == "h"
    assert demo_fig.layout.legend.yref == "container"
    assert demo_fig.layout.margin.b >= 90


def test_dark_mode_scripts_cover_geo_polar_calendar_gauge_and_sankey():
    from data_agent.tools._plotly_render import _PLOTLY_DARK_MODE_SCRIPT

    assert "geo[0-9]*" in _PLOTLY_DARK_MODE_SCRIPT
    assert "polar[0-9]*" in _PLOTLY_DARK_MODE_SCRIPT
    assert ".bgcolor" in _PLOTLY_DARK_MODE_SCRIPT

    assert "cur.calendar" in _ECHARTS_DARK_MODE_SCRIPT
    assert "s.type === 'gauge'" in _ECHARTS_DARK_MODE_SCRIPT
    assert "s.type === 'sankey'" in _ECHARTS_DARK_MODE_SCRIPT
    assert "cur.angleAxis" in _ECHARTS_DARK_MODE_SCRIPT


def test_gl_refresh_script_excludes_3d_from_restyle_and_optimizes_3d_drag():
    """gl-refresh-fix v2 严禁对 3D 场景调用 restyle/react，并抑制拖拽期 readPixels 停顿。"""
    script = _PLOTLY_GL_REFRESH_SCRIPT
    assert "/*gl-refresh-fix-v2*/" in script
    assert "/gl$|3d$/i" not in script
    assert "function has2dGl(gd)" in script
    assert "function has3dScene(gd)" in script
    assert "if (!gd || !window.Plotly || !has2dGl(gd)) return;" in script
    assert "if (!gd || !window.Plotly || reacting || !has2dGl(gd)) return;" in script
    assert "function enhance3dDrag(gd)" in script
    assert "gl.readPixels = function ()" in script
    assert "currentFbo !== null" in script
    assert "cam.rotateSpeed = 1.65" in script
    assert "cam.delay = 6" in script


def test_plotly_dark_mode_and_template_align_tokens_and_guard_relayout():
    """Plotly 暗色脚本须带幂等主题守卫（保留 scene.camera）并对齐 tokens.css 表面色。"""
    from data_agent.tools._plotly_render import _PLOTLY_DARK_MODE_SCRIPT, _render_plotly_html

    assert "__appliedTheme" in _PLOTLY_DARK_MODE_SCRIPT
    assert "update['scene.camera'] = cam;" in _PLOTLY_DARK_MODE_SCRIPT
    assert "#ffffff" in _PLOTLY_DARK_MODE_SCRIPT
    assert "#141417" in _PLOTLY_DARK_MODE_SCRIPT
    assert "#fbfaf5" not in _PLOTLY_DARK_MODE_SCRIPT
    assert "#1c2433" not in _PLOTLY_DARK_MODE_SCRIPT

    html = _render_plotly_html(title="t", script_src="plotly.min.js", div="<div/>")
    assert "background:#ffffff" in html
    assert "background:#141417" in html
    assert "#fbfaf5" not in html
    assert "#1c2433" not in html


def test_plotly_scatter_3d_uses_refined_surface_orbit_uirevision_and_scale(tmp_path):
    """后端生成的 Plotly 3D 散点使用纯粹白底、orbit 拖拽、uirevision 与克制连续色标。"""
    from data_agent.tools._plotly_render import _CONTINUOUS_SCALE_3D

    rng = np.random.default_rng(11)
    frame = pd.DataFrame({
        "temp": rng.normal(180, 10, 60),
        "pressure": rng.normal(5, 0.5, 60),
        "yield": rng.normal(92, 3, 60),
        "score": rng.uniform(0, 100, 60),
    })
    viz = _visualize(tmp_path, frame, "plotly_3d_refined")
    result = json.loads(
        viz.invoke({
            "chart_type": "scatter_3d",
            "x": "temp",
            "y": "pressure",
            "z": "yield",
            "color": "score",
        })
    )
    layout = _plotly_layout(result)
    assert layout.paper_bgcolor == "#ffffff"
    assert layout.plot_bgcolor == "#ffffff"
    assert layout.uirevision == "keep"
    assert layout.scene.dragmode == "orbit"
    assert layout.scene.bgcolor == "#ffffff"
    assert layout.scene.xaxis.backgroundcolor == "#f4f4f5"
    expected_colors = [c for _, c in _CONTINUOUS_SCALE_3D]
    actual_colors = [c for _, c in layout.coloraxis.colorscale]
    assert actual_colors == expected_colors




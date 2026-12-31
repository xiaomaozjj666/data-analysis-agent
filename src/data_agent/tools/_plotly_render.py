"""Plotly 渲染辅助：散点样式、3D 调整、WebGL 切换、密度视图、HTML 模板。

从 builder.py 提取的纯函数和大字符串常量，build_tools 闭包通过 re-export 引用。
"""

from __future__ import annotations

from html import escape
from typing import Any

import numpy as np
import pandas as pd

from data_agent.chart_palette import (
    CHART_COLORS_DARK,
    CHART_COLORS_LIGHT,
    SEMANTIC_NEGATIVE_DARK,
    SEMANTIC_NEGATIVE_LIGHT,
    SURFACE_3D_LIGHT,
    hex_to_rgba_prefix,
)
from data_agent.density import build_density_view, should_use_density

from ._charts.constants import _AGGREGATION_LABELS  # noqa: F401  (重新导出)
from .charts import VIOLIN_SAMPLE_ROWS, _severe_axis_compression

#: Plotly 大数据 WebGL 阈值：超过该行数的散点/折线切换为 scattergl
#: （WebGL 渲染）。30 万行散点在 SVG 下渲染以分钟计（浏览器无响应），
#: scattergl 走 GPU 管线，几十万点仍可流畅悬停/缩放/导出。
_PLOTLY_WEBGL_THRESHOLD = 10_000


#: 散点"点径 / 透明度 / 描边"分档表：``(点数上限, 点径, 透明度, 描边宽度)``。
#: 两个引擎共用同一张表（ECharts 分支把点径换算成 symbolSize），保证同一份数据
#: 在两引擎下观感一致。设计依据：固定 9px/0.82 在几千点以上会糊成实心色块，
#: 分组色互相覆盖、看起来"只有一个颜色"；随点数缩小并降低透明度后，密集区
#: 自然混色、稀疏区与放大后仍能分辨单点（Tableau/Power BI 的默认做法）。
SCATTER_POINT_STYLE: tuple[tuple[int, float, float, float], ...] = (
    (500, 9.0, 0.85, 0.7),
    (2_000, 7.0, 0.72, 0.6),
    (5_000, 5.5, 0.60, 0.4),
    (_PLOTLY_WEBGL_THRESHOLD, 4.0, 0.50, 0.2),
    (float("inf"), 3.2, 0.45, 0.0),
)


def scatter_point_style(rows: int) -> dict[str, Any]:
    """按点数返回 Plotly 的 marker 配置（见 ``SCATTER_POINT_STYLE``）。"""
    for limit, size, opacity, border in SCATTER_POINT_STYLE:
        if rows <= limit:
            return {
                "size": size,
                "opacity": opacity,
                "line": {"width": border, "color": "white"},
            }
    return {
        "size": 3.2,
        "opacity": 0.45,
        "line": {"width": 0, "color": "white"},
    }  # pragma: no cover


def scatter_symbol_style(rows: int) -> tuple[float, float, float]:
    """按点数返回 ECharts 的 ``(symbolSize, opacity, borderWidth)``。

    与 Plotly 共用同一张表、同一数值：ECharts 的 ``symbolSize`` 与 Plotly 的
    ``marker.size`` 都是像素直径量级，取同值才能保证"同一份数据在两引擎下
    观感一致"（此前 ECharts 在大点云下反而更大，属历史偏差）。
    """
    for limit, size, opacity, border in SCATTER_POINT_STYLE:
        if rows <= limit:
            return size, opacity, border
    return 3.2, 0.45, 0.0  # pragma: no cover


#: 3D 连续着色默认色标（源自 chart_palette.SURFACE_3D_LIGHT，建筑钢蓝 → 柔雾松青，
#: 替代 Plotly 默认的荧光 Plasma/Viridis）。
_CONTINUOUS_SCALE_3D: tuple[tuple[float, str], ...] = SURFACE_3D_LIGHT


def _refine_scatter_3d(fig: Any, *, rows: int) -> None:
    """把 3D 散点从"默认毛球"调成可读、可判断空间结构的样子（就地改 fig）。

    默认 ``px.scatter_3d`` 的问题（实测截图逐条确认）：

    1. 点接近不透明且没有描边/光照层次 → 前后点糊成一团，**看不出深度**；
    2. 立方体三轴等长（``aspectmode="cube"``）而三列量纲常相差几个数量级，
       真实形状被拉伸成一条斜带；
    3. 默认相机角度让密集区正好朝向观察者，遮挡最严重；
    4. 无 marker 描边时同色点相互粘连，边界不可辨。

    调整：点径与透明度按点数分档（与 2D 共用一张表），加白色细描边，
    立方体用**压缩比例**（见 ``_scatter_3d_aspect``），相机抬高俯视角，
    网格线弱化并去掉背景板。
    """
    size, opacity, border = scatter_symbol_style(rows)[:3]
    # 3D 里点需要比 2D 略小才不至于互相粘连（透视投影下近点会被放大）
    point_size = max(1.6, size - 3.8)
    aspect = _scatter_3d_aspect(fig)
    fig.update_traces(
        marker={
            "size": point_size,
            "opacity": min(0.82, max(0.55, opacity - 0.08)),
            # 3D 描边只能靠 marker.line（scatter3d 支持），白描边给点之间留缝
            "line": {"width": 0, "color": "rgba(255,255,255,0.7)"},
            # 不要碰 showscale/colorbar：分类着色（color=地区）时强行显示色标
            # 会画出一条 1~9 的"类别编号色条"，看起来像多了一个连续维度
            # （实测踩到）。数值着色时 px 自己会带上 colorbar，保持原样即可。
        },
        selector={"type": "scatter3d"},
    )
    scene: dict[str, Any] = {
        # manual + 对数压缩比例：比 data 可读、比 cube 诚实（见 _scatter_3d_aspect）
        "aspectmode": "manual",
        "aspectratio": aspect,
        "dragmode": "orbit",
        "bgcolor": "#ffffff",
        # 相机：抬高俯视角（z 更大）。默认视角下竖轴几乎与视线平行，
        # 整团点看起来是"一张平板"，量纲差异被压没（实测截图对比后定的值）。
        "camera": {"eye": {"x": 1.8, "y": 0.55, "z": 0.6}, "projection": {"type": "orthographic"}},
        "xaxis": {
            "showbackground": True,
            "backgroundcolor": "#f4f4f5",
            "gridcolor": "rgba(24,24,27,0.14)",
            "zerolinecolor": "rgba(24,24,27,0.24)",
            "showspikes": False,
        },
        "yaxis": {
            "showbackground": True,
            "backgroundcolor": "#f4f4f5",
            "gridcolor": "rgba(24,24,27,0.14)",
            "zerolinecolor": "rgba(24,24,27,0.24)",
            "showspikes": False,
        },
        "zaxis": {
            "showbackground": True,
            "backgroundcolor": "#f4f4f5",
            "gridcolor": "rgba(24,24,27,0.14)",
            "zerolinecolor": "rgba(24,24,27,0.24)",
            "showspikes": False,
        },
    }
    fig.update_layout(
        scene=scene,
        uirevision="keep",
        # 3D 图例横排在底部会挤压立方体高度，改为贴右侧竖排并锁定等大图标
        legend={"orientation": "v", "x": 1.0, "xanchor": "right", "y": 0.5, "itemsizing": "constant"},
        margin={"l": 0, "r": 0, "t": 56, "b": 0},
        hoverlabel={"namelength": -1},
    )


def _scatter_3d_aspect(fig: Any) -> dict[str, float]:
    """按三轴量程的对数压缩出立方体长宽比，兼顾"真实比例"与"可读性"。

    Plotly 的两个极端都不好用：``aspectmode="data"`` 忠实反映量程，但三列量纲
    相差百倍时小量程轴会被压成一条缝（刻度挤在一起、轴名也看不见）；
    ``aspectmode="cube"`` 三轴等长，形状信息全丢。这里取中间：长宽比与量程的
    **对数**成正比，并压缩到 [0.75, 1.25]，量程大的轴仍然更长（方向可读），
    但小量程轴不会被压没。
    """
    import numpy as np

    spans: list[float] = []
    for axis in ("x", "y", "z"):
        values: list[float] = []
        for trace in fig.data:
            raw = getattr(trace, axis, None)
            if raw is None:
                continue
            try:
                array = np.asarray(raw, dtype=float)
            except (TypeError, ValueError):
                continue
            finite = array[np.isfinite(array)]
            if finite.size:
                values.append(float(finite.max() - finite.min()))
        spans.append(max(values) if values else 1.0)
    logs = np.log10([max(span, 1e-9) for span in spans])
    spread = float(logs.max() - logs.min())
    if spread <= 0.05:
        # 三轴量程同量级：等比即可（此时 cube 不会失真）
        return {"x": 1.0, "y": 1.0, "z": 0.9}
    scaled = 0.75 + 0.5 * (logs - logs.min()) / spread
    return {
        "x": round(float(scaled[0]), 3),
        "y": round(float(scaled[1]), 3),
        "z": round(float(scaled[2]), 3),
    }


def _as_scattergl(fig: Any) -> Any:
    """把 Plotly 图例的 Scatter 轨迹整体换成 Scattergl（WebGL 渲染）。

    plotly.py 的 trace type 是只读的（update_traces(type=...) 抛
    "property 'type' is read-only"），且 fig.data 赋值要求轨迹来自原
    figure 本身，只能重建整个 figure。Scatter→Scattergl 属性完全兼容
    （marker/mode/hovertemplate/customdata 等全部透传），布局不变。
    """
    import plotly.graph_objects as go

    traces: list[go.Scattergl] = []
    for trace in fig.data:
        payload = trace.to_plotly_json()
        payload.pop("type", None)
        traces.append(go.Scattergl(**payload))
    return go.Figure(data=traces, layout=fig.layout)


def _plotly_webgl_if_large(fig: Any, df: pd.DataFrame, chart_type: str) -> Any:
    """大数据时把点状/线状图型切换为 WebGL 轨迹（仅 Plotly 分支）。"""
    if chart_type in {"scatter", "line"} and len(df) > _PLOTLY_WEBGL_THRESHOLD:
        return _as_scattergl(fig)
    return fig


def _stat_agg_note(stat_agg: dict[str, Any]) -> str:
    """统计图服务端聚合的说明文案（让"渲染方式变了"对用户可见）。"""
    total = int(stat_agg.get("total", 0))
    if stat_agg.get("kind") == "box":
        outliers = int(stat_agg.get("outliers", 0))
        share = outliers / total * 100 if total else 0.0
        return (
            f"\n\n注：数据量较大（{total:,} 条），箱体与须线按全量数据的五数概括"
            f"（下四分位/中位数/上四分位）与 1.5 倍四分位距直接计算绘制，"
            f"共检出 {outliers:,} 条须线外记录（{share:.1f}%）未逐点绘制。"
            "原始数据未做任何裁剪。"
        )
    return (
        f"\n\n注：数据量较大（{total:,} 条），直方图由服务端按全量数据分箱"
        f"（{int(stat_agg.get('bins', 0))} 个区间）绘制，纵轴是真实记录数"
        "而非抽样估计。"
    )


def _stratified_sample(
    df: pd.DataFrame, color: str | None, rows: int = VIOLIN_SAMPLE_ROWS
) -> pd.DataFrame:
    """按分组列分层抽样（每组配额与其占比成正比）。

    小提琴图的形状来自核密度，两万个样本与三十万样本画出的小提琴几乎重合；
    但直接 `df.sample` 在极不平衡的分组下会把小组合并成一根细线，因此按组
    分配配额（每组至少 200 行，保证形状可辨）。
    """
    if len(df) <= rows:
        return df
    if not color or color not in df.columns:
        return df.sample(n=rows, random_state=42)
    groups = df.groupby(color, observed=True, dropna=True)
    quota = {level: max(200, int(round(rows * len(chunk) / len(df)))) for level, chunk in groups}
    pieces = [
        chunk.sample(n=min(quota[level], len(chunk)), random_state=42) for level, chunk in groups
    ]
    if not pieces:
        return df.sample(n=rows, random_state=42)
    return pd.concat(pieces)


def _density_view_for(
    df: pd.DataFrame,
    *,
    x: str,
    y: str,
    color: str | None,
    scale_mode: str,
) -> tuple[Any, dict[str, Any] | None]:
    """超大数据散点 → 密度视图；返回 ``(view, scale_details)``，不适用时 ``(None, None)``。

    为什么不再逐点渲染：30 万行散点按"每点一个标记"画出来是同一像素上叠
    几十个半透明点，alpha 饱和成一团灰噪声——品类色互相覆盖、密度差异被
    抹平（用户实测反馈"所有的点和数据都堆在一起，根本看不出来什么"）。
    改为服务端聚合成网格 + 分档颜色表达记录数（datashader / 2D 直方图 /
    seaborn jointplot 的通行做法），并在有颜色分组时拆成分面密度图。

    ``scale_details`` 的字段与 ``_apply_outlier_scale_controls`` 完全一致，
    保证响应结构不因渲染方式切换而变化：极端值仍走"主体尺度"，超出范围
    的记录不计入网格（条数写进解读文案，不静默丢数据）。
    """
    if not (x and y and x in df.columns and y in df.columns):
        return None, None
    if not should_use_density(len(df)):
        return None, None
    x_values = pd.to_numeric(df[x], errors="coerce")
    y_values = pd.to_numeric(df[y], errors="coerce")
    pair = pd.DataFrame({"x": x_values.to_numpy(), "y": y_values.to_numpy()}).dropna()
    if len(pair) < 2:
        return None, None

    x_guard = y_guard = None
    if scale_mode != "full":
        x_guard = _severe_axis_compression(pair["x"].tolist())
        y_guard = _severe_axis_compression(pair["y"].tolist())
    groups = None
    faceted = False
    if color and color in df.columns:
        groups = df[color].tolist()
        faceted = df[color].nunique(dropna=True) > 1
    # 分面后面板变窄，网格同步变少，保证每格在屏幕上仍接近正方形。
    panel_size = (556.0, 452.0) if faceted else (1080.0, 560.0)
    view = build_density_view(
        x_values.to_numpy(dtype=float),
        y_values.to_numpy(dtype=float),
        groups=groups,
        panel_size=panel_size,
        x_range=(x_guard["lower"], x_guard["upper"]) if x_guard else None,
        y_range=(y_guard["lower"], y_guard["upper"]) if y_guard else None,
    )
    if view is None:
        return None, None

    axis_ranges: dict[str, list[float]] = {}
    if x_guard:
        axis_ranges["x"] = [x_guard["lower"], x_guard["upper"]]
    if y_guard:
        axis_ranges["y"] = [y_guard["lower"], y_guard["upper"]]
    extreme_points = max(
        x_guard["extreme_count"] if x_guard else 0,
        y_guard["extreme_count"] if y_guard else 0,
    )
    scale_details = {
        "scale_mode": "robust" if axis_ranges else "full",
        "extreme_points": extreme_points,
        "axis_ranges": axis_ranges,
    }
    return view, scale_details


#: 图表分类色板（OKLCH 感知明度校准，与前端 tokens.css 纯黑白灰工作台完全协调，
#: 双引擎 Plotly / ECharts 共享同一列表实例，保证亮暗双主题视觉一致）。
_CHART_COLORS: list[str] = list(CHART_COLORS_LIGHT)


#: Plotly 暗色模式自适应脚本：注入图表 HTML，监听主题变化动态切换背景和文字颜色。
#: 浅色/暗色令牌与前端 tokens.css 一致（#ffffff/#141417、#18181b/#e4e4e7、
#: #eceef1/#27272c），避免 applyTheme 首次执行或无变化时多余 relayout。
#: 2D WebGL（scattergl）缩放修复与点径自适应 + 3D（gl3d）拖拽流畅度优化：
#: 1) 严格区分 2D WebGL（has2dGl：仅匹配 /gl$/i 且存在 2D xaxis/yaxis、绝不命中
#:    scatter3d/surface/mesh3d）：3D 场景严禁调用 adaptPointSize(restyle) 或
#:    暗色 900ms react（否则每次拖拽都会篡改 3D 点样式并整场重建卡死）。
#: 2) 3D 场景交互优化（enhance3dDrag）：
#:    - 抑制拖拽期间 gl-select-static 每帧对 pick FBO 的同步 gl.readPixels() GPU 停顿
#:      （只拦截非空 FBO，保留 FRAMEBUFFER=null 的 toImage PNG 导出），松手 180ms 后
#:      触发单次 redraw 刷新拾取缓冲，悬停读数 100% 精准；
#:    - 将 gl3d pixelRatio 从 Plotly 硬编码的 2.0 封顶到 min(dpr, 1.5)，避免 4× 过度填充；
#:    - 调优 camera.rotateSpeed/zoomSpeed/delay（1.65 / 1.35 / 6ms），消除 32ms 滞后感。
#: 自包含 IIFE，带 /*gl-refresh-fix*/ 与 /*gl-refresh-fix-v2*/ 标记，可由预览/下载修复链
#: 注入或原地升级历史产物（替换旧版误命中 /gl$|3d$/i 的脚本）。
_PLOTLY_GL_REFRESH_SCRIPT = """<script>/*gl-refresh-fix*//*gl-refresh-fix-v2*/
(function() {
  var bound = false, reacting = false, timer = null, polled = 0;
  var fullRanges = null;
  // 白带修复只需每个主题状态做一次：react 会重建 2D gl 画布（暗色底色被固化）。
  var repaired = false;
  var lastSize = 0, lastOpacity = 0;
  function is3dTrace(t) {
    return /3d$|^surface$|^mesh3d$|^cone$|^streamtube$|^volume$|^isosurface$/i.test(String(t || ''));
  }
  function has3dScene(gd) {
    var fl = gd && gd._fullLayout;
    if (fl) {
      var keys = Object.keys(fl);
      for (var k = 0; k < keys.length; k++) {
        if (/^scene[0-9]*$/.test(keys[k]) && fl[keys[k]]) return true;
      }
    }
    var traces = (gd && gd.data) || [];
    for (var i = 0; i < traces.length; i++) {
      if (is3dTrace(traces[i] && traces[i].type)) return true;
    }
    return false;
  }
  // 纯 3D 图（scatter3d / surface）没有 2D 的 xaxis/yaxis：直接读 .range 会抛
  // TypeError，也绝不能套用 2D scattergl 的点径自适应或 react 重建。
  function axes2d(gd) {
    var fl = gd && gd._fullLayout;
    return fl && fl.xaxis && fl.yaxis && fl.xaxis.range && fl.yaxis.range ? fl : null;
  }
  function has2dGl(gd) {
    if (!gd || has3dScene(gd) || !axes2d(gd)) return false;
    var traces = gd.data || [];
    for (var i = 0; i < traces.length; i++) {
      var t = String((traces[i] && traces[i].type) || '');
      if (/gl$/i.test(t) && !is3dTrace(t)) return true;
    }
    return false;
  }
  function recordRanges() {
    var gd = document.querySelector('.plotly-graph-div');
    var fl = axes2d(gd);
    if (!fl) return;
    fullRanges = { x: fl.xaxis.range, y: fl.yaxis.range };
  }
  // 缩放倍数：当前轴范围相对初始全量范围的宽度比（x/y 取较大者）
  function zoomLevel() {
    var gd = document.querySelector('.plotly-graph-div');
    if (!axes2d(gd)) return 1;
    var factor = 1;
    if (fullRanges && fullRanges.x && gd._fullLayout.xaxis.range) {
      var fx = Math.abs(fullRanges.x[1] - fullRanges.x[0]) || 1;
      var wx = Math.abs(gd._fullLayout.xaxis.range[1] - gd._fullLayout.xaxis.range[0]) || 1;
      factor = fx / wx;
    }
    if (fullRanges && fullRanges.y && gd._fullLayout.yaxis.range) {
      var fy = Math.abs(fullRanges.y[1] - fullRanges.y[0]) || 1;
      var wy = Math.abs(gd._fullLayout.yaxis.range[1] - gd._fullLayout.yaxis.range[0]) || 1;
      factor = Math.max(factor, fy / wy);
    }
    return factor;
  }
  // 大数据 2D 点阵缩放自适应（仅限 2D WebGL，永不触碰 3D 轨迹）
  function adaptPointSize() {
    var gd = document.querySelector('.plotly-graph-div');
    if (!gd || !window.Plotly || !has2dGl(gd)) return;
    var z = zoomLevel();
    var size = Math.min(9, Math.max(3.5, 3.5 * Math.sqrt(z)));
    var opacity = Math.min(0.9, Math.max(0.5, 0.5 * Math.pow(z, 0.2)));
    if (Math.abs(size - lastSize) < 0.25 && Math.abs(opacity - lastOpacity) < 0.02) return;
    lastSize = size;
    lastOpacity = opacity;
    try { Plotly.restyle(gd, { 'marker.size': size, 'marker.opacity': opacity }); } catch (e) {}
  }
  function refresh() {
    var gd = document.querySelector('.plotly-graph-div');
    if (!gd || !window.Plotly || reacting || !has2dGl(gd)) return;
    if (document.documentElement.dataset.theme !== 'dark') return;
    reacting = true;
    try { Plotly.react(gd, gd.data, gd.layout); } catch (e) {}
    setTimeout(function () { reacting = false; }, 250);
  }
  function schedule() {
    clearTimeout(timer);
    timer = setTimeout(refresh, 150);
  }
  var settleTimer = null;
  function settledApply() {
    adaptPointSize();
    clearTimeout(settleTimer);
    settleTimer = setTimeout(function () {
      if (document.documentElement.dataset.theme === 'dark' && !repaired) {
        repaired = true;
        schedule();
      }
    }, 900);
  }
  // 3D gl-plot3d 丝滑拖拽优化：消除拖拽期间 pick-FBO 的同步 readPixels GPU 停顿、
  // 封顶过度超采样的 pixelRatio，并提升相机旋转跟手度与低延迟响应。
  function enhanceSingleScene(sceneObj) {
    var glplot = sceneObj && sceneObj.glplot;
    if (!glplot || glplot.__dragOptApplied) return;
    glplot.__dragOptApplied = true;
    try {
      var targetRatio = Math.min(window.devicePixelRatio || 1, 1.5);
      if (typeof sceneObj.pixelRatio === 'number' && sceneObj.pixelRatio > targetRatio) {
        sceneObj.pixelRatio = targetRatio;
      }
      if (typeof glplot.pixelRatio === 'number' && glplot.pixelRatio > targetRatio) {
        glplot.pixelRatio = targetRatio;
      }
      var cam = glplot.camera;
      if (cam) {
        if (typeof cam.rotateSpeed !== 'number' || cam.rotateSpeed < 1.65) cam.rotateSpeed = 1.65;
        if (typeof cam.zoomSpeed !== 'number' || cam.zoomSpeed < 1.35) cam.zoomSpeed = 1.35;
        if (typeof cam.delay !== 'number' || cam.delay > 6) cam.delay = 6;
      }
      var gl = glplot.gl;
      if (gl && !gl.__pickReadOptApplied && typeof gl.readPixels === 'function' && typeof gl.bindFramebuffer === 'function') {
        gl.__pickReadOptApplied = true;
        var currentFbo = null;
        var origBindFb = gl.bindFramebuffer.bind(gl);
        gl.bindFramebuffer = function (target, fb) {
          if (target === gl.FRAMEBUFFER) currentFbo = fb;
          return origBindFb(target, fb);
        };
        var dragging = false;
        var lastDragEnd = 0;
        var pickSettleTimer = null;
        var origReadPixels = gl.readPixels.bind(gl);
        gl.readPixels = function () {
          var now = (window.performance && performance.now) ? performance.now() : Date.now();
          // 仅跳过非空 pick FBO 的拖拽中读回；toImage 绑定 FRAMEBUFFER=null 不受影响。
          if (currentFbo !== null && (dragging || glplot._mouseRotating || (now - lastDragEnd) < 160)) {
            return;
          }
          return origReadPixels.apply(null, arguments);
        };
        var container = sceneObj.container || gl.canvas;
        var onDown = function (e) {
          if (!e || e.button == null || e.button <= 2) {
            dragging = true;
            if (pickSettleTimer) { clearTimeout(pickSettleTimer); pickSettleTimer = null; }
          }
        };
        var onUp = function () {
          if (!dragging) return;
          dragging = false;
          lastDragEnd = (window.performance && performance.now) ? performance.now() : Date.now();
          if (pickSettleTimer) clearTimeout(pickSettleTimer);
          pickSettleTimer = setTimeout(function () {
            pickSettleTimer = null;
            try { if (glplot && !glplot._stopped) glplot.redraw(); } catch (_) {}
          }, 180);
        };
        if (container && container.addEventListener) {
          container.addEventListener('pointerdown', onDown, true);
          container.addEventListener('mousedown', onDown, true);
          container.addEventListener('touchstart', onDown, { capture: true, passive: true });
        }
        window.addEventListener('pointerup', onUp, true);
        window.addEventListener('pointercancel', onUp, true);
        window.addEventListener('mouseup', onUp, true);
        window.addEventListener('touchend', onUp, { capture: true, passive: true });
        window.addEventListener('blur', onUp, true);
      }
      if (typeof glplot.redraw === 'function' && !glplot._stopped) glplot.redraw();
    } catch (_) {}
  }
  function enhance3dDrag(gd) {
    var divs = document.querySelectorAll('.plotly-graph-div');
    var list = divs && divs.length ? divs : (gd ? [gd] : []);
    for (var d = 0; d < list.length; d++) {
      var fl = list[d] && list[d]._fullLayout;
      if (!fl) continue;
      var keys = Object.keys(fl);
      for (var i = 0; i < keys.length; i++) {
        if (/^scene[0-9]*$/.test(keys[i]) && fl[keys[i]] && fl[keys[i]]._scene) {
          enhanceSingleScene(fl[keys[i]]._scene);
        }
      }
    }
  }
  function bind() {
    var gd = document.querySelector('.plotly-graph-div');
    if (bound || !gd || !gd.on || !gd._fullLayout || !window.Plotly) return false;
    bound = true;
    var allDivs = document.querySelectorAll('.plotly-graph-div');
    var any3d = false;
    for (var d = 0; d < allDivs.length; d++) {
      if (has3dScene(allDivs[d])) {
        any3d = true;
        enhance3dDrag(allDivs[d]);
        if (allDivs[d].on) {
          (function (el) { el.on('plotly_afterplot', function () { enhance3dDrag(el); }); })(allDivs[d]);
        }
      }
    }
    if (!any3d && has2dGl(gd)) {
      recordRanges();
      adaptPointSize();
      gd.on('plotly_relayout', settledApply);
      // 主题切换后暗色 2D gl 画布重新变为未修复状态：下一次缩放时再修复
      var themeWatcher = new MutationObserver(function () {
        repaired = false;
        lastSize = 0;
        lastOpacity = 0;
      });
      themeWatcher.observe(document.documentElement, { attributes: true, attributeFilter: ['data-theme'] });
    }
    return true;
  }
  var keep = setInterval(function () {
    if (bound) { clearInterval(keep); return; }
    if (bind()) { clearInterval(keep); return; }
    if (++polled > 25) { clearInterval(keep); }
  }, 200);
})();
</script>"""


_PLOTLY_DARK_MODE_SCRIPT = (
    """<script>
(function() {
  // 运行时错误上报：图表脚本执行失败且画布未渲染时，把错误消息回传
  // 父页面（{type:'chart-error'}），让预览面板显示具体错误而不是永远空白。
  // 延迟检查 .main-svg 避免把非致命错误误报成渲染失败。
  window.addEventListener('error', function(e) {
    setTimeout(function() {
      if (!document.querySelector('.plotly-graph-div .main-svg')) {
        try { parent.postMessage({type: 'chart-error', message: String((e && e.message) || '图表脚本执行失败')}, '*'); } catch (_) {}
      }
    }, 300);
  });
  function getIsDark() {
    var t = document.documentElement.dataset.theme;
    if (t === 'dark') return true;
    if (t === 'light') return false;
    return window.matchMedia('(prefers-color-scheme: dark)').matches;
  }
  var _themeRetries = 0;
  function applyTheme() {
    var isDark = getIsDark();
    var desiredTheme = isDark ? 'dark' : 'light';
    var pageBg = isDark ? '#141417' : '#ffffff';
    document.documentElement.style.background = pageBg;
    if (document.body) document.body.style.background = pageBg;
    var interpEl = document.querySelector('.plotly-interpretation');
    if (interpEl) {
      interpEl.style.background = isDark ? '#141417' : '#fafafa';
      interpEl.style.color = isDark ? '#b4b4be' : '#4a4a52';
      interpEl.style.borderTopColor = isDark ? '#27272c' : '#e4e4e7';
    }
    var interpTitleEl = document.querySelector('.plotly-interpretation-title');
    if (interpTitleEl) {
      interpTitleEl.style.color = isDark ? '#90909b' : '#606069';
    }
    var plotEl = document.querySelector('.plotly-graph-div');
    if (!plotEl || !plotEl.layout || !window.Plotly) {
      if (_themeRetries < 40) {
        _themeRetries += 1;
        setTimeout(applyTheme, 150);
      }
      return;
    }
    _themeRetries = 0;
    if (!plotEl.__themeAfterplotBound && typeof plotEl.on === 'function') {
      plotEl.__themeAfterplotBound = true;
      plotEl.on('plotly_afterplot', function() {
        var darkNow = getIsDark();
        var themeNow = darkNow ? 'dark' : 'light';
        var expectedBg = darkNow ? '#141417' : '#ffffff';
        if (plotEl.__appliedTheme !== themeNow && plotEl.layout && plotEl.layout.paper_bgcolor !== expectedBg) {
          setTimeout(applyTheme, 30);
        }
      });
    }
    // 主题未变化时跳过冗余 Plotly.relayout：避免在 load / plotly_afterplot /
    // 3D 拖拽期间反复重排 scene 造成画面卡顿或重置。
    if (plotEl.__appliedTheme === desiredTheme && plotEl.layout.paper_bgcolor === pageBg) {
      return;
    }
    if (!plotEl.__appliedTheme && !isDark && plotEl.layout.paper_bgcolor === '#ffffff' &&
        (!plotEl.layout.scene || !plotEl.layout.scene.bgcolor || plotEl.layout.scene.bgcolor === '#ffffff')) {
      plotEl.__appliedTheme = 'light';
      return;
    }
    plotEl.__appliedTheme = desiredTheme;
    var LP = __PL_LP_JSON__;
    var DP = __PL_DP_JSON__;
    var LR = __PL_LR_JSON__;
    var DR = __PL_DR_JSON__;
    function mapPaletteColor(val, toDark) {
      if (typeof val !== 'string') return val;
      var low = val.trim().toLowerCase();
      var fromArr = toDark ? LP : DP;
      var toArr = toDark ? DP : LP;
      for (var i = 0; i < fromArr.length; i++) {
        if (low === fromArr[i]) return toArr[i];
      }
      var rf = toDark ? LR : DR;
      var rt = toDark ? DR : LR;
      for (var j = 0; j < rf.length; j++) {
        if (low.indexOf(rf[j]) === 0) return rt[j] + low.slice(rf[j].length);
      }
      if (toDark) {
        if (low === '#18181b' || low === '#27272a') return '#e4e4e7';
        if (low === '#3f3f46' || low === '#52525b') return '#d4d4d8';
        if (low === '#71717a' || low === '#606069') return '#a1a1aa';
        if (low === '#cbd8e6') return '#3b4758';
      } else {
        if (low === '#e4e4e7') return '#18181b';
        if (low === '#d4d4d8') return '#3f3f46';
        if (low === '#a1a1aa') return '#71717a';
        if (low === '#3b4758') return '#cbd8e6';
      }
      return val;
    }
    function mapColorField(val, toDark) {
      if (typeof val === 'string') return mapPaletteColor(val, toDark);
      if (Array.isArray(val)) {
        var changed = false;
        var out = null;
        for (var k = 0; k < val.length; k++) {
          var item = val[k];
          if (typeof item === 'string') {
            var mapped = mapPaletteColor(item, toDark);
            if (mapped !== item) {
              if (!out) out = val.slice();
              out[k] = mapped;
              changed = true;
            }
          }
        }
        return changed ? out : val;
      }
      return val;
    }
    // 注意：relayout 的键必须是相对 figure 根节点的属性路径（如
    // 'paper_bgcolor' / 'font.color'）。带 'layout.' 前缀的写法（旧版
    // bug）在 Plotly v3 会被静默忽略，导致暗色只改了页面背景、
    // 图表画布/文字/网格仍是浅色。
    var update = {
      'paper_bgcolor': isDark ? '#141417' : '#ffffff',
      'plot_bgcolor': isDark ? '#141417' : '#ffffff',
      'font.color': isDark ? '#e4e4e7' : '#18181b',
      // 标题字体色是显式写死的深色（builder 统一样式），不改它的话暗色下
      // 标题就是"深色字 + 深色底"，实测在密度图/多子图上直接看不见。
      'title.font.color': isDark ? '#e4e4e7' : '#18181b',
      'legend.font.color': isDark ? '#d4d4d8' : '#3f3f46',
      'legend.bgcolor': 'rgba(0,0,0,0)',
      'legend.bordercolor': isDark ? '#27272c' : '#e4e4e7',
    };
    // 多子图（散点矩阵、密度分面、边缘直方图）的坐标轴是 xaxis/xaxis2/xaxis3…
    // 同步网格线、零线、刻度文字与轴标题文字，消除暗色下深灰字贴黑底。
    Object.keys(plotEl.layout).forEach(function(key) {
      if (!/^[xy]axis[0-9]*$/.test(key)) return;
      update[key + '.gridcolor'] = isDark ? '#27272c' : '#eceef1';
      update[key + '.zerolinecolor'] = isDark ? '#3f3f46' : '#d4d4d8';
      update[key + '.tickfont.color'] = isDark ? '#a1a1aa' : '#71717a';
      update[key + '.title.font.color'] = isDark ? '#d4d4d8' : '#3f3f46';
    });
    // 注释文字（annotations）亮暗映射，缓存原始亮色以便切回无损还原。
    if (Array.isArray(plotEl.layout.annotations)) {
      if (!plotEl.__lightAnnSnapshot) {
        plotEl.__lightAnnSnapshot = plotEl.layout.annotations.map(function(a) {
          return {
            color: (a && a.font && a.font.color) || null,
            bgcolor: (a && a.bgcolor) || null,
            bordercolor: (a && a.bordercolor) || null
          };
        });
      }
      plotEl.__lightAnnSnapshot.forEach(function(snap, idx) {
        if (snap.color) {
          update['annotations[' + idx + '].font.color'] = isDark ? mapPaletteColor(snap.color, true) : snap.color;
        }
        if (snap.bgcolor && /^rgba?\\(255,\\s*255,\\s*255/i.test(snap.bgcolor) || (snap.bgcolor && /^#f/i.test(snap.bgcolor))) {
          update['annotations[' + idx + '].bgcolor'] = isDark ? 'rgba(24,24,28,0.88)' : snap.bgcolor;
        }
        if (snap.bordercolor && /^#e|^#d/i.test(snap.bordercolor)) {
          update['annotations[' + idx + '].bordercolor'] = isDark ? '#2e3038' : snap.bordercolor;
        }
      });
    }
    // 3D 场景的轴面板/网格/画布背景与 3D 标注跟随主题切换，
    // 同时完整保留用户当前拖拽旋转后的 scene.camera。
    if (plotEl.layout.scene) {
      update['scene.bgcolor'] = isDark ? '#141417' : '#ffffff';
      ['xaxis', 'yaxis', 'zaxis'].forEach(function(axis) {
        var axObj = plotEl.layout.scene[axis] || {};
        if (axObj.showbackground !== false) {
          update['scene.' + axis + '.backgroundcolor'] = isDark ? '#18181c' : '#f4f4f5';
        }
        update['scene.' + axis + '.gridcolor'] = isDark ? 'rgba(228,228,231,0.14)' : 'rgba(24,24,27,0.12)';
        update['scene.' + axis + '.zerolinecolor'] = isDark ? 'rgba(228,228,231,0.22)' : 'rgba(24,24,27,0.22)';
        update['scene.' + axis + '.tickfont.color'] = isDark ? '#a1a1aa' : '#71717a';
        update['scene.' + axis + '.title.font.color'] = isDark ? '#d4d4d8' : '#3f3f46';
      });
      if (Array.isArray(plotEl.layout.scene.annotations)) {
        if (!plotEl.__lightSceneAnn) {
          plotEl.__lightSceneAnn = plotEl.layout.scene.annotations.map(function(a) {
            return {
              color: (a && a.font && a.font.color) || '#18181b',
              bgcolor: (a && a.bgcolor) || null,
              bordercolor: (a && a.bordercolor) || null,
              arrowcolor: (a && a.arrowcolor) || null
            };
          });
        }
        plotEl.__lightSceneAnn.forEach(function(snap, idx) {
          update['scene.annotations[' + idx + '].font.color'] = isDark ? mapPaletteColor(snap.color, true) : snap.color;
          if (snap.bgcolor) {
            update['scene.annotations[' + idx + '].bgcolor'] = isDark ? 'rgba(20,20,23,0.90)' : snap.bgcolor;
          }
          if (snap.bordercolor) {
            update['scene.annotations[' + idx + '].bordercolor'] = isDark ? mapPaletteColor(snap.bordercolor, true) : snap.bordercolor;
          }
          if (snap.arrowcolor) {
            update['scene.annotations[' + idx + '].arrowcolor'] = isDark ? mapPaletteColor(snap.arrowcolor, true) : snap.arrowcolor;
          }
        });
      }
      try {
        var activeScene = plotEl._fullLayout && plotEl._fullLayout.scene && plotEl._fullLayout.scene._scene;
        if (activeScene && typeof activeScene.getCamera === 'function') {
          var cam = activeScene.getCamera();
          if (cam) update['scene.camera'] = cam;
        }
      } catch (_) {}
    }
    // 地理（geo/geo2…）与极坐标（polar/polar2…）子图背景/网格/文字跟随主题切换，
    // 完整快照原始亮色土地/海洋/海岸线/国界色，避免暗→亮往返切换后永久滞留暗色。
    if (!plotEl.__lightSubplotBg) plotEl.__lightSubplotBg = {};
    Object.keys(plotEl.layout).forEach(function(key) {
      if (/^geo[0-9]*$/.test(key) && plotEl.layout[key]) {
        var g = plotEl.layout[key];
        if (!(key in plotEl.__lightSubplotBg)) {
          plotEl.__lightSubplotBg[key] = {
            bgcolor: g.bgcolor || '#ffffff',
            landcolor: g.landcolor || '#f4f4f5',
            oceancolor: g.oceancolor || '#f8fafc',
            coastlinecolor: g.coastlinecolor || '#a1a1aa',
            countrycolor: g.countrycolor || '#d4d4d8'
          };
        }
        var geoLight = plotEl.__lightSubplotBg[key];
        update[key + '.bgcolor'] = isDark ? '#141417' : geoLight.bgcolor;
        update[key + '.framecolor'] = isDark ? '#27272c' : 'rgba(113,113,122,0.35)';
        update[key + '.lataxis.gridcolor'] = isDark ? 'rgba(228,228,231,0.12)' : 'rgba(24,24,27,0.12)';
        update[key + '.lonaxis.gridcolor'] = isDark ? 'rgba(228,228,231,0.12)' : 'rgba(24,24,27,0.12)';
        if (g.showland) update[key + '.landcolor'] = isDark ? '#222227' : geoLight.landcolor;
        if (g.showocean) update[key + '.oceancolor'] = isDark ? '#141417' : geoLight.oceancolor;
        if (g.showcoastlines) update[key + '.coastlinecolor'] = isDark ? '#52525b' : geoLight.coastlinecolor;
        if (g.showcountries) update[key + '.countrycolor'] = isDark ? '#3f3f46' : geoLight.countrycolor;
      } else if (/^polar[0-9]*$/.test(key) && plotEl.layout[key]) {
        var p = plotEl.layout[key];
        if (!(key in plotEl.__lightSubplotBg)) {
          plotEl.__lightSubplotBg[key] = p.bgcolor || '#ffffff';
        }
        update[key + '.bgcolor'] = isDark ? '#141417' : plotEl.__lightSubplotBg[key];
        update[key + '.angularaxis.gridcolor'] = isDark ? '#27272c' : '#eceef1';
        update[key + '.angularaxis.linecolor'] = isDark ? '#3f3f46' : '#d4d4d8';
        update[key + '.angularaxis.tickfont.color'] = isDark ? '#d4d4d8' : '#3f3f46';
        update[key + '.radialaxis.gridcolor'] = isDark ? '#27272c' : '#eceef1';
        update[key + '.radialaxis.linecolor'] = isDark ? '#3f3f46' : '#d4d4d8';
        update[key + '.radialaxis.tickfont.color'] = isDark ? '#a1a1aa' : '#71717a';
      }
    });
    // 图内按钮（主体尺度/全量视图、显示抽样原始点）是显式写死的浅色底 + 深色字，
    // 暗色主题下会变成一块白斑；逐组跟着主题换底色/字色/描边。
    (plotEl.layout.updatemenus || []).forEach(function(_, index) {
      update['updatemenus[' + index + '].bgcolor'] = isDark ? '#18181c' : '#ffffff';
      update['updatemenus[' + index + '].bordercolor'] = isDark ? '#27272c' : '#e4e4e7';
      update['updatemenus[' + index + '].font.color'] = isDark ? '#e4e4e7' : '#18181b';
    });
    Plotly.relayout(plotEl, update);
    // 系列颜色与文本标签亮暗双射提亮（同步统一色板 + 暗底深灰字提亮），缓存初始亮色快照以便无损还原。
    // 原地批量修改 plotEl.data[idx] 与热力图色标，最后仅调用一次 Plotly.redraw(plotEl)，
    // 彻底消除按 trace 循环同步重绘导致的预览打开/切肤卡顿。
    if (!plotEl.__lightTraceColors && Array.isArray(plotEl.data)) {
      plotEl.__lightTraceColors = plotEl.data.map(function(tr) {
        return {
          type: tr.type || '',
          lineColor: tr.line && tr.line.color,
          markerColor: tr.marker && tr.marker.color,
          markerLineColor: tr.marker && tr.marker.line && tr.marker.line.color,
          textfontColor: tr.textfont && tr.textfont.color,
          incColor: tr.increasing && tr.increasing.marker && tr.increasing.marker.color,
          decColor: tr.decreasing && tr.decreasing.marker && tr.decreasing.marker.color,
          totColor: tr.totals && tr.totals.marker && tr.totals.marker.color,
          nodeColor: tr.node && tr.node.color
        };
      });
    }
    var anyTraceMutated = false;
    if (Array.isArray(plotEl.__lightTraceColors) && Array.isArray(plotEl.data)) {
      plotEl.__lightTraceColors.forEach(function(snap, idx) {
        var tr = plotEl.data[idx];
        if (!tr) return;
        if (snap.lineColor != null) {
          var nl = isDark ? mapColorField(snap.lineColor, true) : snap.lineColor;
          if (tr.line && tr.line.color !== nl) { tr.line.color = nl; anyTraceMutated = true; }
        }
        if (snap.markerColor != null && snap.type !== 'surface' && snap.type !== 'heatmap') {
          var nm = isDark ? mapColorField(snap.markerColor, true) : snap.markerColor;
          if (tr.marker && tr.marker.color !== nm) { tr.marker.color = nm; anyTraceMutated = true; }
        }
        if (snap.markerLineColor != null && snap.type !== 'surface') {
          var nml = isDark ? mapColorField(snap.markerLineColor, true) : snap.markerLineColor;
          if (tr.marker && tr.marker.line && tr.marker.line.color !== nml) { tr.marker.line.color = nml; anyTraceMutated = true; }
        }
        if (snap.textfontColor != null) {
          var nt = isDark ? mapColorField(snap.textfontColor, true) : snap.textfontColor;
          if (tr.textfont && tr.textfont.color !== nt) { tr.textfont.color = nt; anyTraceMutated = true; }
        }
        if (snap.incColor != null) {
          var ni = isDark ? mapColorField(snap.incColor, true) : snap.incColor;
          if (tr.increasing && tr.increasing.marker && tr.increasing.marker.color !== ni) { tr.increasing.marker.color = ni; anyTraceMutated = true; }
        }
        if (snap.decColor != null) {
          var nd = isDark ? mapColorField(snap.decColor, true) : snap.decColor;
          if (tr.decreasing && tr.decreasing.marker && tr.decreasing.marker.color !== nd) { tr.decreasing.marker.color = nd; anyTraceMutated = true; }
        }
        if (snap.totColor != null) {
          var ntot = isDark ? mapColorField(snap.totColor, true) : snap.totColor;
          if (tr.totals && tr.totals.marker && tr.totals.marker.color !== ntot) { tr.totals.marker.color = ntot; anyTraceMutated = true; }
        }
        if (snap.nodeColor != null) {
          var nn = isDark ? mapColorField(snap.nodeColor, true) : snap.nodeColor;
          if (tr.node && tr.node.color !== nn) { tr.node.color = nn; anyTraceMutated = true; }
        }
      });
    }
    // 密度视图与常规热力图（meta.theme_colorscales）的色标随主题切换。
    var densityMeta = plotEl.layout && plotEl.layout.meta && plotEl.layout.meta.density_view;
    var themeScales = plotEl.layout && plotEl.layout.meta && plotEl.layout.meta.theme_colorscales;
    var activeScalePair = (densityMeta && densityMeta.colorscales) || themeScales || null;
    if (activeScalePair) {
      var bandScale = isDark ? activeScalePair.dark : activeScalePair.light;
      if (bandScale && Array.isArray(plotEl.data)) {
        for (var i = 0; i < plotEl.data.length; i++) {
          if (plotEl.data[i] && plotEl.data[i].type === 'heatmap' && plotEl.data[i].colorscale !== bandScale) {
            plotEl.data[i].colorscale = bandScale;
            anyTraceMutated = true;
          }
        }
      }
    }
    if (anyTraceMutated) {
      try { Plotly.redraw(plotEl); } catch (_) {}
    }
    document.documentElement.style.background = pageBg;
    if (document.body) document.body.style.background = pageBg;
  }
  if (document.readyState !== 'loading') {
    applyTheme();
  } else {
    document.addEventListener('DOMContentLoaded', applyTheme);
  }
  window.addEventListener('load', applyTheme);
  var observer = new MutationObserver(function() { _themeRetries = 0; setTimeout(applyTheme, 50); });
  observer.observe(document.documentElement, { attributes: true, attributeFilter: ['data-theme'] });
  window.matchMedia('(prefers-color-scheme: dark)').addEventListener('change', applyTheme);
  // 响应式重绘：监听窗口尺寸变化，防抖 150ms 后调用 Plotly.Plots.resize，
  // 避免拖拽调整预览模态或全屏切换时图表被裁剪/留白。
  var _resizeTimer;
  window.addEventListener('resize', function() {
    clearTimeout(_resizeTimer);
    _resizeTimer = setTimeout(function() {
      var gd = document.querySelector('.plotly-graph-div');
      if (gd && window.Plotly) Plotly.Plots.resize(gd);
    }, 150);
  });
  // PNG 导出（postMessage 通道）：父页面发送 {type:"download-png"} 触发导出，
  // 这里调用 Plotly.toImage 生成 dataURL 后回传 {type:"png-data", data}。
  // 使用 postMessage 而非直接下载，可避免 iframe 需要 allow-same-origin 权限。
  window.addEventListener('message', function(e) {
    if (e.data && e.data.type === 'download-png') {
      var gd = document.querySelector('.plotly-graph-div');
      if (gd && window.Plotly) {
        Plotly.toImage(gd, {format: 'png', width: 1200, height: 700, scale: 2}).then(function(url) {
          parent.postMessage({type: 'png-data', data: url}, '*');
        });
      }
    }
  });
})();
</script>
"""
    .replace("__PL_LP_JSON__", str([c.lower() for c in (*CHART_COLORS_LIGHT, SEMANTIC_NEGATIVE_LIGHT)]).replace("'", '"'))
    .replace("__PL_DP_JSON__", str([c.lower() for c in (*CHART_COLORS_DARK, SEMANTIC_NEGATIVE_DARK)]).replace("'", '"'))
    .replace("__PL_LR_JSON__", str([hex_to_rgba_prefix(c) for c in (*CHART_COLORS_LIGHT, SEMANTIC_NEGATIVE_LIGHT)]).replace("'", '"'))
    .replace("__PL_DR_JSON__", str([hex_to_rgba_prefix(c) for c in (*CHART_COLORS_DARK, SEMANTIC_NEGATIVE_DARK)]).replace("'", '"'))
    + _PLOTLY_GL_REFRESH_SCRIPT
)


def _collect_trace_values(fig: Any, axis: str) -> list[float]:
    """从 Plotly figure 的所有 trace 收集指定轴的数值数据。"""
    values: list[float] = []
    for trace in fig.data:
        if getattr(trace, "name", None) == "极端值提示":
            continue
        raw = getattr(trace, axis, None)
        if raw is None:
            continue
        for v in raw:
            try:
                num = float(v)
                if pd.notna(num) and np.isfinite(num):
                    values.append(num)
            except (TypeError, ValueError):
                continue
    return values


#: ``data_summary.rows`` 的最大行数：图表的辅助数据表只给"前 N 行"样本，
#: 用于读屏、复制与无交互场景核对数值，不承担完整数据导出的职责（完整
#: 数据在同名 JSON 产物里）。20 行足够读出一列的量级与格式。
_DATA_SUMMARY_MAX_ROWS = 20


def _summary_cell(value: Any) -> Any:
    """把单元格转成 JSON 可序列化、可读的标量。

    numpy 标量还原为原生类型；NaN/Inf/NaT 统一为 ``None``（JSON 里是 null，
    HTML 里显示为 "—"）；日期按 ISO 字符串输出；其余类型退化为字符串，
    保证 ``json_text`` 不会因不可序列化对象失败。
    """
    if value is None:
        return None
    if isinstance(value, np.generic):
        value = value.item()
    if isinstance(value, float):
        return value if np.isfinite(value) else None
    if isinstance(value, (str, int, bool)):
        return value
    try:
        if bool(pd.isna(value)):
            return None
    except (TypeError, ValueError):
        pass
    if isinstance(value, pd.Timestamp):
        return value.isoformat()
    return str(value)


def build_data_summary(
    columns: list[str],
    rows: list[list[Any]],
    *,
    points: int | None = None,
    sampled: bool = False,
    max_rows: int = _DATA_SUMMARY_MAX_ROWS,
) -> dict[str, Any]:
    """构造图表响应里的 ``data_summary``（供读屏、复制与无交互场景使用）。

    ``rows`` 是**实际参与绘图**的 x/y/z/颜色取值（不是原始 DataFrame 的
    前 20 行）：抽样后的图表只暴露抽样后的点，否则表格与画面会对不上。
    ``points`` 是嵌入图表的点数（抽样后），``sampled`` 标记是否发生抽样。
    """
    safe_rows = [[_summary_cell(value) for value in row] for row in rows[:max_rows]]
    return {
        "columns": [str(column) for column in columns],
        "points": int(len(rows) if points is None else points),
        "sampled": bool(sampled),
        "rows": safe_rows,
    }


#: 数据表样式：默认折叠、表格自带滚动区，不改变图表原有的 100% 高度布局。
#: 暗色规则与既有图表主题脚本使用同一个 ``html[data-theme='dark']`` 约定。
_DATA_TABLE_STYLE = (
    "<style>"
    ".chart-data-table{margin:8px 24px 12px;font-size:12px;line-height:1.6;color:#4a4a52}"
    ".chart-data-table>summary{cursor:pointer;font-weight:600;color:#18181b;"
    "padding:4px 0;user-select:none}"
    ".chart-data-table>summary:focus-visible{outline:2px solid #18181b;outline-offset:2px}"
    ".chart-data-table-scroll{max-height:220px;overflow:auto;margin-top:6px}"
    ".chart-data-table table{border-collapse:collapse;width:100%}"
    ".chart-data-table caption{text-align:left;color:#606069;font-size:12px;"
    "padding:0 0 6px}"
    ".chart-data-table th,.chart-data-table td{border:1px solid #e4e4e7;"
    "padding:4px 8px;text-align:left;white-space:nowrap}"
    ".chart-data-table thead th{position:sticky;top:0;background:#f4f4f5;"
    "font-weight:600;z-index:1}"
    ".chart-data-table tbody tr:nth-child(even){background:#fafafa}"
    "html[data-theme='dark'] .chart-data-table{color:#b4b4be}"
    "html[data-theme='dark'] .chart-data-table>summary{color:#e4e4e7}"
    "html[data-theme='dark'] .chart-data-table th,"
    "html[data-theme='dark'] .chart-data-table td{border-color:#27272c}"
    "html[data-theme='dark'] .chart-data-table thead th{background:#18181c}"
    "html[data-theme='dark'] .chart-data-table tbody tr:nth-child(even){background:#141417}"
    "html[data-theme='dark'] .chart-data-table caption{color:#90909b}"
    "</style>"
)


def render_data_table_html(summary: dict[str, Any] | None) -> str:
    """把 ``data_summary`` 渲染成可访问的折叠表格（``<details>`` + ``<table>``）。

    - 默认折叠：不打断现有图表交互，展开才占用空间；
    - ``caption`` 与 ``scope="col"`` 给读屏软件完整的表结构；
    - 所有单元格与表头都经过 ``html.escape``，图片/脚本数据不会执行。
    """
    if not summary:
        return ""
    columns = list(summary.get("columns") or [])
    rows = list(summary.get("rows") or [])
    if not columns:
        return ""
    caption = f"图表数据表（前 {len(rows)} 行）"
    head = "".join(f'<th scope="col">{escape(str(column))}</th>' for column in columns)
    body = "".join(
        "<tr>"
        + "".join(
            f"<td>{escape('—' if value is None else str(value))}</td>"
            for value in row
        )
        + "</tr>"
        for row in rows
    )
    return (
        _DATA_TABLE_STYLE
        + '<details class="chart-data-table">'
        + f"<summary>{caption}</summary>"
        + '<div class="chart-data-table-scroll">'
        + f"<table><caption>{caption}</caption>"
        + f"<thead><tr>{head}</tr></thead>"
        + f"<tbody>{body}</tbody></table>"
        + "</div></details>"
    )


def _plotly_trace_values(trace: Any, axis: str) -> list[Any]:
    """读取 Plotly trace 某个轴的数据并转成 Python 列表（缺失时返回空表）。"""
    raw = getattr(trace, axis, None)
    if raw is None:
        return []
    try:
        return np.asarray(raw).tolist()
    except (TypeError, ValueError):
        try:
            return list(raw)
        except TypeError:
            return []


def _plotly_trace_colors(trace: Any, count: int) -> list[Any] | None:
    """取连续颜色维度的真实取值；分类着色的色板字符串不算数据。

    ``px.scatter_3d(color=数值列)`` 用单个 trace + ``marker.color`` 数组表达
    连续颜色；分类着色则拆成多个 trace、``marker.color`` 是调色板色值。
    前者返回数组（真实颜色值），后者返回 ``None``（让调用方用 trace.name）。
    """
    marker = getattr(trace, "marker", None)
    raw = getattr(marker, "color", None) if marker is not None else None
    if raw is None or isinstance(raw, str):
        return None
    try:
        values = list(raw)
    except TypeError:
        return None
    if len(values) != count or count == 0:
        return None
    strings = [value for value in values if isinstance(value, str)]
    if strings and all(
        value.startswith("#") or value.startswith("rgb") for value in strings
    ):
        return None
    return values


def scatter3d_data_summary(
    fig: Any,
    *,
    x: str,
    y: str,
    z: str,
    color: str | None,
    sampled: bool,
) -> dict[str, Any]:
    """从**实际绘制的** Plotly 3D 散点 figure 提取 ``data_summary``。

    调用时机在 HTML 嵌入抽样之后：抽样后的 figure 只含真正写给浏览器的点，
    表格里的 ``points`` 与画面一一对应。颜色列按 trace 还原——分类着色时
    每个 trace 是一个分组（``trace.name``），连续着色时取 ``marker.color``
    的真实数值。
    """
    columns = [x, y, z] + ([color] if color else [])
    rows: list[list[Any]] = []
    points = 0
    for trace in getattr(fig, "data", ()):  # type: ignore[union-attr]
        if getattr(trace, "type", "") != "scatter3d":
            continue
        xs = _plotly_trace_values(trace, "x")
        ys = _plotly_trace_values(trace, "y")
        zs = _plotly_trace_values(trace, "z")
        count = min(len(xs), len(ys), len(zs))
        points += count
        if not color:
            rows.extend([xs[index], ys[index], zs[index]] for index in range(count))
            continue
        colors = _plotly_trace_colors(trace, count)
        fallback = getattr(trace, "name", None)
        for index in range(count):
            color_value = colors[index] if colors is not None else fallback
            rows.append([xs[index], ys[index], zs[index], color_value])
    return build_data_summary(columns, rows, points=points, sampled=sampled)


def append_html_body_block(html_text: str, block: str) -> str:
    """把一段 HTML 插到完整文档的 ``</body>`` 之前（没有 body 时追加到末尾）。

    仅用于 Plotly 的内联 bundle 回退分支：该分支由 ``write_html`` 直接产出
    完整文档，无法走共享模板，但数据表仍必须出现在产物里。
    """
    if not block:
        return html_text
    index = html_text.lower().rfind("</body>")
    if index == -1:
        return html_text + block
    return html_text[:index] + block + html_text[index:]


def _render_plotly_html(
    *,
    title: str,
    script_src: str,
    div: str,
    interpretation_block: str = "",
    data_table: str = "",
    dark_script: str = "",
    full_page: bool = True,
) -> str:
    """Shared Plotly HTML template used by chart creation and editing paths.

    Both ``create_visualization`` (builder.py) and ``edit_chart`` (artifacts.py)
    use this helper to produce consistent HTML documents, avoiding duplicated
    template strings and CSS blocks.
    """
    style = (
        "html,body{width:100%;height:100%;margin:0;background:#ffffff;overflow:hidden;"
        "font-family:'Inter','IBM Plex Sans','Noto Sans SC',sans-serif}"
        ".plotly-graph-div{width:100% !important;height:100% !important;min-height:240px}"
        ".layout{display:flex;flex-direction:column;height:100%}"
        ".chart-wrap{flex:1;min-height:0}"
        ".plotly-interpretation{border-top:1px solid #e4e4e7;padding:14px 24px;background:#fafafa;"
        "font-size:13px;line-height:1.75;color:#4a4a52;max-height:160px;overflow-y:auto}"
        ".plotly-interpretation-title{font-size:12px;color:#606069;font-weight:600;"
        "margin-bottom:6px;letter-spacing:0.5px}"
        # 暗色模式：预写 data-theme='dark' 时首帧即呈曜石黑底，避免脚本执行前白屏闪动；
        # 数据解读卡片同步换肤（兼容 data-theme 与 prefers-color-scheme）。
        "html[data-theme='dark'],html[data-theme='dark'] body{background:#141417}"
        "html[data-theme='dark'] .plotly-interpretation{border-top-color:#27272c;"
        "background:#141417;color:#b4b4be}"
        "html[data-theme='dark'] .plotly-interpretation-title{color:#90909b}"
        "@media(prefers-color-scheme:dark){"
        "html:not([data-theme='light']) .plotly-interpretation{border-top-color:#27272c;"
        "background:#141417;color:#b4b4be}"
        "html:not([data-theme='light']) .plotly-interpretation-title{color:#90909b}"
        "}"
    )
    if full_page:
        body = (
            f"<div class='layout'><div class='chart-wrap'>{div}</div>"
            f"{interpretation_block}{data_table}</div>{dark_script}"
        )
    else:
        body = f"{div}{data_table}{dark_script}"
    return (
        "<!doctype html><html><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width,initial-scale=1'>"
        f"<title>{title}</title><script src='{script_src}'></script>"
        f"<style>{style}</style>"
        f"</head><body>{body}</body></html>"
    )

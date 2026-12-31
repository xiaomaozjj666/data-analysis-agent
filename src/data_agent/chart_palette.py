"""全局统一图表视觉色板（Single Source of Truth）。

设计依据（OKLCH 感知明度校准，与前端 ``tokens.css`` 纯中性黑白灰工作台完全融合）：
1. 亮色画布（``#ffffff``）上 10 组分类色严格控制在舒适的中低彩度区间
   （无荧光刺眼、无网页默认按钮蓝 ``#3B82F6``、无发脏土棕 ``#B45309``、无 AI 紫霓虹），
   色相间距均衡，单图多系列清晰可辨且长时间阅读不疲劳；
2. 暗色画布（``#141417``）提供 1 对 1 双射映射（``CHART_COLORS_DARK``），
   保持同一色相并统一提亮至高可读区间（对比度 ≥ 6.1:1），亮暗切换可无损还原；
3. Plotly 引擎、ECharts 引擎（含暗色换肤脚本）、大数据密度聚合视图以及全部展示演示包
   全部从本模块取色，彻底消除多套色板分裂。
"""

from __future__ import annotations

#: 亮色分类色板（10 色，主次有序：静谧钢蓝 → 雅致松青 → 温润陶红 → 建筑石板灰 → …）
CHART_COLORS_LIGHT: tuple[str, ...] = (
    "#2B5B84",  # 0 静谧钢蓝 (Steel Blue · 主锚点)
    "#2A8C82",  # 1 雅致松青 (Mineral Teal · 正向/第二主色)
    "#D16D52",  # 2 温润陶红 (Soft Terracotta · 暖色平衡)
    "#6B7A8C",  # 3 建筑石板灰 (Cool Slate · 衔接纯中性 UI 外壳)
    "#C89B3C",  # 4 哑光琥珀金 (Muted Gold · 提示/第五序)
    "#9E5A78",  # 5 柔雾梅红 (Dusty Berry · 克制浆果色)
    "#6E9060",  # 6 柔灰橄榄 (Botanical Sage · 自然绿)
    "#4A8BA8",  # 7 冰川湖蓝 (Glacier Blue · 轻盈蓝青)
    "#8C7A6B",  # 8 暖岩陶灰 (Warm Taupe · 暖中性衬托)
    "#94A3B3",  # 9 雾银灰 (Silver Mist · 次要/其他项)
)

#: 暗色分类色板（与 ``CHART_COLORS_LIGHT`` 严格一一对应双射，适配 #141417 曜石画布）
CHART_COLORS_DARK: tuple[str, ...] = (
    "#6CA4D6",  # 0 浅钢蓝
    "#5AC2B7",  # 1 浅松青
    "#E58E75",  # 2 浅陶红
    "#7E8FA3",  # 3 克制石板灰（暗底保持视觉退后，不抢主色风头）
    "#E2BC6B",  # 4 浅香槟金
    "#CA8AA6",  # 5 浅雾梅红
    "#98BA8A",  # 6 浅橄榄绿
    "#7CC0DC",  # 7 浅冰川蓝
    "#B5A495",  # 8 浅暖岩灰
    "#5B697B",  # 9 暗石板灰（次要/基准对比柱，避免暗色下反客为主过亮）
)

#: 语义信号色（仅用于真实语义：正向增益、风险/异常/负向、警示、中性锚点）
SEMANTIC_POSITIVE_LIGHT = "#2A8C82"
SEMANTIC_POSITIVE_DARK = "#5AC2B7"
SEMANTIC_NEGATIVE_LIGHT = "#C84B52"
SEMANTIC_NEGATIVE_DARK = "#E3747A"
SEMANTIC_WARNING_LIGHT = "#C89B3C"
SEMANTIC_WARNING_DARK = "#E2BC6B"
SEMANTIC_NEUTRAL_LIGHT = "#27272A"
SEMANTIC_NEUTRAL_DARK = "#E4E4E7"
SEMANTIC_MUTED_LIGHT = "#6B7A8C"
SEMANTIC_MUTED_DARK = "#9AA8BA"

#: 连续单色阶（热力图、地理分级、漏斗等）
SEQUENTIAL_STEEL_LIGHT: tuple[str, ...] = (
    "#F1F5F9",
    "#CBD8E6",
    "#8FB0CE",
    "#4E7FA8",
    "#224B70",
)
SEQUENTIAL_STEEL_DARK: tuple[str, ...] = (
    "#1B1F26",
    "#273C52",
    "#3B6285",
    "#6092BE",
    "#9CC5E8",
)
SEQUENTIAL_TEAL_LIGHT: tuple[str, ...] = (
    "#EFF7F6",
    "#BFE0DC",
    "#7BBDB6",
    "#3E928A",
    "#1C5C57",
)
SEQUENTIAL_TEAL_DARK: tuple[str, ...] = (
    "#181D20",
    "#1D3838",
    "#265C59",
    "#3B948D",
    "#6ED1C7",
)
SEQUENTIAL_WARM_LIGHT: tuple[str, ...] = (
    "#FAF5F2",
    "#F1D4C8",
    "#E3A792",
    "#D16D52",
    "#A84436",
)
SEQUENTIAL_WARM_DARK: tuple[str, ...] = (
    "#1F1A1B",
    "#3E2625",
    "#6F3933",
    "#B35A49",
    "#E88E76",
)

#: 发散双色阶（相关性矩阵等：负=静谧钢蓝 ↔ 0=中性微灰 ↔ 正=克制绯红）
DIVERGING_CORR_LIGHT: tuple[str, ...] = (
    "#2B5B84",
    "#6492B8",
    "#B9D1E4",
    "#F4F4F5",
    "#E9B9B6",
    "#D98283",
    "#B84A52",
)
DIVERGING_CORR_DARK: tuple[str, ...] = (
    "#6CA4D6",
    "#4D7DA8",
    "#35495C",
    "#23252B",
    "#5C393D",
    "#9E555C",
    "#E07A80",
)

#: 3D 连续曲面色标（建筑深钢蓝 → 松青 → 柔雾青绿，无荧光彩虹）
SURFACE_3D_LIGHT: tuple[tuple[float, str], ...] = (
    (0.0, "#1F3B54"),
    (0.28, "#2B5B84"),
    (0.55, "#3E8493"),
    (0.80, "#66AE9F"),
    (1.0, "#B8DEC9"),
)

#: 3D 工艺良率语义地形色标（柔陶赤失控低谷 → 暖雾灰临界过渡 → 静谧钢蓝 → 矿物松青高地）
SURFACE_3D_YIELD: tuple[tuple[float, str], ...] = (
    (0.00, "#B85349"),
    (0.24, "#D48B74"),
    (0.46, "#C5CFD9"),
    (0.68, "#4E84A2"),
    (0.86, "#2E8A82"),
    (1.00, "#7AC7B8"),
)

#: 3D 风险/碳排放连续色标（低值经济钢蓝 → 雾银 → 高值陶红/绯红预警）
SURFACE_3D_RISK: tuple[tuple[float, str], ...] = (
    (0.0, "#2B5B84"),
    (0.32, "#5482A6"),
    (0.58, "#94A3B3"),
    (0.78, "#DFC29B"),
    (0.90, "#D16D52"),
    (1.0, "#B84A52"),
)

#: 大数据点云密度视图 7 档单调色板（浅底由浅到深，暗底由暗到亮，呼应主色静谧钢蓝）
DENSITY_BAND_COLORS_LIGHT: tuple[str, ...] = (
    "#E6EEF5",
    "#C7DAEA",
    "#9EBCD8",
    "#749DC2",
    "#4E7FA8",
    "#34658E",
    "#1F486B",
)
DENSITY_BAND_COLORS_DARK: tuple[str, ...] = (
    "#1E2733",
    "#273B4F",
    "#335370",
    "#436E94",
    "#598DB8",
    "#79AED6",
    "#A7D1EE",
)


def hex_to_rgba_prefix(hex_color: str) -> str:
    """将 ``#RRGGBB`` 转为 ECharts 换肤脚本使用的 ``rgba(r,g,b,`` 前缀。"""
    h = hex_color.lstrip("#")
    r, g, b = int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)
    return f"rgba({r},{g},{b},"

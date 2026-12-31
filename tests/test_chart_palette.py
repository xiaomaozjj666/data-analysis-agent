"""全局图表色板（chart_palette.py）与双引擎/换肤脚本一致性测试。"""

from __future__ import annotations

from data_agent.chart_palette import (
    CHART_COLORS_DARK,
    CHART_COLORS_LIGHT,
    DENSITY_BAND_COLORS_DARK,
    DENSITY_BAND_COLORS_LIGHT,
    DIVERGING_CORR_DARK,
    DIVERGING_CORR_LIGHT,
    SEMANTIC_NEGATIVE_DARK,
    SEMANTIC_NEGATIVE_LIGHT,
    SEQUENTIAL_STEEL_DARK,
    SEQUENTIAL_STEEL_LIGHT,
    SEQUENTIAL_TEAL_DARK,
    SEQUENTIAL_TEAL_LIGHT,
    SEQUENTIAL_WARM_DARK,
    SEQUENTIAL_WARM_LIGHT,
    SURFACE_3D_YIELD,
    hex_to_rgba_prefix,
)
from data_agent.density import DENSITY_BAND_COLORS_DARK as DENSITY_DARK
from data_agent.density import DENSITY_BAND_COLORS_LIGHT as DENSITY_LIGHT
from data_agent.echarts_constants import _ECHARTS_DARK_MODE_SCRIPT, _ECHARTS_PALETTE
from data_agent.tools._plotly_render import _CHART_COLORS, _PLOTLY_DARK_MODE_SCRIPT


def test_unified_palette_bijection_and_engine_sync() -> None:
    assert _ECHARTS_PALETTE is _CHART_COLORS
    assert tuple(_CHART_COLORS) == CHART_COLORS_LIGHT
    assert len(CHART_COLORS_LIGHT) == len(CHART_COLORS_DARK) == 10
    assert len(set(CHART_COLORS_LIGHT)) == 10
    assert len(set(CHART_COLORS_DARK)) == 10
    assert set(c.lower() for c in CHART_COLORS_LIGHT).isdisjoint(
        c.lower() for c in CHART_COLORS_DARK
    )


def test_echarts_dark_script_matches_unified_palette() -> None:
    for light_hex, dark_hex in zip(
        (*CHART_COLORS_LIGHT, SEMANTIC_NEGATIVE_LIGHT),
        (*CHART_COLORS_DARK, SEMANTIC_NEGATIVE_DARK),
        strict=True,
    ):
        assert light_hex.lower() in _ECHARTS_DARK_MODE_SCRIPT
        assert dark_hex.lower() in _ECHARTS_DARK_MODE_SCRIPT
        assert hex_to_rgba_prefix(light_hex) in _ECHARTS_DARK_MODE_SCRIPT
        assert hex_to_rgba_prefix(dark_hex) in _ECHARTS_DARK_MODE_SCRIPT
    assert SEQUENTIAL_TEAL_DARK[-1] in _ECHARTS_DARK_MODE_SCRIPT
    assert SEQUENTIAL_WARM_DARK[-1] in _ECHARTS_DARK_MODE_SCRIPT
    assert "_pickDarkVisualMapScale" in _ECHARTS_DARK_MODE_SCRIPT


def test_plotly_dark_script_matches_unified_palette() -> None:
    for light_hex, dark_hex in zip(
        (*CHART_COLORS_LIGHT, SEMANTIC_NEGATIVE_LIGHT),
        (*CHART_COLORS_DARK, SEMANTIC_NEGATIVE_DARK),
        strict=True,
    ):
        assert light_hex.lower() in _PLOTLY_DARK_MODE_SCRIPT
        assert dark_hex.lower() in _PLOTLY_DARK_MODE_SCRIPT
    assert ".plotly-interpretation" in _PLOTLY_DARK_MODE_SCRIPT
    assert "theme_colorscales" in _PLOTLY_DARK_MODE_SCRIPT


def test_density_and_continuous_scales_come_from_single_source() -> None:
    assert DENSITY_LIGHT == DENSITY_BAND_COLORS_LIGHT
    assert DENSITY_DARK == DENSITY_BAND_COLORS_DARK
    assert len(SEQUENTIAL_STEEL_LIGHT) == len(SEQUENTIAL_STEEL_DARK) == 5
    assert len(SEQUENTIAL_TEAL_LIGHT) == len(SEQUENTIAL_TEAL_DARK) == 5
    assert len(SEQUENTIAL_WARM_LIGHT) == len(SEQUENTIAL_WARM_DARK) == 5
    assert len(DIVERGING_CORR_LIGHT) == len(DIVERGING_CORR_DARK) == 7
    assert len(SURFACE_3D_YIELD) >= 5


def test_dark_mode_scripts_cover_heatmap_lum_markline_and_geo_roundtrip() -> None:
    assert "_scaleLumAt" in _ECHARTS_DARK_MODE_SCRIPT
    assert "c <= 0.03928 ? c / 12.92 : Math.pow((c + 0.055) / 1.055, 2.4)" in _ECHARTS_DARK_MODE_SCRIPT
    assert "cellLum >= 0.188" in _ECHARTS_DARK_MODE_SCRIPT
    assert "cellLum >= 0.34" not in _ECHARTS_DARK_MODE_SCRIPT
    assert "skipDataKey" in _ECHARTS_DARK_MODE_SCRIPT
    assert "s.type === 'sunburst'" in _ECHARTS_DARK_MODE_SCRIPT
    assert "landcolor:" in _PLOTLY_DARK_MODE_SCRIPT
    assert "oceancolor:" in _PLOTLY_DARK_MODE_SCRIPT
    assert "geoLight.landcolor" in _PLOTLY_DARK_MODE_SCRIPT
    assert "#3b4758" in _PLOTLY_DARK_MODE_SCRIPT


def test_plotly_dark_script_batches_trace_mutations_and_runs_immediately() -> None:
    """applyTheme 批量原地修改 trace 颜色与热力图色标后仅调用一次 Plotly.redraw，并在 DOM 就绪时立即生效。"""
    # 截取 _PLOTLY_DARK_MODE_SCRIPT 中 applyTheme 段落（排除尾部 _PLOTLY_GL_REFRESH_SCRIPT）
    theme_section = _PLOTLY_DARK_MODE_SCRIPT.split("/*gl-refresh-fix*/")[0]
    assert "Plotly.restyle" not in theme_section
    assert "__lightTraceColors" in theme_section
    assert "anyTraceMutated" in theme_section
    assert "Plotly.redraw(plotEl)" in theme_section
    assert theme_section.index("Plotly.relayout(plotEl, update)") < theme_section.index(
        "Plotly.redraw(plotEl)"
    )
    assert "setTimeout(applyTheme, 100)" not in theme_section
    assert "document.readyState !== 'loading'" in theme_section
    assert "DOMContentLoaded" in theme_section
    assert "window.addEventListener('load', applyTheme)" in theme_section
    assert "_themeRetries" in theme_section

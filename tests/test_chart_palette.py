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

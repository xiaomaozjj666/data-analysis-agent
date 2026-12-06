"""Unit tests verifying machine-actionable ``Fix:`` directives in chart validation and sandbox errors."""

from __future__ import annotations

import pandas as pd
import plotly.graph_objects as go
import pytest

from data_agent.render.dispatch import _build_echarts_option
from data_agent.tools._charts.validate import (
    _checked_columns,
    _ensure_echarts_series_has_data,
    _ensure_plotly_fig_has_data,
    _numeric_columns,
    _validate_chart_semantics,
)
from data_agent.tools._sandbox import _raise_child_error


def test_checked_columns_emits_closest_match_and_fallback_fix() -> None:
    df = pd.DataFrame({"sales": [1, 2], "region": ["A", "B"], "profit": [0.1, 0.2]})

    with pytest.raises(ValueError) as close_exc:
        _checked_columns(df, ["salez"])
    msg = str(close_exc.value)
    assert "列不存在：['salez']" in msg
    assert "可用列：['sales', 'region', 'profit']" in msg
    assert "Fix: replace 'salez' -> 'sales'" in msg

    with pytest.raises(ValueError) as far_exc:
        _checked_columns(df, ["zzz_unknown"])
    far_msg = str(far_exc.value)
    assert "列不存在：['zzz_unknown']" in far_msg
    assert "Fix: choose existing column(s)" in far_msg


def test_empty_figure_and_series_guards_emit_valid_chart_types_fix() -> None:
    with pytest.raises(ValueError) as plotly_exc:
        _ensure_plotly_fig_has_data(go.Figure(), "scatter")
    msg = str(plotly_exc.value)
    assert "图表数据为空（scatter）" in msg
    assert "Fix:" in msg
    assert "bar" in msg and "histogram" in msg

    with pytest.raises(ValueError) as echarts_exc:
        _ensure_echarts_series_has_data({"series": [{"type": "bar", "data": []}]}, "bar")
    e_msg = str(echarts_exc.value)
    assert "图表数据为空（bar）" in e_msg
    assert "Fix:" in e_msg
    assert "scatter" in e_msg


def test_numeric_columns_fix_mentions_numeric_candidates_or_to_numeric() -> None:
    mixed_df = pd.DataFrame({"label": ["a", "b"], "amount": [10.0, 20.0]})
    with pytest.raises(ValueError) as mixed_exc:
        _numeric_columns(mixed_df, ["label"])
    mixed_msg = str(mixed_exc.value)
    assert "没有可用于该操作的数值列。" in mixed_msg
    assert "Fix: pass numeric column(s) from ['amount']" in mixed_msg
    assert "pd.to_numeric" in mixed_msg

    text_only_df = pd.DataFrame({"label": ["a", "b"], "group": ["x", "y"]})
    with pytest.raises(ValueError) as text_exc:
        _numeric_columns(text_only_df)
    text_msg = str(text_exc.value)
    assert "没有可用于该操作的数值列。" in text_msg
    assert "Fix: convert numeric-looking text columns" in text_msg
    assert "pd.to_numeric" in text_msg


def test_validate_chart_semantics_emits_fix_for_constant_id_and_cardinality() -> None:
    df = pd.DataFrame(
        {
            "const_col": ["same"] * 40,
            "user_id": [f"U{i:04d}" for i in range(40)],
            "region": ["华东", "华南", "华北", "西南"] * 10,
            "sales": list(range(40)),
        }
    )

    # Constant column with informative alternative suggestions.
    with pytest.raises(ValueError) as const_exc:
        _validate_chart_semantics(df, chart_type="bar", x="const_col", y="sales")
    assert "只有一个取值" in str(const_exc.value)
    assert "Fix: replace x='const_col'" in str(const_exc.value)
    assert "region" in str(const_exc.value)

    # Constant column when no alternative varying column exists.
    all_const = pd.DataFrame({"only": [1, 1, 1]})
    with pytest.raises(ValueError) as all_const_exc:
        _validate_chart_semantics(all_const, chart_type="bar", x="only")
    assert "Fix: remove overly narrow filters" in str(all_const_exc.value)

    # Identifier column.
    with pytest.raises(ValueError) as id_exc:
        _validate_chart_semantics(df, chart_type="bar", x="user_id", y="sales")
    assert "疑似标识符列" in str(id_exc.value)
    assert "Fix: replace x='user_id'" in str(id_exc.value)
    assert "aggregation='count'" in str(id_exc.value)

    # High-cardinality pie, bar, heatmap (x & y), color, path_columns.
    many_df = pd.DataFrame(
        {
            "cat_many": [f"C{i}" for i in range(70)] * 2,
            "cat_small": ["A", "B"] * 70,
            "val": list(range(140)),
        }
    )
    with pytest.raises(ValueError) as pie_exc:
        _validate_chart_semantics(many_df, chart_type="pie", x="cat_many", values="val")
    assert "Fix: pass top_n=10" in str(pie_exc.value)

    with pytest.raises(ValueError) as bar_exc:
        _validate_chart_semantics(many_df, chart_type="bar", x="cat_many", y="val")
    assert "Fix: pass top_n=15" in str(bar_exc.value)

    with pytest.raises(ValueError) as hm_x_exc:
        _validate_chart_semantics(many_df, chart_type="heatmap", x="cat_many", y="cat_small", values="val")
    assert "Fix: pass top_n=20" in str(hm_x_exc.value)

    with pytest.raises(ValueError) as hm_y_exc:
        _validate_chart_semantics(many_df, chart_type="heatmap", x="cat_small", y="cat_many", values="val")
    assert "Fix: replace y='cat_many'" in str(hm_y_exc.value)

    with pytest.raises(ValueError) as color_exc:
        _validate_chart_semantics(many_df, chart_type="bar", x="cat_small", y="val", color="cat_many")
    assert "Fix: omit color or switch color" in str(color_exc.value)

    with pytest.raises(ValueError) as path_exc:
        _validate_chart_semantics(many_df, chart_type="sunburst", path_columns=["cat_many"], values="val")
    assert "Fix: replace 'cat_many' in path_columns" in str(path_exc.value)


def test_echarts_unsupported_chart_type_lists_valid_choices_in_fix() -> None:
    df = pd.DataFrame({"x": ["a", "b"], "y": [1, 2]})
    with pytest.raises(ValueError) as exc_info:
        _build_echarts_option(
            df,
            chart_type="radar_unknown",
            x="x",
            y="y",
            color=None,
            z=None,
            size=None,
            values=None,
            path_columns=None,
            dimensions=None,
            aggregation="none",
            title="t",
            bins=10,
        )
    msg = str(exc_info.value)
    assert "ECharts 引擎暂不支持图表类型：radar_unknown" in msg
    assert "Fix: choose chart_type from [" in msg
    assert "bar" in msg and "line" in msg


def test_sandbox_raise_child_error_emits_targeted_fix_directives() -> None:
    # 1) KeyError with fuzzy column match
    with pytest.raises(KeyError) as key_exc:
        _raise_child_error(
            {
                "exc_type": "KeyError",
                "message": "'revenu'",
                "line_no": 2,
                "code_line": "result = df['revenu'].sum()",
            },
            available_columns=["revenue", "region"],
        )
    assert "Fix: replace 'revenu' with 'revenue'" in str(key_exc.value)

    # 2) KeyError without fuzzy match (lists available columns)
    with pytest.raises(KeyError) as far_key_exc:
        _raise_child_error(
            {"exc_type": "KeyError", "message": "'zzz'"},
            available_columns=["revenue", "region"],
        )
    assert "Fix: use an existing column from ['revenue', 'region']" in str(far_key_exc.value)

    # 3) KeyError with no columns provided
    with pytest.raises(KeyError) as no_col_exc:
        _raise_child_error({"exc_type": "KeyError", "message": "'missing'"})
    assert "Fix: guard missing keys with .get()" in str(no_col_exc.value)

    # 4) Numeric casting / mixed dtype TypeError & ValueError
    with pytest.raises(ValueError) as cast_exc:
        _raise_child_error(
            {"exc_type": "ValueError", "message": "could not convert string to float: 'N/A'"}
        )
    assert "Fix: safely cast values with pd.to_numeric" in str(cast_exc.value)

    with pytest.raises(TypeError) as type_exc:
        _raise_child_error(
            {"exc_type": "TypeError", "message": "unsupported operand type(s) for +: 'int' and 'str'"}
        )
    assert "pd.to_numeric" in str(type_exc.value)

    # 5) ZeroDivisionError
    with pytest.raises(ZeroDivisionError) as zero_exc:
        _raise_child_error({"exc_type": "ZeroDivisionError", "message": "division by zero"})
    assert "Fix: guard zero/null denominators" in str(zero_exc.value)

    # 6) IndexError, AttributeError, ImportError, SyntaxError, fallback RuntimeError
    with pytest.raises(IndexError) as idx_exc:
        _raise_child_error({"exc_type": "IndexError", "message": "single positional indexer is out-of-bounds"})
    assert "Fix: check len(df) > 0" in str(idx_exc.value)

    with pytest.raises(AttributeError) as attr_exc:
        _raise_child_error({"exc_type": "AttributeError", "message": "'Series' object has no attribute 'foo'"})
    assert "Fix: verify the object type" in str(attr_exc.value)

    with pytest.raises(ImportError) as imp_exc:
        _raise_child_error({"exc_type": "ImportError", "message": "No module named 'requests'"})
    assert "Fix: use pre-imported df/pd/np" in str(imp_exc.value)

    with pytest.raises(RuntimeError) as syn_exc:
        _raise_child_error({"exc_type": "SyntaxError", "message": "invalid syntax", "line_no": 3})
    assert "Fix: correct the Python syntax" in str(syn_exc.value)

    with pytest.raises(RuntimeError) as fb_exc:
        _raise_child_error({"exc_type": "RuntimeError", "message": "unexpected computation failure"})
    assert "Fix: inspect df.dtypes and missing values" in str(fb_exc.value)

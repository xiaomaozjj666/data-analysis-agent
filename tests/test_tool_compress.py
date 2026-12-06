"""Unit and integration tests for structure-aware tool output compression."""

from __future__ import annotations

import json

import pandas as pd
import pytest
from langchain_core.messages import ToolMessage

from data_agent.tool_compress import (
    CompressedOutput,
    compress_tool_output,
    is_critical_line,
)


def test_passthrough_keeps_small_outputs_untouched():
    small = "status=ok rows=12"
    result = compress_tool_output(small, max_chars=200)
    assert isinstance(result, CompressedOutput)
    assert result.text == small
    assert result.original_chars == len(small)
    assert result.compressed_chars == len(small)
    assert result.saved_ratio == 0.0
    assert result.strategy == "passthrough"
    assert result.preserved_error_lines == 0


def test_passthrough_counts_critical_lines_and_empty_input():
    empty = compress_tool_output("", max_chars=100)
    assert empty.text == ""
    assert empty.saved_ratio == 0.0
    assert empty.preserved_error_lines == 0

    err = "INFO boot\nERROR: database unavailable\nWARNING: retrying"
    res = compress_tool_output(err, max_chars=500)
    assert res.text == err
    assert res.strategy == "passthrough"
    assert res.preserved_error_lines == 2


def test_invalid_max_chars_rejected():
    with pytest.raises(ValueError, match="max_chars"):
        compress_tool_output("abc", max_chars=0)
    with pytest.raises(ValueError, match="max_chars"):
        compress_tool_output("abc", max_chars=-5)


def test_compress_json_array_of_dicts_with_schema_stats_outliers_and_errors():
    rows = []
    for i in range(120):
        rows.append(
            {
                "id": i,
                "region": f"region_{i % 5}",
                "sales": 100.0 + (i % 10),
                "active": i % 2 == 0,
                "note": None if i % 7 == 0 else "normal",
                "tags": ["a"],
                "meta": {"v": 1},
                "status": "ok",
                "error": None,
            }
        )
    # Inject a numeric IQR outlier and an explicit error row in the middle.
    rows[45]["sales"] = 99_999.5
    rows[60]["status"] = "ERROR"
    rows[60]["error"] = "FATAL: negative inventory on SKU-42"
    rows[75]["note"] = "WARNING: NaN value in upstream feed"

    raw = json.dumps(rows, ensure_ascii=False)
    assert len(raw) > 5_000

    out = compress_tool_output(raw, max_chars=2_800)
    # Deterministic on repeated invocations.
    assert compress_tool_output(raw, max_chars=2_800) == out

    assert out.strategy == "json_array"
    assert out.original_chars == len(raw)
    assert out.compressed_chars == len(out.text)
    assert out.compressed_chars <= 2_800
    assert out.saved_ratio > 0.5
    assert out.preserved_error_lines >= 2

    parsed = json.loads(out.text)
    assert parsed["_compressed"] is True
    assert parsed["total_rows"] == 120
    kept_count = len(parsed["head"]) + len(parsed["tail"]) + len(parsed["notable_rows"])
    assert parsed["omitted_rows"] == 120 - kept_count
    assert "int" in parsed["schema"]["id"]
    assert "bool" in parsed["schema"]["active"]
    assert "null" in parsed["schema"]["note"]
    assert "list" in parsed["schema"]["tags"]
    assert "dict" in parsed["schema"]["meta"]
    assert parsed["numeric_summary"]["sales"]["max"] == 99_999.5

    notable_indices = {item["index"]: item for item in parsed["notable_rows"]}
    assert 60 in notable_indices
    assert notable_indices[60]["reason"] == "error"
    assert notable_indices[60]["row"]["error"] == "FATAL: negative inventory on SKU-42"
    assert 75 in notable_indices
    assert 45 in notable_indices
    assert notable_indices[45]["reason"] == "outlier:sales"


def test_compress_json_array_constant_column_zscore_outlier():
    rows = [{"id": i, "val": 10.0, "label": "normal_item_value_padding"} for i in range(60)]
    rows[30]["val"] = 5_000.0
    raw = json.dumps(rows)

    out = compress_tool_output(raw, max_chars=1_400)
    assert out.strategy == "json_array"
    parsed = json.loads(out.text)
    notable_by_idx = {item["index"]: item for item in parsed["notable_rows"]}
    assert 30 in notable_by_idx
    assert notable_by_idx[30]["reason"] == "outlier:val"


def test_compress_json_array_non_finite_error_and_tight_budget_fallback():
    rows = [{"id": i, "msg": "ok", "payload": "z" * 400} for i in range(10)]
    raw = json.dumps(rows)
    # Budget too small for even 1 full row JSON envelope -> clean head_tail fallback.
    out = compress_tool_output(raw, max_chars=180)
    assert out.strategy == "head_tail"
    assert out.compressed_chars <= 180

    # Non-dict JSON array and broken JSON starting with "[" fall back cleanly.
    raw_ints = json.dumps(list(range(1_000)))
    out_ints = compress_tool_output(raw_ints, max_chars=200)
    assert out_ints.strategy == "head_tail"
    assert out_ints.compressed_chars <= 200

    broken_json = "[" + ("abc," * 500)
    out_broken = compress_tool_output(broken_json, max_chars=200)
    assert out_broken.compressed_chars <= 200


def test_compress_json_object_with_dict_array_matrix_and_log_stdout():
    groupby_payload = {
        "status": "ok",
        "method": "groupby",
        "row_count": 100,
        "groups": [
            {"region": f"R{i:03d}", "sales": 500.0 + i, "error": "ERROR: bad row" if i == 50 else "ok"}
            for i in range(100)
        ],
    }
    raw_gb = json.dumps(groupby_payload, ensure_ascii=False)
    out_gb = compress_tool_output(raw_gb, max_chars=2_000)
    assert out_gb.strategy == "json_object"
    assert out_gb.compressed_chars <= 2_000
    parsed_gb = json.loads(out_gb.text)
    assert parsed_gb["status"] == "ok"
    assert parsed_gb["row_count"] == 100
    assert parsed_gb["groups"]["total_rows"] == 100
    assert out_gb.preserved_error_lines >= 1

    # Tabular list-of-lists payload (like query_database output).
    sql_rows = [[i, f"cust_{i}", 10.0 + (i % 4), "ok"] for i in range(100)]
    sql_rows[40] = [40, "cust_40", 99_999.0, "ok"]
    sql_rows[55] = [55, "cust_55", 12.0, "WARNING: null discount NaN"]
    sql_payload = {
        "status": "ok",
        "columns": ["id", "customer", "amount", "note"],
        "rows": sql_rows,
        "row_count": 100,
    }
    raw_sql = json.dumps(sql_payload, ensure_ascii=False)
    out_sql = compress_tool_output(raw_sql, max_chars=1_800)
    assert out_sql.strategy == "json_object"
    assert out_sql.compressed_chars <= 1_800
    parsed_sql = json.loads(out_sql.text)
    assert parsed_sql["rows"]["total_rows"] == 100
    notable_sql = {item["index"]: item for item in parsed_sql["rows"]["notable_rows"]}
    assert 55 in notable_sql
    assert 40 in notable_sql
    assert notable_sql[40]["reason"] == "outlier:amount"

    # JSON object wrapping a huge log string (like run_python_code stdout).
    log_lines = ["INFO processing chunk 1"] * 80 + ["ERROR: division by zero at row 81"] + ["INFO done"] * 40
    sandbox_payload = {"status": "ok", "result": 42, "stdout": "\n".join(log_lines)}
    raw_sb = json.dumps(sandbox_payload, ensure_ascii=False)
    out_sb = compress_tool_output(raw_sb, max_chars=800)
    assert out_sb.strategy == "json_object"
    assert out_sb.compressed_chars <= 800
    parsed_sb = json.loads(out_sb.text)
    assert "ERROR: division by zero at row 81" in parsed_sb["stdout"]
    assert "[repeated " in parsed_sb["stdout"]

    # When JSON object cannot fit an ultra-tiny budget, gracefully falls back.
    tiny = compress_tool_output(raw_gb, max_chars=120)
    assert tiny.compressed_chars <= 120

    # Non-finite float in JSON (allow_nan=True in Python json.loads) & numeric nulls.
    nan_rows = [
        {"id": i, "metric": None if i == 10 else (float("nan") if i == 25 else 5.0 + i), "p": "x" * 30}
        for i in range(40)
    ]
    raw_nan = json.dumps(nan_rows, allow_nan=True)
    out_nan = compress_tool_output(raw_nan, max_chars=1_400)
    assert out_nan.strategy == "json_array"
    parsed_nan = json.loads(out_nan.text)
    assert parsed_nan["numeric_summary"]["metric"]["nulls"] == 1
    assert any(item["index"] == 25 and item["reason"] == "error" for item in parsed_nan["notable_rows"])

    # Matrix with NaN row and tight budget fallback.
    nan_matrix = {"rows": [[i, float("nan") if i == 15 else 1.0, "y" * 200] for i in range(25)]}
    raw_nm = json.dumps(nan_matrix, allow_nan=True)
    out_nm = compress_tool_output(raw_nm, max_chars=1_200)
    assert out_nm.strategy == "json_object"
    assert out_nm.preserved_error_lines >= 1
    out_nm_tiny = compress_tool_output(raw_nm, max_chars=260)
    assert out_nm_tiny.compressed_chars <= 260


def test_line_fold_exact_duplicates_and_byte_for_byte_error_preservation():
    critical_lines = [
        "Traceback (most recent call last):",
        '  File "pipeline.py", line 88, in transform',
        "ValueError: could not convert string to float: 'NaN'",
        "FATAL: worker aborted cleanly",
        "ERROR: checksum mismatch on partition 7",
        "WARNING: 18% missing values detected",
        "row=42 value=NaN anomaly detected",
    ]
    lines = (
        ["INFO heartbeat ok"] * 25
        + critical_lines[:3]
        + ["INFO heartbeat ok"] * 30
        + critical_lines[3:]
        + ["INFO heartbeat ok"] * 20
    )
    raw = "\n".join(lines)
    out = compress_tool_output(raw, max_chars=800)
    assert out.strategy == "line_fold"
    assert out.compressed_chars <= 800
    assert out.saved_ratio > 0.4
    assert out.preserved_error_lines == len(critical_lines)
    assert "... [repeated 24 lines] ..." in out.text
    assert "... [repeated 29 lines] ..." in out.text
    assert "... [repeated 19 lines] ..." in out.text

    out_lines = out.text.splitlines()
    for crit in critical_lines:
        assert crit in out_lines, f"critical line must be preserved byte-for-byte: {crit}"


def test_line_fold_structural_log_and_table_templates():
    lines = [
        "2026-12-01 10:00:01 INFO processed order_id=1001 amount=120.50 hex=0x0a1b",
        "2026-12-01 10:00:02 INFO processed order_id=1002 amount=240.00 hex=0x0a1c",
        "2026-12-01 10:00:03 INFO processed order_id=1003 amount=310.75 hex=0x0a1d",
        "2026-12-01 10:00:04 INFO processed order_id=1004 amount=415.20 hex=0x0a1e",
        "2026-12-01 10:00:05 INFO processed order_id=1005 amount=512.00 hex=0x0a1f",
        "2026-12-01 10:00:06 INFO processed order_id=1006 amount=620.10 hex=0x0a20",
        "2026-12-01 10:00:07 WARNING outlier amount=999999.00 on order_id=1007",
        "2026-12-01 10:00:08 INFO processed order_id=1008 amount=110.00 hex=0x0a21",
        "2026-12-01 10:00:09 INFO processed order_id=1009 amount=130.00 hex=0x0a22",
    ]
    raw = "\n".join(lines)
    out = compress_tool_output(raw, max_chars=520)
    assert out.strategy == "line_fold"
    assert out.compressed_chars <= 520
    assert "... [repeated 4 lines] ..." in out.text
    # First and last lines of the template run stay visible.
    assert lines[0] in out.text
    assert lines[5] in out.text
    # Critical line preserved byte-for-byte.
    assert lines[6] in out.text.splitlines()
    # Short run (2 lines) at the end is NOT folded.
    assert lines[7] in out.text and lines[8] in out.text


def test_head_tail_fallback_preserves_middle_diagnostics_and_handles_edge_cases():
    # Unique prose lines (cannot be folded) with buried diagnostics.
    lines = [f"Paragraph {i}: unique analytical commentary token_{i * 17} alpha_{i * 31}." for i in range(80)]
    lines[35] = "ERROR: regression matrix is singular on column net_margin"
    lines[40] = "WARNING: high leverage outlier observed at row 312"
    raw = "\n".join(lines)

    out = compress_tool_output(raw, max_chars=900)
    assert out.strategy == "head_tail"
    assert out.compressed_chars <= 900
    assert out.saved_ratio > 0.7
    assert out.preserved_error_lines == 2
    assert lines[0] in out.text
    assert lines[-1] in out.text
    assert lines[35] in out.text.splitlines()
    assert lines[40] in out.text.splitlines()
    assert "omitted" in out.text

    # Prose without errors.
    clean_lines = [f"Unique line number {i} with distinct words w{i}x{i * 3}." for i in range(60)]
    clean_out = compress_tool_output("\n".join(clean_lines), max_chars=500)
    assert clean_out.strategy == "head_tail"
    assert clean_out.compressed_chars <= 500
    assert clean_out.preserved_error_lines == 0
    assert "... [omitted " in clean_out.text

    # Folded text that STILL exceeds budget transitions to head_tail cleanly.
    flat_lines: list[str] = []
    for i in range(30):
        flat_lines.extend(["INFO repeat"] * 6)
        flat_lines.append(f"Unique section {i} details {'abcd' * 15} id_{i}")
    out_still_big = compress_tool_output("\n".join(flat_lines), max_chars=600)
    assert out_still_big.strategy == "head_tail"
    assert out_still_big.compressed_chars <= 600
    assert out_still_big.original_chars == len("\n".join(flat_lines))

    # Critical line already in head (covered) + another in middle both counted cleanly.
    covered_lines = ["ERROR: startup failure"] + [
        f"Body line {i} unique_token_{i * 19} payload_{i * 23}" for i in range(60)
    ]
    covered_lines[30] = "WARNING: mid-stream anomaly"
    out_cov = compress_tool_output("\n".join(covered_lines), max_chars=600)
    assert out_cov.preserved_error_lines == 2
    assert "ERROR: startup failure" in out_cov.text
    assert "WARNING: mid-stream anomaly" in out_cov.text

    # Very small max_chars (< 40).
    tiny = compress_tool_output("a" * 100, max_chars=20)
    assert tiny.strategy == "head_tail"
    assert len(tiny.text) == 20

    # Degenerate multi-line where every individual line exceeds max_chars.
    giant_lines = ["A" * 500, "B" * 500, "ERROR: critical failure here", "D" * 500]
    out_giant = compress_tool_output("\n".join(giant_lines), max_chars=160)
    assert out_giant.strategy == "head_tail"
    assert out_giant.compressed_chars <= 160
    assert "ERROR: critical failure here" in out_giant.text

    giant_no_err = ["A" * 500, "B" * 500, "C" * 500]
    out_giant_no_err = compress_tool_output("\n".join(giant_no_err), max_chars=120)
    assert out_giant_no_err.strategy == "head_tail"
    assert out_giant_no_err.compressed_chars <= 120

    # Single-line unstructured text.
    one_line = "HEAD_MARKER_" + ("m" * 2_000) + "_TAIL_MARKER"
    out_one = compress_tool_output(one_line, max_chars=120)
    assert out_one.strategy == "head_tail"
    assert out_one.compressed_chars <= 120
    assert out_one.text.startswith("HEAD_MARKER_")
    assert out_one.text.endswith("_TAIL_MARKER")


def test_is_critical_line_recognizes_chinese_and_english_markers():
    assert is_critical_line("ZeroDivisionError: division by zero")
    assert is_critical_line("数据异常：发现负销量")
    assert is_critical_line("警告：样本量不足")
    assert not is_critical_line("INFO normal row 123 sales=450.0")
    assert not is_critical_line("")


def test_integration_truncate_tool_message_and_history_and_trace_and_sandbox(tmp_path):
    from data_agent.facts import extract_facts
    from data_agent.nodes.execute import _tool_trace
    from data_agent.prompts import _TOOL_MESSAGE_MAX_CHARS, _truncate_tool_message
    from data_agent.registry import _HISTORY_MESSAGE_MAX_CHARS, _trim_history_content
    from data_agent.tools import _sandbox, build_tools
    from data_agent.workspace import DataWorkspace

    # 1. _truncate_tool_message preserves JSON structure + error row inside oversized ToolMessage.
    big_rows = [{"id": i, "region": f"R{i % 4}", "sales": 100.0 + i, "note": "x" * 60} for i in range(250)]
    big_rows[120]["note"] = "ERROR: corrupted price value"
    msg = ToolMessage(content=json.dumps(big_rows), tool_call_id="call-1")
    assert len(msg.content) > _TOOL_MESSAGE_MAX_CHARS
    bounded = _truncate_tool_message(msg)
    assert len(bounded.content) <= _TOOL_MESSAGE_MAX_CHARS
    assert "已截断" in bounded.content
    assert "ERROR: corrupted price value" in bounded.content
    assert '"strategy":"json_array"' in bounded.content

    # 2. _trim_history_content preserves head, tail, and buried warning.
    long_hist = "\n".join(
        ["结论速览：华东区收入最高。"]
        + [f"明细行 {i}：常规数据展示内容，长度填充 abcdefghij_{i}" for i in range(90)]
        + ["WARNING: 退货率口径含测试单，需要排除"]
        + ["建议：下季度复查退货链路。"]
    )
    assert len(long_hist) > _HISTORY_MESSAGE_MAX_CHARS
    trimmed_hist = _trim_history_content(long_hist)
    assert len(trimmed_hist) <= _HISTORY_MESSAGE_MAX_CHARS + 20
    assert trimmed_hist.startswith("结论速览")
    assert "WARNING: 退货率口径含测试单，需要排除" in trimmed_hist
    assert "已截断" in trimmed_hist

    # 3. _tool_trace keeps oversized JSON tool_result valid so extract_facts still extracts scalars!
    large_stat = {
        "status": "ok",
        "p_value": 0.0023,
        "sample_size": 300,
        "groups": [{"g": f"cat_{i}", "mean": 10.0 + i, "pad": "v" * 40} for i in range(120)],
    }
    raw_stat = json.dumps(large_stat)
    assert len(raw_stat) > 4_000
    trace = _tool_trace([ToolMessage(content=raw_stat, name="statistical_analysis", tool_call_id="c2")])
    assert len(trace) == 1
    assert len(trace[0]["detail"]) <= 4_000
    facts = extract_facts(trace)
    fact_fields = {f["field"]: f["value"] for f in facts}
    assert fact_fields.get("p_value") == "0.0023"
    assert fact_fields.get("sample_size") == "300"

    # 4. Sandbox stdout compression preserves buried WARNING line under tight limit.
    ws = DataWorkspace(tmp_path, session_id="compress_sb")
    csv_path = tmp_path / "mini.csv"
    pd.DataFrame({"a": [1, 2, 3]}).to_csv(csv_path, index=False)
    ws.load(csv_path)
    tools = {t.name: t for t in build_tools(ws)}
    orig_limit = _sandbox._SANDBOX_STDOUT_MAX_CHARS
    try:
        _sandbox._SANDBOX_STDOUT_MAX_CHARS = 300
        code = (
            "for i in range(60):\n"
            "    print(f'INFO step {i} ok')\n"
            "print('WARNING: anomaly detected at row 61')\n"
            "result = 1\n"
        )
        res = json.loads(tools["run_python_code"].invoke({"code": code}))
        assert res["status"] == "ok"
        assert "已截断" in res["stdout"]
        assert "WARNING: anomaly detected at row 61" in res["stdout"]
    finally:
        _sandbox._SANDBOX_STDOUT_MAX_CHARS = orig_limit

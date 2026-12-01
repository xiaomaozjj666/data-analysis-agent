"""工具回调错误态、自愈错误分类与会话内核阶段耗时单元测试。"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pandas as pd
from langchain_core.messages import ToolMessage

from data_agent.callbacks import ToolTraceCallback
from data_agent.prompts import _handle_tool_error
from data_agent.session_kernel import SessionKernel
from data_agent.workspace import DataWorkspace


def test_tool_trace_callback_emits_error_status_and_handles_on_tool_error():
    events: list[tuple[str, dict]] = []
    cb = ToolTraceCallback(lambda et, payload: events.append((et, payload)))

    # 1. 正常结果 → status="done"
    cb.on_tool_start({"name": "inspect_data"}, "{}", run_id="r1")
    cb.on_tool_end('{"status": "ok", "rows": 10}', run_id="r1")
    res1 = [p for et, p in events if et == "tool_result" and p["call_id"] == "r1"][0]
    assert res1["status"] == "done"
    assert "error_code" not in res1

    # 2. ToolMessage 携带 error_code → status="error"
    cb.on_tool_start({"name": "run_python_code"}, '{"code": "x"}', run_id="r2")
    err_msg = ToolMessage(
        content="工具执行失败：KeyError: 'salez'",
        tool_call_id="tc2",
        additional_kwargs={"error_code": "schema_error"},
    )
    cb.on_tool_end(err_msg, run_id="r2")
    res2 = [p for et, p in events if et == "tool_result" and p["call_id"] == "r2"][0]
    assert res2["status"] == "error"
    assert res2["error_code"] == "schema_error"
    assert "KeyError" in res2["output_preview"]

    # 3. JSON 输出 status == "error" → status="error"
    cb.on_tool_start({"name": "query_database"}, '{"sql": "bad"}', run_id="r3")
    cb.on_tool_end(json.dumps({"status": "error", "error_code": "sql_error"}), run_id="r3")
    res3 = [p for et, p in events if et == "tool_result" and p["call_id"] == "r3"][0]
    assert res3["status"] == "error"
    assert res3["error_code"] == "sql_error"

    # 4. 未捕获异常走 on_tool_error → status="error"
    cb.on_tool_start({"name": "clean_data"}, "{}", run_id="r4")
    cb.on_tool_error(RuntimeError("boom"), run_id="r4")
    res4 = [p for et, p in events if et == "tool_result" and p["call_id"] == "r4"][0]
    assert res4["status"] == "error"
    assert res4["error_code"] == "RuntimeError"
    assert "RuntimeError: boom" in res4["output_preview"]

    # 5. ToolMessage(status="error") 与非法 JSON 文本、回调内部异常吞错分支
    cb.on_tool_start({"name": "x"}, "{}", run_id="r5")
    cb.on_tool_end(ToolMessage(content="failed", tool_call_id="t5", status="error"), run_id="r5")
    res5 = [p for et, p in events if et == "tool_result" and p["call_id"] == "r5"][0]
    assert res5["status"] == "error"
    assert res5["error_code"] == "tool_error"

    cb.on_tool_start({"name": "x"}, "{}", run_id="r6")
    cb.on_tool_end("{not-json", run_id="r6")
    res6 = [p for et, p in events if et == "tool_result" and p["call_id"] == "r6"][0]
    assert res6["status"] == "done"

    def _boom_cb(_et, _payload):
        raise RuntimeError("cb failed")

    cb_broken = ToolTraceCallback(_boom_cb)
    cb_broken.on_tool_error(RuntimeError("inner"), run_id="r7")


def test_handle_tool_error_classifies_schema_sandbox_format_and_fuzzy_matches(tmp_path):
    ws = DataWorkspace(tmp_path / "runs", session_id="err_diag")
    ws.dataframe = pd.DataFrame({"sales": [10, 20], "region": ["East", "West"]})

    def _fake_tool_func():
        return ws

    fake_tool = SimpleNamespace(func=_fake_tool_func)
    wrap_fn = _handle_tool_error.wrap_tool_call

    # 1. KeyError → schema_error + fuzzy column suggestion from closure workspace
    req_schema = SimpleNamespace(
        tool_call={"id": "c1", "name": "compute_stats"},
        tool=fake_tool,
    )
    msg_schema = wrap_fn(req_schema, lambda _r: (_ for _ in ()).throw(KeyError("salez")))
    assert msg_schema.additional_kwargs["error_code"] == "schema_error"
    assert "相近列名建议" in msg_schema.content
    assert "sales" in msg_schema.content

    # 2. ValueError 格式错误 → format_error
    req_fmt = SimpleNamespace(tool_call={"id": "c2", "name": "compute_stats"}, tool=None)
    msg_fmt = wrap_fn(
        req_fmt,
        lambda _r: (_ for _ in ()).throw(ValueError("could not convert string to float: '¥100'")),
    )
    assert msg_fmt.additional_kwargs["error_code"] == "format_error"
    assert "repair_data_format" in msg_fmt.content

    # 3. 沙箱运行时错误 → sandbox_error
    req_sb = SimpleNamespace(tool_call={"id": "c3", "name": "run_python_code"}, tool=None)
    msg_sb = wrap_fn(
        req_sb,
        lambda _r: (_ for _ in ()).throw(ZeroDivisionError("division by zero；第 2 行出错: 1/0")),
    )
    assert msg_sb.additional_kwargs["error_code"] == "sandbox_error"
    assert "第 2 行出错" in msg_sb.content

    # 4. 一般工具错误 → tool_error
    req_gen = SimpleNamespace(tool_call={"id": "c4", "name": "export_report"}, tool=None)
    msg_gen = wrap_fn(req_gen, lambda _r: (_ for _ in ()).throw(RuntimeError("network busy")))
    assert msg_gen.additional_kwargs["error_code"] == "tool_error"

    # 5. 从异常文案「可用列：...」解析列名进行模糊匹配（无 workspace 闭包时）
    req_text = SimpleNamespace(tool_call={"id": "c5", "name": "plot_chart"}, tool=None)
    msg_text = wrap_fn(
        req_text,
        lambda _r: (_ for _ in ()).throw(ValueError("列 'reigon' 不存在。可用列：region, sales")),
    )
    assert msg_text.additional_kwargs["error_code"] == "schema_error"
    assert "region" in msg_text.content
    assert "相近列名建议" in msg_text.content


def test_session_kernel_phase_timings_roundtrip_and_legacy_degradation():
    kernel = SessionKernel()
    kernel.record_phase_timing("plan_analysis", 1200)
    kernel.record_phase_timing("execute_step", 3400)
    kernel.record_phase_timing("execute_step", 2100)
    kernel.record_phase_timing("finalize", 900)
    kernel.record_phase_timing("", 50)  # 空节点名忽略

    dumped = kernel.to_dict()
    assert dumped["phase_timings"] == {
        "plan_analysis": 1200,
        "execute_step": 5500,
        "finalize": 900,
    }
    restored = SessionKernel.from_dict(dumped)
    assert restored.phase_timings == dumped["phase_timings"]

    # 旧版 session.json 无 phase_timings 或类型异常时平滑降级
    legacy = SessionKernel.from_dict({"objective": "旧任务", "status": "completed"})
    assert legacy.phase_timings == {}

    dirty = SessionKernel.from_dict(
        {"phase_timings": {"plan_analysis": 500, "bad_neg": -1, "bad_bool": True, "bad_str": "x"}}
    )
    assert dirty.phase_timings == {"plan_analysis": 500}

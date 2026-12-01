"""确定性智能建议单元测试：开场任务、追问推荐、PII 安全与旧会话向后兼容。"""

from __future__ import annotations

import json

import pandas as pd

from data_agent.registry import SessionRegistry
from data_agent.suggestions import suggest_followups, suggest_starter_tasks
from data_agent.workspace import DataWorkspace


def test_suggest_starter_tasks_sales_timeseries_and_bounds():
    profile = {
        "rows": 200,
        "columns": 6,
        "column_info": [
            {"name": "order_id", "dtype": "int64", "unique": 200, "role": "id", "missing_pct": 0.0},
            {
                "name": "order_date",
                "dtype": "datetime64[ns]",
                "unique": 120,
                "role": "datetime",
                "missing_pct": 0.0,
            },
            {
                "name": "region",
                "dtype": "object",
                "unique": 4,
                "role": "categorical",
                "missing_pct": 0.0,
            },
            {
                "name": "sales",
                "dtype": "float64",
                "unique": 180,
                "role": "numeric",
                "missing_pct": 5.0,
                "outlier_pct": 2.5,
                "skew": 2.1,
            },
            {
                "name": "profit",
                "dtype": "float64",
                "unique": 170,
                "role": "numeric",
                "missing_pct": 0.0,
                "outlier_pct": 0.0,
            },
            {
                "name": "phone",
                "dtype": "object",
                "unique": 190,
                "role": "categorical",
                "missing_pct": 12.0,
            },
        ],
    }
    tasks = suggest_starter_tasks(profile, pii_columns={"phone"})
    assert 1 <= len(tasks) <= 4
    joined = " ".join(item["task"] + item["title"] for item in tasks)
    assert "order_date" in joined
    assert "region" in joined
    assert "sales" in joined
    assert "profit" in joined
    # 绝不暴露 PII 列名或 ID 列名
    assert "phone" not in joined
    assert "order_id" not in joined
    # 确定性：两次调用输出完全一致
    assert tasks == suggest_starter_tasks(profile, pii_columns={"phone"})


def test_suggest_starter_tasks_messy_empty_and_pii_filtering():
    assert suggest_starter_tasks(None) == []
    assert suggest_starter_tasks({}) == []
    assert suggest_starter_tasks({"column_info": []}) == []

    # 仅有 PII 列时返回空列表
    only_pii = {
        "column_info": [
            {"name": "email", "dtype": "object", "unique": 10, "role": "categorical"},
            {"name": "secret_code", "dtype": "object", "unique": 10, "role": "categorical"},
        ]
    }
    assert suggest_starter_tasks(only_pii, pii_columns={"secret_code"}) == []

    # 质量问题兜底与单分类列兜底
    cat_only = {
        "column_info": [
            {"name": "status", "dtype": "object", "unique": 3, "role": "categorical"},
        ]
    }
    with_issues = suggest_starter_tasks(cat_only, quality_issues=["重复行 5 条"])
    assert len(with_issues) == 1
    assert "质量" in with_issues[0]["title"]

    without_issues = suggest_starter_tasks(cat_only)
    assert len(without_issues) == 1
    assert "status" in without_issues[0]["task"]


def test_suggest_followups_from_artifacts_verification_and_unexplored_cols():
    profile = {
        "column_info": [
            {"name": "order_date", "dtype": "object", "unique": 30, "role": "datetime"},
            {"name": "region", "dtype": "object", "unique": 4, "role": "categorical"},
            {"name": "channel", "dtype": "object", "unique": 3, "role": "categorical"},
            {"name": "sales", "dtype": "float64", "unique": 50, "role": "numeric", "outlier_pct": 3.0},
            {"name": "cost", "dtype": "float64", "unique": 50, "role": "numeric"},
            {"name": "vip_note", "dtype": "object", "unique": 10, "role": "categorical"},
        ]
    }
    artifacts = [
        {"name": "sales_trend.html", "kind": "visualization", "description": "各区域销售趋势"},
        {"name": "cleaned.csv", "kind": "dataset", "description": "清洗后数据"},
    ]
    verification = {"summary": {"verified": 2, "conflict": 1, "unverified": 0}}
    followups = suggest_followups(
        {"response": "已分析 region 的 sales 表现。", "artifacts": artifacts},
        profile=profile,
        verification=verification,
        pii_columns={"vip_note"},
    )
    assert 1 <= len(followups) <= 4
    joined = " ".join(followups)
    assert "各区域销售趋势" in joined
    assert "差异" in joined or "异常" in joined
    # 优先探索报告尚未提及的 channel 或 cost
    assert "channel" in joined or "cost" in joined
    assert "vip_note" not in joined


def test_suggest_followups_outlier_fallback_and_empty_inputs():
    profile = {
        "column_info": [
            {"name": "amount", "dtype": "float64", "unique": 20, "role": "numeric", "outlier_pct": 4.0},
        ]
    }
    followups = suggest_followups("分析完成", profile=profile)
    assert any("amount" in item and "离群" in item for item in followups)

    # 无 profile 但有报告文本时返回通用业务建议
    plain = suggest_followups("整体指标向好。", profile=None)
    assert len(plain) == 1
    assert suggest_followups("", profile=None) == []


def test_legacy_session_json_without_suggested_followups_restores_cleanly(tmp_path):
    """旧版 session.json 缺少 suggested_followups 字段时应平滑降级为空列表。"""
    runs_dir = tmp_path / "runs"
    ws = DataWorkspace(runs_dir, session_id="legacy_no_followups")
    csv_path = ws.input_dir / "data.csv"
    pd.DataFrame({"region": ["East", "West"], "sales": [10, 20]}).to_csv(csv_path, index=False)
    ws.load(csv_path)
    manifest = ws.root / "session.json"
    manifest.write_text(
        json.dumps(
            {
                "id": "legacy_no_followups",
                "filename": "data.csv",
                "analysis_status": "completed",
                "last_result": {
                    "response": "旧版报告正文",
                    "trace": [],
                    "plan": [],
                    "completed_steps": [],
                },
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    reg = SessionRegistry(runs_dir, max_sessions=10, ttl_hours=1)
    record = reg.get("legacy_no_followups")
    assert record.last_result is not None
    assert record.last_result.response == "旧版报告正文"
    assert record.last_result.suggested_followups == []


def test_suggestions_cover_dtype_inference_object_result_and_policy_pii_helper(tmp_path):
    from types import SimpleNamespace

    from data_agent.audit_policy import save_policy
    from data_agent.suggestions import policy_pii_columns

    # 未携带 role 的旧 profile 应按 dtype 自动推断 datetime / numeric / categorical，且跳过空列名
    legacy_profile = {
        "column_info": [
            {"name": "", "dtype": "object", "unique": 1},
            {"name": "dt", "dtype": "datetime64[ns]", "unique": 10},
            {"name": "metric", "dtype": "float64", "unique": 10, "missing_pct": 2.0},
            {"name": "metric2", "dtype": "int64", "unique": 10},
            {"name": "grp", "dtype": "object", "unique": 3},
            {"name": "extra_cat", "dtype": "object", "unique": 100},
        ]
    }
    tasks = suggest_starter_tasks(legacy_profile)
    assert len(tasks) == 4

    # 对象形态的 AnalysisResult + warnings 核验分支 + 全部列已被提及时的兜底配对
    obj_result = SimpleNamespace(
        response="已分析 grp 与 metric 的全部指标。",
        artifacts=[],
    )
    followups = suggest_followups(
        obj_result,
        profile={
            "column_info": [
                {"name": "grp", "dtype": "object", "unique": 3, "role": "categorical"},
                {"name": "metric", "dtype": "float64", "unique": 10, "role": "numeric"},
            ]
        },
        verification={"warnings": ["口径需确认"]},
    )
    assert any("差异" in item or "异常" in item for item in followups)
    assert any("grp" in item and "metric" in item for item in followups)

    # policy_pii_columns：无策略 / 正常策略 / 损坏策略
    assert policy_pii_columns(tmp_path) == ()
    save_policy(tmp_path, {"principal_id": "u", "claims": {}, "pii_columns": ["phone"]})
    assert policy_pii_columns(tmp_path) == ("phone",)
    (tmp_path / "audit_policy.json").write_text("{broken", encoding="utf-8")
    assert policy_pii_columns(tmp_path) == ()


def test_session_payload_backfills_suggested_followups_and_respects_pii(tmp_path):
    """历史完成会话缺少 suggested_followups 时，_session_payload 应确定性回填并遵守 PII 策略。"""
    from data_agent._registry_payloads import _session_payload
    from data_agent.audit_policy import save_policy

    runs_dir = tmp_path / "runs"
    ws = DataWorkspace(runs_dir, session_id="legacy_backfill")
    csv_path = ws.input_dir / "sales.csv"
    pd.DataFrame(
        {
            "region": ["East", "West", "North", "East", "West"],
            "sales": [100.0, 220.0, 150.0, 130.0, 9500.0],
            "secret_tag": ["vip1", "vip2", "vip3", "vip4", "vip5"],
            "phone": ["13800000001", "13800000002", "13800000003", "13800000004", "13800000005"],
        }
    ).to_csv(csv_path, index=False)
    ws.load(csv_path)
    save_policy(ws.root, {"principal_id": "analyst", "claims": {}, "pii_columns": ["secret_tag"]})

    chart_path = ws.artifacts_dir / "sales_by_region.html"
    chart_path.write_text("<html><body>chart</body></html>", encoding="utf-8")
    ws.register_artifact(chart_path, kind="visualization", description="各地区销售额对比")

    manifest = ws.root / "session.json"
    manifest.write_text(
        json.dumps(
            {
                "id": "legacy_backfill",
                "filename": "sales.csv",
                "analysis_status": "completed",
                "last_result": {
                    "response": "已完成基础汇总分析。",
                    "trace": [],
                    "plan": [],
                    "completed_steps": [],
                },
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    reg = SessionRegistry(runs_dir, max_sessions=10, ttl_hours=1)
    record = reg.get("legacy_backfill")
    assert record.last_result is not None
    assert record.last_result.suggested_followups == []

    payload = _session_payload("legacy_backfill", record)
    followups = payload["last_result"]["suggested_followups"]
    assert isinstance(followups, list)
    assert 1 <= len(followups) <= 4
    joined = " ".join(followups)
    assert "各地区销售额对比" in joined or "sales" in joined
    assert "secret_tag" not in joined
    assert "phone" not in joined
    # 不污染内存 record（避免跨访问策略泄漏）
    assert record.last_result.suggested_followups == []


def test_session_payload_preserves_existing_suggested_followups(tmp_path):
    """已有非空 suggested_followups 的会话应原样保留，不被回填覆盖。"""
    from data_agent._registry_payloads import _session_payload

    runs_dir = tmp_path / "runs"
    ws = DataWorkspace(runs_dir, session_id="has_followups")
    csv_path = ws.input_dir / "data.csv"
    pd.DataFrame({"region": ["East", "West"], "sales": [10, 20]}).to_csv(csv_path, index=False)
    ws.load(csv_path)
    existing = ["按季度拆分华东增速", "对比客单价与订单量变化"]
    (ws.root / "session.json").write_text(
        json.dumps(
            {
                "id": "has_followups",
                "filename": "data.csv",
                "analysis_status": "completed",
                "last_result": {
                    "response": "分析完成",
                    "trace": [],
                    "plan": [],
                    "completed_steps": [],
                    "suggested_followups": existing,
                },
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    reg = SessionRegistry(runs_dir, max_sessions=10, ttl_hours=1)
    record = reg.get("has_followups")
    payload = _session_payload("has_followups", record)
    assert payload["last_result"]["suggested_followups"] == existing

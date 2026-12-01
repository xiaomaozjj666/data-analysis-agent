"""确定性零成本智能建议：基于列画像、产物与核验结果生成开场任务与追问建议。

零 LLM 调用、100% 确定性、耗时 <1ms：
- ``suggest_starter_tasks``：上传数据后即可根据真实列角色（datetime / numeric /
  categorical / 缺失与离群）生成 3–4 条接地气的开场分析任务，即使未配置 API Key
  也能立即预览数据可探索方向；
- ``suggest_followups``：在主报告或追问完成后，结合已生成图表、核验告警/冲突与
  尚未覆盖的字段组合，生成 3–4 条可一键点击的下一步追问。

隐私与安全边界：
- 始终排除 ``pii_columns`` 及敏感列名（手机号/邮箱/身份证/密码等），绝不把 PII
  字段或原值拼入建议文案；
- 始终排除 ``id`` / ``constant`` 列作为主要分组或聚合指标。
"""

from __future__ import annotations

from collections.abc import Iterable
from pathlib import Path
from typing import Any

from data_agent.privacy import _SENSITIVE_NAME

_MAX_SUGGESTIONS = 4


def policy_pii_columns(workspace_root: str | Path) -> tuple[str, ...]:
    """安全读取工作区访问策略中的 PII 列名，策略缺失或损坏时回退空元组。"""
    try:
        from data_agent.audit_policy import load_policy

        policy = load_policy(workspace_root)
        if policy:
            return tuple(str(col) for col in (policy.get("pii_columns") or ()))
    except (ValueError, OSError):
        return ()
    return ()


def _is_safe_column(col: dict[str, Any], pii_lower: set[str]) -> bool:
    name = str(col.get("name") or "").strip()
    if not name:
        return False
    if name.lower() in pii_lower:
        return False
    return not _SENSITIVE_NAME.search(name)


def _column_role(col: dict[str, Any]) -> str:
    role = col.get("role")
    if isinstance(role, str) and role:
        return role
    dtype = str(col.get("dtype") or "").lower()
    if "datetime" in dtype or "date" in dtype or "time" in dtype:
        return "datetime"
    if any(tok in dtype for tok in ("int", "float", "number", "decimal", "double")):
        return "numeric"
    return "categorical"


def _num_val(col: dict[str, Any], key: str) -> float:
    raw = col.get(key)
    return float(raw) if isinstance(raw, (int, float)) else 0.0


def suggest_starter_tasks(
    profile: dict[str, Any] | None,
    quality_issues: list[Any] | None = None,
    *,
    pii_columns: Iterable[str] = (),
) -> list[dict[str, str]]:
    """基于数据画像与质量提示确定性生成最多 4 条数据相关的开场分析任务。"""
    if not isinstance(profile, dict):
        return []
    raw_cols = profile.get("column_info")
    if not isinstance(raw_cols, list) or not raw_cols:
        return []

    pii_lower = {str(item).strip().lower() for item in pii_columns if str(item).strip()}
    safe_cols = [
        col for col in raw_cols if isinstance(col, dict) and _is_safe_column(col, pii_lower)
    ]
    if not safe_cols:
        return []

    datetimes = [c for c in safe_cols if _column_role(c) == "datetime"]
    numerics = [c for c in safe_cols if _column_role(c) == "numeric"]
    categoricals = [
        c
        for c in safe_cols
        if _column_role(c) == "categorical"
        and int(c.get("unique") or 0) >= 2
        and int(c.get("unique") or 0) <= 50
    ]
    if not categoricals:
        categoricals = [
            c for c in safe_cols if _column_role(c) == "categorical" and int(c.get("unique") or 0) >= 2
        ]

    suggestions: list[dict[str, str]] = []
    seen_titles: set[str] = set()

    def _add(title: str, detail: str, task: str) -> None:
        if len(suggestions) >= _MAX_SUGGESTIONS or title in seen_titles:
            return
        seen_titles.add(title)
        suggestions.append({"title": title, "detail": detail, "task": task})

    # 1. 时间 + 数值 → 趋势与拐点
    if datetimes and numerics:
        dt_name = str(datetimes[0]["name"])
        num_name = str(numerics[0]["name"])
        _add(
            f"{num_name} 时间趋势",
            f"按 {dt_name} 追踪 {num_name} 走势与拐点",
            f"按「{dt_name}」分析「{num_name}」的时间趋势、阶段波动与关键拐点，并生成趋势图。",
        )

    # 2. 分类 + 数值 → 分组对比与显著性检验
    if categoricals and numerics:
        cat_name = str(categoricals[0]["name"])
        num_name = str(numerics[0]["name"])
        _add(
            f"按 {cat_name} 对比 {num_name}",
            "分组汇总并做组间显著性检验",
            f"按「{cat_name}」分组对比「{num_name}」的均值与总量差异，执行统计显著性检验（t检验/方差分析）并生成对比图。",
        )

    # 3. 缺失 / 离群 / 偏态 / 显式质量问题 → 异常与质量诊断
    anomaly_col: dict[str, Any] | None = None
    best_score = 0.0
    for col in safe_cols:
        missing_pct = _num_val(col, "missing_pct")
        outlier_pct = _num_val(col, "outlier_pct")
        skew_abs = abs(_num_val(col, "skew"))
        score = missing_pct + outlier_pct * 2.0 + (10.0 if skew_abs > 1.5 else 0.0)
        if score > best_score:
            best_score = score
            anomaly_col = col
    if anomaly_col is not None and best_score > 0:
        a_name = str(anomaly_col["name"])
        _add(
            f"{a_name} 异常诊断",
            "排查缺失值、极端离群点与偏态影响",
            f"排查字段「{a_name}」的缺失值与极端离群记录，量化其对整体指标的影响并给出数据清洗建议。",
        )
    elif quality_issues:
        _add(
            "数据质量专项体检",
            f"核查 {len(quality_issues)} 项数据质量提示",
            "全面检查当前数据集的缺失、重复与异常记录，评估质量问题对核心分析结论的影响并给出处理方案。",
        )

    # 4. 多数值列 → 相关性与驱动因素
    if len(numerics) >= 2:
        n1 = str(numerics[0]["name"])
        n2 = str(numerics[1]["name"])
        _add(
            f"{n1} 与 {n2} 相关性",
            "探索多指标相关矩阵与回归驱动",
            f"分析「{n1}」与「{n2}」等主要数值指标之间的相关性与回归关系，识别核心驱动因素并绘制关系图。",
        )

    # 兜底：若数据集仅含分类或单列数值，确保仍有针对真实列名的建议
    if not suggestions:
        first_name = str(safe_cols[0]["name"])
        _add(
            f"{first_name} 分布概览",
            f"统计 {first_name} 分布与高频模式",
            f"全面分析字段「{first_name}」的分布结构、主要取值占比与异常特征，并生成可视化图表。",
        )

    return suggestions[:_MAX_SUGGESTIONS]


def _extract_response_and_artifacts(
    result: Any,
    artifacts: list[dict[str, Any]] | None,
) -> tuple[str, list[dict[str, Any]]]:
    if isinstance(result, str):
        response = result
        art_list = list(artifacts or [])
    elif isinstance(result, dict):
        response = str(result.get("response") or "")
        art_list = list(artifacts if artifacts is not None else (result.get("artifacts") or []))
    else:
        response = str(getattr(result, "response", "") or "")
        art_list = list(
            artifacts if artifacts is not None else (getattr(result, "artifacts", None) or [])
        )
    return response, [item for item in art_list if isinstance(item, dict)]


def _has_verification_caveat(verification: dict[str, Any] | None, response: str) -> bool:
    if isinstance(verification, dict):
        summary = verification.get("summary")
        if isinstance(summary, dict) and (
            int(summary.get("conflict") or 0) > 0 or int(summary.get("unverified") or 0) > 0
        ):
            return True
        if verification.get("conflicts") or verification.get("warnings"):
            return True
    return any(token in response for token in ("冲突", "未核验", "存在差异", "离群"))


def suggest_followups(
    result: Any,
    profile: dict[str, Any] | None = None,
    facts: Any = None,
    verification: dict[str, Any] | None = None,
    *,
    artifacts: list[dict[str, Any]] | None = None,
    pii_columns: Iterable[str] = (),
) -> list[str]:
    """基于分析报告、产物、事实表与核验结果确定性生成最多 4 条下一步追问建议。"""
    response, art_list = _extract_response_and_artifacts(result, artifacts)
    pii_lower = {str(item).strip().lower() for item in pii_columns if str(item).strip()}

    raw_cols = profile.get("column_info") if isinstance(profile, dict) else []
    safe_cols = [
        col
        for col in (raw_cols if isinstance(raw_cols, list) else [])
        if isinstance(col, dict) and _is_safe_column(col, pii_lower)
    ]

    numerics = [c for c in safe_cols if _column_role(c) == "numeric"]
    categoricals = [
        c
        for c in safe_cols
        if _column_role(c) == "categorical" and int(c.get("unique") or 0) >= 2
    ]
    datetimes = [c for c in safe_cols if _column_role(c) == "datetime"]

    followups: list[str] = []

    def _add(prompt: str) -> None:
        cleaned = prompt.strip()
        if cleaned and cleaned not in followups and len(followups) < _MAX_SUGGESTIONS:
            followups.append(cleaned)

    # 1. 基于实际可视化产物生成图表深化追问
    viz_arts = [a for a in art_list if a.get("kind") == "visualization"]
    if viz_arts:
        raw_title = str(viz_arts[0].get("description") or viz_arts[0].get("name") or "").strip()
        if raw_title and not _SENSITIVE_NAME.search(raw_title):
            _add(f"对「{raw_title}」按关键维度做细分拆解，或切换图表视角对比异常点")

    # 2. 基于核验告警/冲突或高离群字段生成核查追问
    high_outlier = next(
        (c for c in numerics if _num_val(c, "outlier_pct") > 0 or abs(_num_val(c, "skew")) > 1.5),
        None,
    )
    if _has_verification_caveat(verification, response):
        _add("核查报告中存在差异或高异常风险的结论，列出对应明细记录与口径说明")
    elif high_outlier is not None:
        col_name = str(high_outlier["name"])
        _add(f"剔除「{col_name}」的极端离群值后重新测算核心指标，对比结论是否稳健")

    # 3. 优先推荐报告中尚未充分提及的分类 × 数值组合
    unexplored_pair: tuple[str, str] | None = None
    for cat in categoricals:
        cat_name = str(cat["name"])
        for num in numerics:
            num_name = str(num["name"])
            if cat_name not in response or num_name not in response:
                unexplored_pair = (cat_name, num_name)
                break
        if unexplored_pair:
            break
    if unexplored_pair is None and categoricals and numerics:
        unexplored_pair = (str(categoricals[0]["name"]), str(numerics[0]["name"]))
    if unexplored_pair:
        cat_name, num_name = unexplored_pair
        _add(f"按「{cat_name}」进一步拆解「{num_name}」的组间差异，并检验是否统计显著")

    # 4. 时间维或双数值相关性补充
    if len(followups) < _MAX_SUGGESTIONS and datetimes and numerics:
        _add(
            f"按「{datetimes[0]['name']}」计算「{numerics[0]['name']}」的环比变化，定位波动最大的时段"
        )
    if len(followups) < _MAX_SUGGESTIONS and len(numerics) >= 2:
        _add(
            f"深入分析「{numerics[0]['name']}」与「{numerics[1]['name']}」的相关性与关键影响因素"
        )

    # 兜底：若事实表/文本足够丰富但未命中具体列组合
    if not followups and (response.strip() or facts):
        _add("总结上述分析中最具行动价值的 3 条业务建议，并按预期影响排序")

    return followups[:_MAX_SUGGESTIONS]

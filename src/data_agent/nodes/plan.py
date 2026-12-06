"""plan_analysis 节点：使用 LLM structured output 生成分析计划。"""

from __future__ import annotations

import json
import logging
from typing import TYPE_CHECKING, Any

from data_agent.memory import render_memory_context
from data_agent.metrics import load_metrics_for_workspace, render_metric_context
from data_agent.models import AnalysisPlan
from data_agent.nodes.state import WorkflowState
from data_agent.prompts import (
    _PLAN_PROFILE_MAX_CHARS,
    _SCHEMA_GRAPH_PROMPT_MAX_CHARS,
    _append_schema_graph_context,
    _apply_query_constraints,
    _fallback_plan,
)

if TYPE_CHECKING:
    from data_agent.agent import DataAnalysisAgent

logger = logging.getLogger(__name__)


def _compact_profile_for_prompt(profile: dict[str, Any]) -> dict[str, Any]:
    """为规划器构造精简 profile：剔除 raw histogram 数组，保留统计量与语义角色。"""
    if not isinstance(profile, dict):
        return profile
    compact = dict(profile)
    col_info = profile.get("column_info")
    if isinstance(col_info, list):
        compact["column_info"] = [
            {k: v for k, v in col.items() if k != "histogram"}
            if isinstance(col, dict)
            else col
            for col in col_info
        ]
    return compact


def plan_analysis(agent: DataAnalysisAgent, state: WorkflowState) -> dict[str, Any]:
    agent._ensure_not_cancelled()
    # 断点续跑：如果已有 plan（从 resume_from 注入），跳过 LLM 规划直接复用。
    # 这样 execute_step 会从 remaining_steps 的第一项开始，跳过已完成的步骤。
    existing_plan = state.get("plan") or []
    existing_completed = state.get("completed_steps") or []
    if existing_plan and existing_completed:
        completed_ids = {item.get("id") for item in existing_completed if item.get("id")}
        remaining = [step for step in existing_plan if step.get("id") not in completed_ids]
        agent._enter_node("plan_analysis", "正在恢复分析进度")
        return {
            "objective": state.get("objective") or state["query"],
            "plan": existing_plan,
            "remaining_steps": remaining,
        }
    agent._enter_node("plan_analysis", "正在规划分析步骤")
    profile_text = json.dumps(
        _compact_profile_for_prompt(state["dataset_profile"]), ensure_ascii=False
    )[:_PLAN_PROFILE_MAX_CHARS]
    # 已登记的指标口径优先注入，避免模型现场发明同名指标的定义（跨会话漂移）。
    # 没有定义文件时返回空串，提示词与既有行为一致。
    loaded_metrics = load_metrics_for_workspace(agent.workspace.root)
    metric_context = render_metric_context(state["query"], loaded_metrics)
    # 跨会话记忆：历史会话沉淀的口径教训与用户偏好（claude-mem 式注入）。
    # 记忆存全局 runs_dir（跨会话共享），渲染有界并明确「非当前指令」。
    memory_context = render_memory_context(agent.settings.runs_dir)
    prompt = agent.prompts["plan_template"].format(
        query=state["query"],
        profile_text=profile_text,
        metric_context=metric_context,
        memory_context=memory_context,
    )
    # 多表 Schema / 外键 / 血缘 / 指标语义图：单表且无指标/血缘时返回空串，零提示词开销。
    schema_graph_fn = getattr(agent.workspace, "schema_graph", None)
    if callable(schema_graph_fn):
        try:
            graph = schema_graph_fn(metrics=loaded_metrics)
            prompt = _append_schema_graph_context(
                prompt,
                graph.render_prompt_summary(max_chars=_SCHEMA_GRAPH_PROMPT_MAX_CHARS),
            )
        except Exception:
            logger.debug("Schema graph summary skipped during planning", exc_info=True)
    plan_source = "model"
    try:
        plan = agent.planner.invoke(prompt, config=agent._invoke_config())
        if not isinstance(plan, AnalysisPlan):
            plan = AnalysisPlan.model_validate(plan)
    except Exception:
        logger.exception("Plan LLM structured output failed, falling back to default plan")
        plan = _fallback_plan(state["query"], agent.prompts)
        plan_source = "fallback"
    plan = _apply_query_constraints(state["query"], plan)
    steps = [step.model_dump() for step in plan.steps[: agent.settings.max_plan_steps]]
    return {
        "objective": plan.objective,
        "plan": steps,
        "plan_source": plan_source,
        "remaining_steps": steps,
    }

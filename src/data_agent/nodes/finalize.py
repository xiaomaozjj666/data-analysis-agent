"""finalize 节点：汇总各步骤证据并生成最终中文分析报告。"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from data_agent.callbacks import (
    ReasoningStreamCallback,
    ReportStreamCallback,
)
from data_agent.facts import extract_facts, facts_prompt_block, render_facts_markdown
from data_agent.models import AnalysisCancelled
from data_agent.nodes._utils import _message_text
from data_agent.nodes.state import WorkflowState
from data_agent.prompts import _FINALIZE_EVIDENCE_BUDGET, _FINALIZE_PER_STEP_MIN_CHARS
from data_agent.recipe import build_recipe, data_fingerprint, save_recipe
from data_agent.suggestions import policy_pii_columns, suggest_followups
from data_agent.verification import render_verification_markdown, save_verification, verify_report

if TYPE_CHECKING:
    from data_agent.agent import DataAnalysisAgent

logger = logging.getLogger(__name__)


def finalize(agent: DataAnalysisAgent, state: WorkflowState) -> dict[str, Any]:
    agent._ensure_not_cancelled()
    agent._enter_node("finalize", "正在汇总最终报告")
    # 按步数分配 evidence 预算，避免硬截断 30k 时把后面步骤的 summary 整段丢掉。
    # 每步至少保留 800 字符（短 summary 不受影响），剩余预算按步均分。
    completed_steps = state.get("completed_steps", []) or []
    total_budget = _FINALIZE_EVIDENCE_BUDGET
    per_step_min = _FINALIZE_PER_STEP_MIN_CHARS
    if completed_steps:
        reserved = min(total_budget, per_step_min * len(completed_steps))
        remaining = max(0, total_budget - reserved)
        per_step_extra = remaining // len(completed_steps)
        per_step_limit = per_step_min + per_step_extra
    else:
        per_step_limit = total_budget

    def _trim_summary(text: str, limit: int) -> str:
        text = (text or "").strip()
        if len(text) <= limit:
            return text
        return f"{text[:limit]}…（已截断）"

    evidence_parts = [
        f"## {item['title']}\n{_trim_summary(item.get('summary', ''), per_step_limit)}"
        for item in completed_steps
    ]
    evidence = "\n\n".join(evidence_parts)

    # 报告写给不懂统计的业务读者：结论先行（金字塔结构），证据跟上，
    # 统计术语必须当场翻译成大白话，禁止学术八股式的章节堆砌。
    facts = extract_facts(state.get("trace"), completed_steps)
    facts_md = render_facts_markdown(facts)
    prompt = agent.prompts["finalize_template"].format(query=state["query"], evidence=evidence)
    prompt += "\n\n" + facts_prompt_block(facts)
    try:
        # 流式报告：ReportStreamCallback 把每个 token 通过 event_callback
        # 推送到前端，用户看着报告逐字写出，而不是等 30-60 秒看完整报告。
        # ReasoningStreamCallback 把 DeepSeek reasoning_content 以 thinking_chunk
        # 事件实时推送，让用户看到 Agent 的思考过程。
        # UsageAccumulator 累计 finalize 节点的 token 用量——现已升级为
        # agent.usage_acc 会话级累计（plan/replan/execute/finalize 全覆盖）。
        # 【2026-11-22 原位改判】初版注释称「finalize-only 快照把大头漏掉」
        # ——评审实测更正：WorkflowState 未声明 usage/reasoning 通道，修复前
        # run()/stream() 的 usage 恒为 None、reasoning 恒为空（完全不展示），
        # 漏计被通道丢弃掩蔽，两者是叠加关系。
        reasoning_buffer: list[str] = []
        report_streamer = ReportStreamCallback(agent.event_callback)
        reasoning_streamer = ReasoningStreamCallback(agent.event_callback, buffer=reasoning_buffer)
        invoke_kwargs: dict[str, Any] = {}
        # 即使调用方外部注入了 streaming=False 的 ChatOpenAI/ChatDeepSeek 实例，
        # finalize 节点仍显式传 stream=True，确保逐字流式回调生效。
        if getattr(agent.model, "streaming", None) is False and hasattr(
            agent.model, "_should_stream"
        ):
            invoke_kwargs["stream"] = True
        final_message = agent.model.invoke(
            prompt,
            config=agent._invoke_config(report_streamer, reasoning_streamer),
            **invoke_kwargs,
        )
        response = _message_text(final_message)
    except AnalysisCancelled:
        # 取消是工作流控制信号，不是模型故障；兜底为 completed 会覆盖取消终态。
        raise
    except Exception:
        logger.exception("Finalize LLM summarize failed, falling back to evidence summary")
        response = ""
        reasoning_buffer = []
    if not response:
        # LLM 汇总失败时，把各步骤的标题与摘要作为兜底返回，避免用户看到空白。
        if evidence:
            response = "> 模型汇总失败，以下是各分析步骤的执行摘要。\n\n" + evidence
        else:
            response = "分析已完成，但没有可汇总的步骤结果。"
    if facts_md and "## 核验附录" not in response:
        response = f"{response.rstrip()}\n\n{facts_md}"
    verification = verify_report(response, facts)
    if verification_md := render_verification_markdown(verification):
        response = f"{response.rstrip()}\n\n{verification_md}"
    try:
        save_verification(agent.workspace, verification)
    except Exception:
        logger.exception("Failed to persist report verification")
    try:
        save_recipe(
            agent.workspace,
            build_recipe(
                task=state["query"],
                plan=list(state.get("plan") or []),
                completed_steps=completed_steps,
                fingerprint=data_fingerprint(agent.workspace),
            ),
        )
    except Exception:
        logger.exception("Failed to persist analysis recipe")
    final_artifacts = list(agent.workspace.artifacts)
    final_profile = agent.workspace.profile(sample_rows=5)
    suggested_followups = suggest_followups(
        response,
        profile=final_profile,
        facts=facts,
        verification=verification,
        artifacts=final_artifacts,
        pii_columns=policy_pii_columns(agent.workspace.root),
    )
    return {
        "response": response,
        "artifacts": final_artifacts,
        "dataset_profile": final_profile,
        "plan": state.get("plan", []),
        "completed_steps": state.get("completed_steps", []),
        "trace": state.get("trace", []),
        # 会话级累计用量（plan/replan/execute/finalize 全覆盖；LLM 调用失败时
        # 也返回已累计的部分，None 永远不再出现）
        "usage": agent.usage_acc.snapshot(),
        "reasoning": "".join(reasoning_buffer),
        "suggested_followups": suggested_followups,
    }

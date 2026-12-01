"""LangChain 回调处理器集合。

包含取消、流式报告、工具追踪、思考过程流式和 token 用量累计等回调，
用于在工作流执行过程中实现取消响应、实时事件推送和用量统计。
从 agent.py 拆分以保持模块职责单一。
"""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Callable
from threading import Event
from typing import Any

from langchain_core.callbacks import BaseCallbackHandler

from data_agent.models import AnalysisCancelled

logger = logging.getLogger(__name__)


class CancelCallback(BaseCallbackHandler):
    """LangChain callback that aborts long-running LLM/tool calls on cancel.

    The workflow only checks ``cancel_event`` at node boundaries, so a single
    DeepSeek thinking-mode call (60+ s) or a 25-iteration ReAct loop would
    otherwise keep running for minutes after the user clicks Cancel. This
    handler raises :class:`AnalysisCancelled` from ``on_llm_start`` /
    ``on_tool_start`` / ``on_chat_model_start`` so the cancellation takes
    effect within one LLM call instead of one node.
    """

    def __init__(self, cancel_event: Event) -> None:
        self.cancel_event = cancel_event

    def _ensure(self) -> None:
        if self.cancel_event.is_set():
            raise AnalysisCancelled("分析已取消。")

    def on_llm_start(self, *args: Any, **kwargs: Any) -> Any:
        self._ensure()

    def on_chat_model_start(self, *args: Any, **kwargs: Any) -> Any:
        self._ensure()

    def on_tool_start(self, *args: Any, **kwargs: Any) -> Any:
        self._ensure()


class ReportStreamCallback(BaseCallbackHandler):
    """流式文本回调：把 LLM 生成的 token 实时推送到前端。

    主流 Agent 体验的核心在于"边生成边出字"。之前 finalize 用 model.invoke
    阻塞调用，用户要等完整报告生成才能看到任何文字（可能 30-60 秒）。
    本回调通过 on_llm_new_token 钩子把每个 token 通过 event_callback 推送，
    前端逐字拼接渲染，体验从"等 30 秒看完整报告"变为"看着报告逐字写出"。

    event_type 区分用途：
    - ``report_chunk``：finalize 节点的最终报告流式输出。
    - ``chat_chunk``：轻量追问（chat）节点的回答流式输出。
    前端用不同事件类型区分渲染区域（报告区 vs 对话气泡）。
    """

    def __init__(
        self,
        event_callback: Callable[[str, dict[str, Any]], None],
        event_type: str = "report_chunk",
    ) -> None:
        self.event_callback = event_callback
        self.event_type = event_type

    def on_llm_new_token(self, token: str, **kwargs: Any) -> Any:
        if token:
            try:
                self.event_callback(self.event_type, {"chunk": token})
            except Exception:
                logger.debug("流式回调处理失败", exc_info=True)


class ToolTraceCallback(BaseCallbackHandler):
    """工具追踪回调：把 ReAct 执行器内部每次工具调用实时推送到前端。

    之前 execute_step 整个 ReAct 循环（可能 5-25 次工具调用）聚合为一次
    yield，用户只看到"正在执行 (2/4)"一行字，完全不知道内部在做什么。
    本回调通过 on_tool_start/on_tool_end 钩子推送 tool_call/tool_result
    事件，前端在步骤卡片内展开工具调用时间线，让用户看到"正在读取数据
    → 正在清洗 → 正在生成图表"的实时过程。

    同时通过 step_progress 事件推送步骤进度估计：每次工具调用递增
    ``_call_count``，按 20%/次累加并封顶 90%，前端据此渲染步骤进度条，
    让用户在长步骤内也能感知"已经走到第几次工具调用"。``reset()``
    在步骤边界重置计数器，保证每个 execute_step 独立计数。

    step_index / total_steps 由 execute_step 传入，随 step_progress 一起
    推送，前端据此渲染"步骤 2/4 · 第 3 次工具调用"的复合进度，长分析
    时用户能同时看到全局位置与步骤内位置，缓解等待焦虑。
    """

    def __init__(
        self,
        event_callback: Callable[[str, dict[str, Any]], None],
        step_index: int = 0,
        total_steps: int = 0,
    ) -> None:
        self.event_callback = event_callback
        self.step_index = step_index
        self.total_steps = total_steps
        self._tool_starts: dict[str, float] = {}
        # 当前步骤内的工具调用计数。每次 on_tool_start 自增，
        # reset() 在步骤边界清零。用于推送 step_progress 进度估计。
        self._call_count = 0

    def reset(self) -> None:
        """重置步骤内工具调用计数器。

        ToolTraceCallback 在每个 execute_step 中被重新创建（局部变量），
        计数器自然从 0 开始；本方法用于在步骤边界显式重置，便于未来
        复用同一实例跨步骤累计统计，或在外部需要清零时调用。
        """
        self._call_count = 0

    def on_tool_start(
        self, serialized: dict[str, Any] | None = None, input_str: str = "", **kwargs: Any
    ) -> Any:
        import time

        tool_name = (serialized or {}).get("name", "unknown") if serialized else "unknown"
        run_id = str(kwargs.get("run_id", ""))
        self._tool_starts[run_id] = time.time()
        # 步骤内工具调用计数：每次工具调用自增，用于估算步骤进度。
        # 封顶 90% 是为 finalize 留出 10% 余量——step_progress 只反映
        # execute_step 内的工具调用阶段，不覆盖 replan/finalize。
        self._call_count += 1
        try:
            self.event_callback(
                "tool_call",
                {
                    "call_id": run_id,
                    "name": tool_name,
                    "input_preview": (input_str or "")[:200],
                    "started_at": self._tool_starts[run_id],
                },
            )
        except Exception:
            logger.debug("流式回调处理失败", exc_info=True)
        try:
            self.event_callback(
                "step_progress",
                {
                    "progress": min(90, self._call_count * 20),
                    "tool_calls": self._call_count,
                    "message": f"第 {self._call_count} 次工具调用",
                    # 复合进度上下文：前端据此渲染"步骤 2/4"前缀。0 表示未知
                    # （如未来在 plan 外复用本回调），前端隐藏前缀保持兼容。
                    "step_index": self.step_index,
                    "total_steps": self.total_steps,
                },
            )
        except Exception:
            logger.debug("流式回调处理失败", exc_info=True)

    def on_tool_end(self, output: Any = "", **kwargs: Any) -> Any:
        run_id = str(kwargs.get("run_id", ""))
        started = self._tool_starts.pop(run_id, None)
        duration_ms = int((time.time() - started) * 1000) if started else 0

        error_code: str | None = None
        is_error = False
        additional_kwargs = getattr(output, "additional_kwargs", None)
        if isinstance(additional_kwargs, dict) and additional_kwargs.get("error_code"):
            is_error = True
            error_code = str(additional_kwargs["error_code"])
        if getattr(output, "status", None) == "error":
            is_error = True
            error_code = error_code or "tool_error"

        if hasattr(output, "content") and isinstance(output.content, str):
            output_text = output.content
        else:
            output_text = str(output) if output else ""

        if not is_error and output_text.lstrip().startswith("{"):
            try:
                parsed = json.loads(output_text)
                if isinstance(parsed, dict) and parsed.get("status") == "error":
                    is_error = True
                    error_code = str(parsed.get("error_code") or "tool_error")
            except (ValueError, TypeError):
                pass

        payload: dict[str, Any] = {
            "call_id": run_id,
            "output_preview": output_text[:300],
            "duration_ms": duration_ms,
            "status": "error" if is_error else "done",
        }
        if is_error and error_code:
            payload["error_code"] = error_code

        try:
            self.event_callback("tool_result", payload)
        except Exception:
            logger.debug("流式回调处理失败", exc_info=True)

    def on_tool_error(self, error: BaseException, **kwargs: Any) -> Any:
        run_id = str(kwargs.get("run_id", ""))
        started = self._tool_starts.pop(run_id, None)
        duration_ms = int((time.time() - started) * 1000) if started else 0
        try:
            self.event_callback(
                "tool_result",
                {
                    "call_id": run_id,
                    "status": "error",
                    "error_code": type(error).__name__,
                    "output_preview": f"{type(error).__name__}: {error}"[:300],
                    "duration_ms": duration_ms,
                },
            )
        except Exception:
            logger.debug("流式回调处理失败", exc_info=True)


class ReasoningStreamCallback(BaseCallbackHandler):
    """思考过程流式回调：把 DeepSeek reasoning_content 实时推送到前端。

    DeepSeek thinking 模式下，LLM 输出分两段：先是 reasoning_content（思考过程），
    然后是 content（最终回答）。ReportStreamCallback 只捕获 content token，
    reasoning_content 被丢弃，用户完全看不到 Agent 的推理链路。

    本回调通过 on_llm_new_token 钩子检查 chunk.additional_kwargs.reasoning_content，
    把思考过程以 thinking_chunk 事件实时推送，前端 ReasoningBlock 流式展示，
    让用户看到"Agent 正在想什么"，减少黑盒等待焦虑（与 DeepSeek 官网 / Claude
    思考过程展示体验一致）。

    同时把 reasoning 累计到 buffer 列表，供 finalize/chat 返回时一次性给出完整文本。
    """

    def __init__(
        self,
        event_callback: Callable[[str, dict[str, Any]], None],
        buffer: list[str] | None = None,
        event_type: str = "thinking_chunk",
    ) -> None:
        self.event_callback = event_callback
        self.buffer = buffer if buffer is not None else []
        self.event_type = event_type

    def on_llm_new_token(self, token: str, **kwargs: Any) -> Any:
        # DeepSeek 的 reasoning_content 在 chunk.additional_kwargs 中，不在 token 参数里。
        # chunk 可能是 ChatGenerationChunk（有 .message）或 AIMessageChunk（直接有 .additional_kwargs）。
        chunk = kwargs.get("chunk")
        reasoning = ""
        if chunk is not None:
            message = getattr(chunk, "message", chunk)
            additional_kwargs = getattr(message, "additional_kwargs", None) or {}
            reasoning = additional_kwargs.get("reasoning_content", "") or ""
        if not reasoning:
            return
        self.buffer.append(reasoning)
        try:
            self.event_callback(self.event_type, {"chunk": reasoning})
        except Exception:
            logger.debug("流式回调处理失败", exc_info=True)


class UsageAccumulator(BaseCallbackHandler):
    """Token 用量累计回调：在每次 LLM 调用结束时累计 prompt/completion/total tokens。

    一次完整分析可能包含 plan + 多次 ReAct LLM 调用 + finalize，每调用一次
    on_llm_end 触发一次。本回调把所有调用的用量求和，分析结束后通过 snapshot()
    一次性给出总用量，前端在报告底部以 chip 形式展示（与 ChatGPT/Claude 用量
    展示一致）。

    兼容两种用量来源：
    1. response.llm_output["token_usage"]（OpenAI/DeepSeek 原生格式，prompt_tokens 字段）
    2. generation.message.usage_metadata（LangChain 标准格式，input_tokens 字段）
    """

    def __init__(self) -> None:
        self.total_input = 0
        self.total_output = 0
        self.total_total = 0

    def on_llm_end(self, response: Any, **kwargs: Any) -> Any:
        # 优先从 llm_output 提取（OpenAI/DeepSeek 原生格式）
        llm_output = getattr(response, "llm_output", None) or {}
        token_usage = llm_output.get("token_usage") or llm_output.get("usage") or {}
        if token_usage:
            self.total_input += int(token_usage.get("prompt_tokens", 0) or 0)
            self.total_output += int(token_usage.get("completion_tokens", 0) or 0)
            self.total_total += int(token_usage.get("total_tokens", 0) or 0)
            return
        # 回退到 generation 级别的 usage_metadata（LangChain 标准格式）
        generations = getattr(response, "generations", None) or []
        for batch in generations:
            for generation in batch or []:
                message = getattr(generation, "message", None)
                if message is None:
                    continue
                usage = getattr(message, "usage_metadata", None) or {}
                if usage:
                    self.total_input += int(usage.get("input_tokens", 0) or 0)
                    self.total_output += int(usage.get("output_tokens", 0) or 0)
                    self.total_total += int(usage.get("total_tokens", 0) or 0)

    def snapshot(self) -> dict[str, int]:
        """返回当前累计的 token 用量快照。"""
        return {
            "prompt_tokens": self.total_input,
            "completion_tokens": self.total_output,
            "total_tokens": self.total_total,
        }

    def reset(self) -> None:
        """清零累计值：同一 agent 实例复跑第二次分析时避免串账。"""
        self.total_input = 0
        self.total_output = 0
        self.total_total = 0

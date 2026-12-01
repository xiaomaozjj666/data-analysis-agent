import { useRef, type RefObject } from "react";
import { useAppStore } from "../store/useAppStore";
import { useAnalysisStore } from "../store/useAnalysisStore";
import { useChatStore } from "../store/useChatStore";
import { useSessionStore } from "../store/useSessionStore";
import { api, ApiError, describeApiError, requestHeaders } from "../utils/api";
import { consumeSSEStream } from "../utils/sse";
import { SSE_EVENT_TYPES } from "../utils/sse-events";
import { API_URL } from "../constants";
import type { FollowUpMessage } from "../types";

interface UseChatRunnerResult {
  startFollowUp: (messageOverride?: string | unknown) => Promise<void>;
  stopFollowUp: () => void;
  // 共享 ref：App.tsx 的 handleSessionLost / deleteSession 需要中断追问流；
  // followUpInputRef 由 ConversationThread 受控聚焦使用（handleEditFollowUp
  // 也读取它聚焦输入框），故从 hook 导出。
  chatControllerRef: RefObject<AbortController | null>;
  followUpInputRef: RefObject<HTMLTextAreaElement | null>;
}

// 追问运行器 hook：提取自 App.tsx 的 startFollowUp / stopFollowUp 与相关 ref。
// 行为与原 App.tsx 完全一致——startFollowUp / stopFollowUp 保持为普通函数
// （每次渲染重建，闭包始终读取最新 store 值），与原 function 声明语义相同。
function useChatRunner(): UseChatRunnerResult {
  // 所有 UI 状态从 Zustand store 获取，与原 App.tsx 同源。
  const {
    session, running,
    setChatRunning, setError, setFollowUpInput, setFollowUps, setSession,
  } = useAppStore();

  const followUpInputRef = useRef<HTMLTextAreaElement>(null);
  const chatControllerRef = useRef<AbortController | null>(null);
  const chatSessionIdRef = useRef<string | null>(null);

  // 轻量追问：基于已有分析结果继续提问，走 /chat/stream 端点。
  // 与 startAnalysis 的区别：
  //   - 不触发 plan→execute→finalize 工作流，单次 ReAct 循环回答
  //   - 回答渲染为对话气泡（而非主报告区），保留主报告不动
  //   - 工具调用时间线内嵌在气泡内，不占用 PlanPanel 的全局 toolTrace
  //   - 新产物按 name 去重合并到 session.artifacts，让产物中心即时更新
  async function startFollowUp(messageOverride?: string | unknown) {
    const raw =
      typeof messageOverride === "string"
        ? messageOverride
        : useChatStore.getState().followUpInput;
    const message = raw.trim();
    const activeSession = useSessionStore.getState().session ?? session;
    const isChatRunning = useChatStore.getState().chatRunning;
    if (!activeSession || !message || isChatRunning || running) return;
    setChatRunning(true);
    setError("");
    setFollowUpInput("");
    // 乐观插入用户气泡 + 空壳 assistant 气泡，让用户立即看到自己的提问
    const userBubble: FollowUpMessage = { role: "user", content: message };
    const assistantBubble: FollowUpMessage = { role: "assistant", content: "", streaming: true, tools: [] };
    setFollowUps((prev) => [...prev, userBubble, assistantBubble]);
    const controller = new AbortController();
    chatControllerRef.current = controller;
    chatSessionIdRef.current = activeSession.id;
    let idleTimeout: number | null = null;
    let sawTerminalEvent = false;
    const resetIdleTimeout = () => {
      if (idleTimeout != null) window.clearTimeout(idleTimeout);
      idleTimeout = window.setTimeout(() => controller.abort(), 120000);
    };
    resetIdleTimeout();
    try {
      const response = await fetch(`${API_URL}/api/sessions/${activeSession.id}/chat/stream`, {
        method: "POST",
        headers: requestHeaders({ "Content-Type": "application/json" }),
        body: JSON.stringify({ task: message }),
        signal: controller.signal,
      });
      if (!response.ok) {
        const payload = await response.json().catch(() => ({}));
        throw new ApiError(describeApiError(payload, response.status), response.status);
      }
      // SSE 事件分发：buffer 拆分 / event+data 提取 / JSON 解析由
      // consumeSSEStream 统一处理，这里只声明各事件的业务逻辑。
      // error 事件抛出的异常会被 consumeSSEStream 重新抛出，落到下面的 catch。
      const appendToLastAssistant = (mutate: (last: FollowUpMessage) => FollowUpMessage) => setFollowUps((prev) => {
        const next = [...prev];
        const last = next[next.length - 1];
        if (last && last.role === "assistant") {
          next[next.length - 1] = mutate(last);
        }
        return next;
      });
      await consumeSSEStream(response, {
        [SSE_EVENT_TYPES.CHAT_CHUNK]: (data) => {
          // 流式追加到最后一个 assistant 气泡
          appendToLastAssistant((last) => ({
            ...last,
            content: (last.content || "") + (data.chunk || ""),
          }));
        },
        [SSE_EVENT_TYPES.THINKING_CHUNK]: (data) => {
          // 思考过程追加到最后一个 assistant 气泡的 reasoning 字段，
          // ConversationBubble 内嵌的 ReasoningBlock 会自动展示。
          if (!data.chunk) return;
          appendToLastAssistant((last) => ({
            ...last,
            reasoning: (last.reasoning || "") + (data.chunk || ""),
          }));
        },
        [SSE_EVENT_TYPES.TOOL_CALL]: (data) => {
          appendToLastAssistant((last) => ({
            ...last,
            tools: [...(last.tools || []), {
              call_id: data.call_id,
              name: data.name,
              ...(data.input_preview !== undefined ? { input_preview: data.input_preview } : {}),
              status: "running",
              started_at: data.started_at,
            }],
          }));
        },
        [SSE_EVENT_TYPES.TOOL_RESULT]: (data) => {
          appendToLastAssistant((last) => ({
            ...last,
            tools: (last.tools || []).map((t) => t.call_id === data.call_id
              ? {
                  ...t,
                  status: data.status === "error" ? "error" : "done",
                  ...(data.error_code ? { error_code: data.error_code } : {}),
                  ...(data.output_preview !== undefined ? { output_preview: data.output_preview } : {}),
                  duration_ms: data.duration_ms,
                }
              : t),
          }));
        },
        [SSE_EVENT_TYPES.CHAT_DONE]: (data) => {
          sawTerminalEvent = true;
          // 终态：写入完整回复（防止 chunk 丢失），标记非流式，按 name 去重合并产物
          appendToLastAssistant((last) => ({
            ...last,
            content: data.response || last.content,
            streaming: false,
            // 后端可能在终态一次性给出完整 reasoning / usage，覆盖流式累计值
            reasoning: data.reasoning || last.reasoning,
            usage: data.usage || last.usage,
          }));
          if (data.suggested_followups?.length) {
            const nextFollowups = data.suggested_followups;
            useAnalysisStore.getState().setResult((prev) =>
              prev ? { ...prev, suggested_followups: nextFollowups } : prev,
            );
            setSession((current) =>
              current && current.last_result
                ? {
                    ...current,
                    last_result: {
                      ...current.last_result,
                      suggested_followups: nextFollowups,
                    },
                  }
                : current,
            );
          }
          if (data.artifacts?.length) {
            setSession((current) => {
              if (!current) return current;
              const merged = [...(current.artifacts || [])];
              const indexByName = new Map(merged.map((item, idx) => [item.name, idx]));
              for (const incoming of data.artifacts || []) {
                const existingIdx = indexByName.get(incoming.name);
                if (existingIdx !== undefined) {
                  merged[existingIdx] = incoming;
                } else {
                  indexByName.set(incoming.name, merged.length);
                  merged.push(incoming);
                }
              }
              return { ...current, artifacts: merged };
            });
          }
        },
        [SSE_EVENT_TYPES.CANCELLED]: (data) => {
          sawTerminalEvent = true;
          appendToLastAssistant((last) => ({
            ...last,
            streaming: false,
            error: data.message || "追问已取消。",
          }));
        },
        [SSE_EVENT_TYPES.ERROR]: (data) => {
          sawTerminalEvent = true;
          throw new Error(data.message || "追问失败");
        },
      }, { onChunk: resetIdleTimeout });
      // 静默断流兜底：反代超时或服务端异常断开时流正常 EOF，却没有收到
      // chat_done / cancelled / error，避免气泡永远卡在 streaming=true。
      if (!sawTerminalEvent) {
        appendToLastAssistant((last) =>
          last.streaming
            ? {
                ...last,
                streaming: false,
                error: controller.signal.aborted
                  ? "追问已取消或超时。"
                  : "连接已中断，未收到完整回复，请重试。",
              }
            : last,
        );
      }
    } catch (err) {
      const error = err as Error;
      if (error.name === "AbortError") {
        setFollowUps((prev) => {
          const next = [...prev];
          const last = next[next.length - 1];
          if (last && last.role === "assistant" && last.streaming) {
            next[next.length - 1] = { ...last, streaming: false, error: "追问已取消或超时。" };
          }
          return next;
        });
      } else {
        setFollowUps((prev) => {
          const next = [...prev];
          const last = next[next.length - 1];
          if (last && last.role === "assistant") {
            next[next.length - 1] = { ...last, streaming: false, error: error.message };
          }
          return next;
        });
      }
    } finally {
      if (idleTimeout != null) window.clearTimeout(idleTimeout);
      if (chatControllerRef.current === controller) {
        chatControllerRef.current = null;
        chatSessionIdRef.current = null;
      }
      setChatRunning(false);
    }
  }

  function stopFollowUp() {
    const activeController = chatControllerRef.current;
    const activeSessionId = chatSessionIdRef.current ?? useSessionStore.getState().session?.id;
    activeController?.abort();
    // 同时通知后端取消正在执行的 chat/stream，防止反代缓冲断开后后端继续消耗模型额度。
    if (activeController && activeSessionId) {
      void api(`/api/sessions/${activeSessionId}/cancel`, {
        method: "POST",
        timeoutMs: 10000,
      }).catch(() => null);
    }
  }

  return { startFollowUp, stopFollowUp, chatControllerRef, followUpInputRef };
}

export default useChatRunner;

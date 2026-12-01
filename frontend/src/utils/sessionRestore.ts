// 会话状态恢复纯函数：从完整 session payload 恢复分析结果 / 追问历史。
// 提取自 App.tsx（selectSession 与 retryAnalysis 共用），只做状态变换、
// 不持有任何 hook —— setter 由调用方注入，便于单测与复用。
import type {
  AnalysisResult,
  CompletedStep,
  FollowUpMessage,
  PlanStep,
  Session,
  ToolTraceItem,
} from "../types";

// setter 最小接口：只要求实际用到的成员（store setter 兼容值/函数两种
// 调用形式，满足这里的窄化签名）。
export interface SessionRestoreSetters {
  setResult: (value: AnalysisResult | null) => void;
  setPlan: (value: PlanStep[]) => void;
  setCompleted: (value: CompletedStep[]) => void;
}

// 将异构计划步骤（旧版/showcase 字符串数组或字段缺省对象）归一化为标准 PlanStep[]。
export function normalizePlanSteps(raw: unknown): PlanStep[] {
  if (!Array.isArray(raw)) return [];
  const out: PlanStep[] = [];
  for (const item of raw) {
    const idx = out.length + 1;
    if (typeof item === "string") {
      const title = item.trim();
      if (!title) continue;
      out.push({
        id: `step_${idx}`,
        title,
        instruction: "",
        success_criteria: "",
      });
      continue;
    }
    if (item && typeof item === "object") {
      const rec = item as Record<string, unknown>;
      const readStr = (key: string) =>
        typeof rec[key] === "string" ? (rec[key] as string).trim() : "";
      const id = readStr("id") || `step_${idx}`;
      const title =
        readStr("title") ||
        readStr("name") ||
        readStr("description") ||
        readStr("id") ||
        `步骤 ${idx}`;
      out.push({
        id,
        title,
        instruction: readStr("instruction"),
        success_criteria: readStr("success_criteria"),
      });
    }
  }
  return out;
}

// 将异构已完成步骤（字符串数组或标准 CompletedStep 对象）归一化为标准 CompletedStep[]。
export function normalizeCompletedSteps(raw: unknown): CompletedStep[] {
  if (!Array.isArray(raw)) return [];
  const out: CompletedStep[] = [];
  for (const item of raw) {
    if (typeof item === "string") {
      const text = item.trim();
      if (!text) continue;
      out.push({
        id: text,
        title: text,
        status: "completed",
      });
      continue;
    }
    if (item && typeof item === "object") {
      const rec = item as Record<string, unknown>;
      const readStr = (key: string) =>
        typeof rec[key] === "string" ? (rec[key] as string).trim() : "";
      const id = readStr("id") || readStr("title") || readStr("name") || `step_${out.length + 1}`;
      const title = readStr("title") || readStr("name") || readStr("description") || id;
      const rawStatus = rec.status;
      const status: CompletedStep["status"] =
        rawStatus === "running" ||
        rawStatus === "completed" ||
        rawStatus === "failed" ||
        rawStatus === "skipped"
          ? rawStatus
          : "completed";
      const normalized: CompletedStep = { id, title, status };
      if (typeof rec.summary === "string") {
        normalized.summary = rec.summary;
      }
      out.push(normalized);
    }
  }
  return out;
}

// 从 session.last_result（或最后一条 assistant 消息）恢复分析结果。
// 返回是否恢复出了结果——调用方据此决定后续提示。
export function restoreCompletedAnalysis(latest: Session, setters: SessionRestoreSetters): boolean {
  const { setResult, setPlan, setCompleted } = setters;
  const savedResult = latest.last_result;
  if (savedResult) {
    const normalizedPlan = normalizePlanSteps(savedResult.plan);
    const normalizedCompleted = normalizeCompletedSteps(savedResult.completed_steps);
    // 前端 UI 不消费 trace 字段，恢复时丢弃以减小内存占用；
    // 后端持久化时 trace 也已截断到最近 20 条，这里不再透传。
    setResult({
      response: savedResult.response,
      artifacts: savedResult.artifacts || latest.artifacts || [],
      dataset_profile: savedResult.dataset_profile || latest.profile,
      plan: normalizedPlan,
      completed_steps: normalizedCompleted,
      suggested_followups: savedResult.suggested_followups,
    });
    setPlan(normalizedPlan);
    setCompleted(normalizedCompleted);
    return true;
  }
  const assistantMessage = [...(latest.chat || [])]
    .reverse()
    .find((item) => item.role === "assistant" && !!item.content);
  if (!assistantMessage) return false;
  setResult({
    response: assistantMessage.content || "",
    trace: [],
    artifacts: latest.artifacts || [],
    dataset_profile: latest.profile,
    plan: [],
    completed_steps: [],
  });
  setPlan([]);
  setCompleted([]);
  return true;
}

// 从会话级内核快照恢复计划面板与工具时间线。
// last_result 只覆盖"已完成"的会话；运行中/中断/待审批的会话只有 kernel 里
// 有最新进度。调用方在 restoreCompletedAnalysis 之后调用本函数，内核里有
// 数据的字段才覆盖（空数组不抹掉已有结果）。
export interface KernelRestoreSetters {
  setPlan: (value: PlanStep[]) => void;
  setCompleted: (value: CompletedStep[]) => void;
  setPlanSource: (value: string) => void;
  setCurrentNodeTitle: (value: string) => void;
  setToolTrace: (value: ToolTraceItem[]) => void;
}

export function restoreKernel(
  latest: Session,
  setters: KernelRestoreSetters,
  translateNode?: (node: string) => string,
): boolean {
  const kernel = latest?.kernel;
  if (!kernel) return false;
  const normalizedPlan = normalizePlanSteps(kernel.plan);
  const normalizedCompleted = normalizeCompletedSteps(kernel.completed_steps);
  if (normalizedPlan.length) setters.setPlan(normalizedPlan);
  if (normalizedCompleted.length) setters.setCompleted(normalizedCompleted);
  if (kernel.plan_source) setters.setPlanSource(kernel.plan_source);
  if (kernel.tool_trace?.length) setters.setToolTrace(kernel.tool_trace);
  if (kernel.current_node) {
    setters.setCurrentNodeTitle(
      translateNode ? translateNode(kernel.current_node) : kernel.current_node,
    );
  }
  return true;
}

// 从 session.chat 恢复追问历史。chat 数组结构为
// [user(分析任务), assistant(分析报告), user(追问1), assistant(追问1回答), ...]，
// 跳过前两条（首轮分析对），后续的都是追问。
export function restoreFollowUps(
  latest: Session,
  setFollowUps: (value: FollowUpMessage[]) => void,
): void {
  const chat = latest?.chat || [];
  const tail = chat.length > 2 ? chat.slice(2) : [];
  // 恢复完整字段：除 role/content 外，还保留 tools（工具调用 chip）、
  // reasoning（思考过程）、usage（token 用量），让历史会话的追问回复
  // 仍能展示这些信息，而非降级为纯文本。
  setFollowUps(tail.map((item) => ({
    role: item.role,
    content: item.content || "",
    tools: item.tools,
    reasoning: item.reasoning,
    usage: item.usage,
  } as FollowUpMessage)));
}

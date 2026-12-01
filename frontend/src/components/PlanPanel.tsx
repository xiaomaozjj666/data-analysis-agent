import React, { useEffect, useMemo, useState } from "react";
import {
  Activity,
  AlertTriangle,
  Check,
  ChevronDown,
  ChevronUp,
  Circle,
  Clock,
  LoaderCircle,
  Network,
  RotateCcw,
  Rows3,
  Trash2,
} from "lucide-react";
import { ToolTraceItem } from "./ToolTraceItem";
import { useI18n, type MessageKey } from "../i18n";
import { formatDuration } from "../utils/format";
import { normalizeCompletedSteps, normalizePlanSteps } from "../utils/sessionRestore";
import type { CompletedStep, PlanStep, StepProgress, ToolTraceItem as ToolTraceItemType } from "../types";

const PHASE_LABEL_KEYS: { node: string; key: MessageKey }[] = [
  { node: "validate_dataset", key: "trace.phaseValidate" },
  { node: "plan_analysis", key: "trace.phasePlan" },
  { node: "execute_step", key: "trace.phaseExecute" },
  { node: "replan", key: "trace.phaseReplan" },
  { node: "finalize", key: "trace.phaseFinalize" },
];

function formatPhaseMs(ms: number): string {
  if (ms < 1000) return `${Math.round(ms)}ms`;
  return `${(ms / 1000).toFixed(1)}s`;
}

interface PlanPanelProps {
  plan: PlanStep[];
  completed?: CompletedStep[];
  running?: boolean;
  currentNodeTitle?: string;
  elapsedSeconds?: number | null;
  toolTrace?: ToolTraceItemType[];
  phaseTimings?: Record<string, number> | null;
  // Batch 4：计划审批 / 步骤进度 / 重跑入口
  //: 计划来源："fallback" = 模型未返回结构化计划，用的是内置模板
  planSource?: string;
  //: 最近一次重规划/收尾的原因（超预算、失败补偿等）
  replanReason?: string;
  awaitingApproval?: boolean;
  pendingObjective?: string;
  stepProgress?: StepProgress | null;
  onApprovePlan?: (editedPlan: PlanStep[]) => void;
  onCancelApproval?: () => void;
  onRerunFromStep?: (index: number) => void;
}

const PlanPanel = React.memo(function PlanPanel({
  plan,
  completed,
  running,
  currentNodeTitle,
  elapsedSeconds,
  toolTrace,
  phaseTimings,
  planSource,
  replanReason,
  awaitingApproval,
  pendingObjective,
  stepProgress,
  onApprovePlan,
  onCancelApproval,
  onRerunFromStep,
}: PlanPanelProps) {
  const { t } = useI18n();
  const normalizedPlan = useMemo(() => normalizePlanSteps(plan), [plan]);
  const normalizedCompleted = useMemo(() => normalizeCompletedSteps(completed), [completed]);
  const completedKeys = useMemo(() => {
    const keys = new Set<string>();
    for (const item of normalizedCompleted) {
      if (item.id) keys.add(item.id);
      if (item.title) keys.add(item.title);
    }
    if (Array.isArray(completed)) {
      for (const raw of completed as unknown[]) {
        if (typeof raw === "string" && raw.trim()) keys.add(raw.trim());
      }
    }
    return keys;
  }, [normalizedCompleted, completed]);
  const isStepDone = (step: PlanStep) =>
    (Boolean(step.id) && completedKeys.has(step.id)) ||
    (Boolean(step.title) && completedKeys.has(step.title));
  const doneCount = normalizedPlan.filter(isStepDone).length;
  const hasTiming = elapsedSeconds != null && elapsedSeconds >= 0;
  const elapsedLabel = running ? "已耗时" : normalizedPlan.length ? "总耗时" : "";
  const isCompleted = !running && normalizedPlan.length > 0;
  const [toolsExpanded, setToolsExpanded] = useState(false);
  const [phasesExpanded, setPhasesExpanded] = useState(true);
  const allTools = toolTrace || [];
  const TOOL_PREVIEW_COUNT = 8;
  const recentTools = toolsExpanded ? allTools : allTools.slice(-TOOL_PREVIEW_COUNT);
  const hasMoreTools = allTools.length > TOOL_PREVIEW_COUNT;

  const maxToolDurationMs = allTools.reduce(
    (max, item) => Math.max(max, typeof item.duration_ms === "number" ? item.duration_ms : 0),
    0,
  );
  const recoveredCallIds = new Set<string>();
  const failedToolNames = new Set<string>();
  for (const item of allTools) {
    if (item.status === "error") {
      failedToolNames.add(item.name);
    } else if (item.status === "done" && failedToolNames.has(item.name)) {
      recoveredCallIds.add(item.call_id);
      failedToolNames.delete(item.name);
    }
  }

  const phaseEntries = PHASE_LABEL_KEYS.filter(
    ({ node }) => typeof phaseTimings?.[node] === "number" && (phaseTimings[node] as number) > 0,
  ).map(({ node, key }) => ({
    node,
    label: t(key),
    ms: phaseTimings![node],
  }));

  // === 计划审批：本地编辑态 ===
  // awaitingApproval 变为 true 时初始化 editedPlan（深拷贝避免污染 store），
  // 用户可在 PlanPanel 内联编辑步骤标题/成功标准，删除或上下移动步骤。
  const [editMode, setEditMode] = useState(false);
  const [editedPlan, setEditedPlan] = useState<PlanStep[]>([]);

  useEffect(() => {
    if (awaitingApproval) {
      // 深拷贝 plan，避免直接 mutate store 中的引用
      setEditedPlan(normalizedPlan.map((step) => ({ ...step })));
      setEditMode(true);
    } else {
      setEditMode(false);
      setEditedPlan([]);
    }
  }, [awaitingApproval, normalizedPlan]);

  useEffect(() => {
    if (!editMode) return;
    const onKey = (event: KeyboardEvent) => {
      if (event.isComposing || event.keyCode === 229) return;
      if (!(event.metaKey || event.ctrlKey) || event.key !== "Enter" || editedPlan.length === 0) return;
      const target = event.target as HTMLElement | null;
      if (target?.closest(".metrics-editor, .conversation-thread")) return;
      event.preventDefault();
      onApprovePlan?.(editedPlan);
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [editMode, editedPlan, onApprovePlan]);

  // 更新步骤字段（title / success_criteria）
  const updateStep = (index: number, field: "title" | "success_criteria", value: string) => {
    setEditedPlan((prev) => prev.map((step, i) => (i === index ? { ...step, [field]: value } : step)));
  };

  // 删除步骤
  const deleteStep = (index: number) => {
    setEditedPlan((prev) => prev.filter((_, i) => i !== index));
  };

  // 移动步骤（up: -1, down: +1）
  const moveStep = (index: number, direction: -1 | 1) => {
    setEditedPlan((prev) => {
      const target = index + direction;
      if (target < 0 || target >= prev.length) return prev;
      const next = [...prev];
      [next[index], next[target]] = [next[target], next[index]];
      return next;
    });
  };

  // 批准当前编辑后的计划并触发执行
  const approvePlan = () => {
    if (!onApprovePlan) return;
    onApprovePlan(editedPlan);
  };

  // 取消审批：丢弃编辑并通知上层
  const cancelApproval = () => {
    if (!onCancelApproval) return;
    onCancelApproval();
  };

  // 还原为原始计划：丢弃全部编辑（改动/删除/排序），重新深拷贝 store
  // 中的原始 plan。改乱了不用逐项恢复，一键回到模型生成的版本。
  const resetPlan = () => {
    setEditedPlan(normalizedPlan.map((step) => ({ ...step })));
  };
  // 是否有可还原的改动：无改动时禁用按钮，避免无意义点击
  const planEdited = JSON.stringify(editedPlan) !== JSON.stringify(normalizedPlan);

  const renderApproval = () =>
    editMode ? (
      <div className="plan-approval-actions">
        <button
          type="button"
          className="plan-reset-btn"
          onClick={resetPlan}
          disabled={!planEdited}
          title="丢弃所有编辑，恢复为模型生成的原始计划"
        >
          <RotateCcw size={12} />
          还原
        </button>
        <button type="button" className="cancel-btn" onClick={cancelApproval}>
          取消
        </button>
        <button type="button" className="approve-btn" onClick={approvePlan} disabled={editedPlan.length === 0}>
          批准并执行
        </button>
      </div>
    ) : null;

  return (
    <aside className={`plan-panel ${editMode ? "is-reviewing" : ""}`} aria-label="执行记录">
      <div className="panel-heading">
        <div>
          <span className="section-kicker">{editMode ? "待你确认" : "执行记录"}</span>
          <h2>{editMode ? "审阅计划" : "分析进度"}</h2>
        </div>
        <div className="panel-meta">
          {hasTiming && elapsedLabel && (
            <span
              className={`elapsed-chip ${running ? "is-running" : isCompleted ? "is-done" : ""}`}
              title={running ? "本次分析已运行时长" : "本次分析总耗时"}
            >
              <Clock size={11} />
              <span className="elapsed-label">{elapsedLabel}</span>
              <span className="elapsed-value">{formatDuration(elapsedSeconds ?? null)}</span>
            </span>
          )}
          <span className={`run-state ${running ? "is-running" : editMode ? "is-running" : isCompleted ? "is-done" : ""}`}>
            {running ? (
              <span className="status-dot" aria-hidden="true" />
            ) : isCompleted ? (
              <Check size={11} />
            ) : (
              <Circle size={7} />
            )}
            {running ? "运行中" : editMode ? "待审阅" : isCompleted ? "已完成" : "待开始"}
          </span>
        </div>
      </div>

      {/* 计划降级提示：模型没返回结构化计划时后端用内置模板兜底。
          不提示的话，用户看到的是一份"正常但很泛"的计划，无从判断模型是否
          真的参与了规划（这正是本项目踩过的坑：thinking 模式拒绝 tool_choice，
          planner 100% 失败却只有日志知道）。 */}
      {editMode && pendingObjective && (
        <p className="plan-objective-banner">
          围绕这个问题：{pendingObjective}
        </p>
      )}

      {planSource === "fallback" && normalizedPlan.length > 0 && (
        <p className="plan-fallback-note" role="status">
          <AlertTriangle size={12} aria-hidden="true" />
          模型未能返回结构化计划，以下为内置默认步骤（可编辑后重试以获得更贴合的方案）。
        </p>
      )}

      {/* 重规划/收尾原因：计划被调整或提前结束时说明理由（例如"已用完分析预算"），
          否则用户只看到步骤变少，无从判断是失败还是主动收敛。 */}
      {replanReason && normalizedPlan.length > 0 && (
        <p className="plan-fallback-note" role="status">
          <AlertTriangle size={12} aria-hidden="true" />
          {replanReason}
        </p>
      )}

      {running && currentNodeTitle && (
        <div className="current-node" role="status" aria-live="polite">
          <LoaderCircle size={12} className="spin" />
          <span>{currentNodeTitle}</span>
        </div>
      )}

      {/* 步骤内进度：后端在执行单步时推送 step_progress，
          展示"步骤 2/4 · 第 3 次工具调用 · 预估 60%"的复合进度，
          让用户同时看到全局位置与步骤内位置；旧事件无步骤序号时隐藏前缀 */}
      {running && stepProgress && (
        <div className="step-progress" aria-live="polite">
          <div className="step-progress-bar">
            <span style={{ width: `${stepProgress.progress}%` }} />
          </div>
          <small>
            {(stepProgress.stepIndex ?? 0) > 0 && (stepProgress.totalSteps ?? 0) > 0 && (
              <strong className="step-progress-step">步骤 {stepProgress.stepIndex}/{stepProgress.totalSteps} · </strong>
            )}
            {stepProgress.message}
            {" · 预估 "}
            {stepProgress.progress}%
          </small>
        </div>
      )}

      {normalizedPlan.length > 0 && !editMode && (
        <div className="progress-line" aria-label={`已完成 ${doneCount}/${normalizedPlan.length}`}>
          <span style={{ width: `${(doneCount / normalizedPlan.length) * 100}%` }} />
        </div>
      )}

      {!normalizedPlan.length ? (
        <div className="plan-empty">
          <Rows3 size={18} />
          <p>点「生成计划」后，步骤会在这里等你核对再执行。</p>
        </div>
      ) : editMode ? (
        // === 编辑模式：每步可改标题/成功标准，可删除、上下移动 ===
        <ol className={`plan-list ${editMode ? "editable" : ""}`}>
          {editedPlan.map((step, index) => (
            <li key={`${step.id}-${index}`}>
              <span className="step-mark">{index + 1}</span>
              <div className="step-edit-body">
                <label className="step-edit-field">
                  <span>步骤标题</span>
                  <input
                    type="text"
                    value={step.title}
                    onChange={(e) => updateStep(index, "title", e.target.value)}
                    placeholder="例如：检查缺失值"
                  />
                </label>
                <label className="step-edit-field">
                  <span>成功标准</span>
                  <input
                    type="text"
                    value={step.success_criteria}
                    onChange={(e) => updateStep(index, "success_criteria", e.target.value)}
                    placeholder="例如：输出缺失统计表"
                  />
                </label>
                <div className="step-edit-controls">
                  <button
                    type="button"
                    title="上移"
                    aria-label={`上移步骤 ${index + 1}`}
                    onClick={() => moveStep(index, -1)}
                    disabled={index === 0}
                  >
                    <ChevronUp size={12} aria-hidden="true" />
                  </button>
                  <button
                    type="button"
                    title="下移"
                    aria-label={`下移步骤 ${index + 1}`}
                    onClick={() => moveStep(index, 1)}
                    disabled={index === editedPlan.length - 1}
                  >
                    <ChevronDown size={12} aria-hidden="true" />
                  </button>
                  <button
                    type="button"
                    title="删除"
                    aria-label={`删除步骤 ${index + 1}`}
                    onClick={() => deleteStep(index)}
                  >
                    <Trash2 size={12} aria-hidden="true" />
                  </button>
                </div>
              </div>
            </li>
          ))}
        </ol>
      ) : (
        <ol className="plan-list">
          {normalizedPlan.map((step, index) => {
            const done = isStepDone(step);
            const active = running && !done && normalizedPlan.slice(0, index).every(isStepDone);
            // 已完成步骤允许从此处重跑：截断 completed 至 index 之前的步骤
            const canRerun = !!onRerunFromStep && done && !running && !awaitingApproval;
            return (
              <li key={`${step.id}-${index}`} className={done ? "done" : active ? "active" : ""}>
                <span className="step-mark">{done ? <Check size={13} /> : index + 1}</span>
                <div>
                  <strong>{step.title}</strong>
                  {step.success_criteria && <p>{step.success_criteria}</p>}
                </div>
                {canRerun && (
                  <button
                    type="button"
                    className="step-rerun"
                    onClick={() => onRerunFromStep?.(index)}
                    title={`从此步骤重新执行（保留前 ${index} 步结果）`}
                  >
                    重跑从此处
                  </button>
                )}
              </li>
            );
          })}
        </ol>
      )}

      {renderApproval()}

      {phaseEntries.length > 0 && (
        <div className="phase-timings" aria-label={t("trace.phaseTimings")}>
          <button
            type="button"
            className="phase-timings-toggle"
            onClick={() => setPhasesExpanded((v) => !v)}
            aria-expanded={phasesExpanded}
          >
            <Clock size={11} aria-hidden="true" />
            <span>{t("trace.phaseTimings")}</span>
            {phasesExpanded ? <ChevronUp size={11} aria-hidden="true" /> : <ChevronDown size={11} aria-hidden="true" />}
          </button>
          {phasesExpanded && (
            <div className="phase-timings-summary">
              {phaseEntries.map((item, idx) => (
                <React.Fragment key={item.node}>
                  {idx > 0 && <span className="phase-timings-sep">·</span>}
                  <span className="phase-timing-item">
                    {item.label} <strong>{formatPhaseMs(item.ms)}</strong>
                  </span>
                </React.Fragment>
              ))}
            </div>
          )}
        </div>
      )}

      {/* 工具调用时间线：实时展示 ReAct 内部工具调用，让用户看到"正在读取数据
          → 正在清洗 → 正在生成图表"的过程，而不是只看到"正在执行 (2/4)"等 30 秒 */}
      {recentTools.length > 0 && (
        <div className="tool-trace" aria-label="工具调用时间线">
          <div className="tool-trace-label">
            <Activity size={12} />
            <span>工具调用</span>
            <small>{allTools.length}</small>
          </div>
          <ul className="tool-trace-list">
            {recentTools.map((tool) => (
              <ToolTraceItem
                key={tool.call_id}
                tool={tool}
                maxDurationMs={maxToolDurationMs}
                recovered={recoveredCallIds.has(tool.call_id)}
              />
            ))}
          </ul>
          {hasMoreTools && (
            <button
              type="button"
              className="tool-trace-toggle"
              onClick={() => setToolsExpanded((v) => !v)}
              aria-expanded={toolsExpanded}
            >
              {toolsExpanded ? "收起" : `展开全部 (${allTools.length})`}
            </button>
          )}
        </div>
      )}

      <div className="architecture-note">
        <Network size={14} />
        <span>Plan &amp; Execute</span>
        <i />
        <span>ReAct</span>
      </div>
    </aside>
  );
});

export default PlanPanel;

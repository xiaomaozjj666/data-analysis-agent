import "@testing-library/jest-dom/vitest";
import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import PlanPanel from "../PlanPanel";
import type { PlanStep, ToolTraceItem as ToolTraceItemType } from "../../types";

const PLAN: PlanStep[] = [
  { id: "p1", title: "检查数据", instruction: "i1", success_criteria: "输出统计" },
  { id: "p2", title: "生成图表", instruction: "i2", success_criteria: "输出图片" },
];

function renderPanel(overrides: Record<string, unknown> = {}) {
  const props = { plan: PLAN, ...overrides };
  return render(<PlanPanel {...props} />);
}

describe("PlanPanel", () => {
  it("无计划时展示空态", () => {
    renderPanel({ plan: [] });
    expect(screen.getByText(/点「生成计划」后/)).toBeInTheDocument();
  });

  it("运行中展示当前节点、耗时与步骤内进度", () => {
    renderPanel({
      plan: PLAN,
      completed: [{ id: "p1", title: "检查数据", status: "completed" }],
      running: true,
      currentNodeTitle: "执行第 2 步",
      elapsedSeconds: 65,
      stepProgress: { progress: 60, toolCalls: 3, message: "读取数据", stepIndex: 2, totalSteps: 4 },
    });
    expect(screen.getByText("执行第 2 步")).toBeInTheDocument();
    expect(screen.getByText(/步骤 2\/4/)).toBeInTheDocument();
    expect(screen.getByText(/读取数据/)).toBeInTheDocument();
    expect(screen.getByText("运行中")).toBeInTheDocument();
    expect(screen.getByText("已耗时")).toBeInTheDocument();
  });

  it("旧版 step_progress 无步骤序号时隐藏前缀", () => {
    const { container } = renderPanel({
      plan: PLAN,
      running: true,
      stepProgress: { progress: 30, toolCalls: 1, message: "整理中" },
    });
    expect(container.querySelector(".step-progress-step")).toBeNull();
  });

  it("计划降级与重规划原因给出说明，完成后展示已完成", () => {
    renderPanel({
      plan: PLAN,
      completed: [
        { id: "p1", title: "检查数据", status: "completed" },
        { id: "p2", title: "生成图表", status: "completed" },
      ],
      planSource: "fallback",
      replanReason: "已用完分析预算，提前收尾。",
      elapsedSeconds: 100,
    });
    expect(screen.getByText(/内置默认步骤/)).toBeInTheDocument();
    expect(screen.getByText("已用完分析预算，提前收尾。")).toBeInTheDocument();
    expect(screen.getByText("已完成")).toBeInTheDocument();
    expect(screen.getByText("总耗时")).toBeInTheDocument();
  });

  it("已完成步骤可从这里重跑", () => {
    const onRerunFromStep = vi.fn();
    renderPanel({
      plan: PLAN,
      completed: [{ id: "p1", title: "检查数据", status: "completed" }],
      onRerunFromStep,
    });
    fireEvent.click(screen.getByRole("button", { name: "重跑从此处" }));
    expect(onRerunFromStep).toHaveBeenCalledWith(0);
  });

  it("工具调用超过 8 条时支持展开全部", () => {
    const tools: ToolTraceItemType[] = Array.from({ length: 9 }, (_, index) => ({
      call_id: `c${index}`,
      name: "inspect_data",
      status: "done",
      duration_ms: index,
    }));
    const { container } = renderPanel({ plan: PLAN, toolTrace: tools });
    expect(container.querySelectorAll(".tool-trace-item")).toHaveLength(8);
    fireEvent.click(screen.getByRole("button", { name: /展开全部 \(9\)/ }));
    expect(container.querySelectorAll(".tool-trace-item")).toHaveLength(9);
    fireEvent.click(screen.getByRole("button", { name: "收起" }));
    expect(container.querySelectorAll(".tool-trace-item")).toHaveLength(8);
  });

  it("审批模式可编辑标题 / 成功标准并批准", () => {
    const onApprovePlan = vi.fn();
    const { container } = renderPanel({ awaitingApproval: true, pendingObjective: "检查销售", onApprovePlan });
    expect(screen.getByText(/围绕这个问题：检查销售/)).toBeInTheDocument();
    expect(screen.getByText("待审阅")).toBeInTheDocument();

    const inputs = container.querySelectorAll<HTMLInputElement>(".step-edit-field input");
    fireEvent.change(inputs[0], { target: { value: "检查缺失值" } });
    fireEvent.change(inputs[1], { target: { value: "输出缺失统计" } });
    fireEvent.click(screen.getByRole("button", { name: "批准并执行" }));

    expect(onApprovePlan).toHaveBeenCalledWith([
      { ...PLAN[0], title: "检查缺失值", success_criteria: "输出缺失统计" },
      PLAN[1],
    ]);
  });

  it("审批模式支持上移 / 下移 / 删除 / 还原 / 取消，图标按钮具备 aria-label", () => {
    const onApprovePlan = vi.fn();
    const onCancelApproval = vi.fn();
    const { container } = renderPanel({ awaitingApproval: true, onApprovePlan, onCancelApproval });

    const controls = () => Array.from(container.querySelectorAll(".step-edit-controls button"));
    // 图标按钮应有可读的无障碍名称
    expect(screen.getByRole("button", { name: "上移步骤 1" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "下移步骤 1" })).toBeEnabled();
    expect(screen.getByRole("button", { name: "删除步骤 1" })).toBeEnabled();
    expect(screen.getByRole("button", { name: "下移步骤 2" })).toBeDisabled();
    // 第一步不能上移，最后一步不能下移
    expect(controls()[0]).toBeDisabled();
    expect(controls().at(-2)).toBeDisabled();

    fireEvent.click(controls()[1]); // 第一步下移
    let inputs = container.querySelectorAll<HTMLInputElement>(".step-edit-field input");
    expect(inputs[0].value).toBe("生成图表");

    // 还原回原始顺序，还原按钮随即禁用
    fireEvent.click(screen.getByRole("button", { name: "还原" }));
    inputs = container.querySelectorAll<HTMLInputElement>(".step-edit-field input");
    expect(inputs[0].value).toBe("检查数据");
    expect(screen.getByRole("button", { name: "还原" })).toBeDisabled();

    // 删除全部步骤后批准按钮禁用
    fireEvent.click(controls()[2]);
    fireEvent.click(controls()[2]);
    expect(container.querySelectorAll(".step-edit-field")).toHaveLength(0);
    expect(screen.getByRole("button", { name: "批准并执行" })).toBeDisabled();

    fireEvent.click(screen.getByRole("button", { name: "取消" }));
    expect(onCancelApproval).toHaveBeenCalled();
  });

  it("审批模式支持 Ctrl+Enter 快捷批准，IME 合成中不触发", () => {
    const onApprovePlan = vi.fn();
    renderPanel({ awaitingApproval: true, onApprovePlan });
    fireEvent.keyDown(document.body, { key: "Enter", ctrlKey: true, keyCode: 229 });
    expect(onApprovePlan).not.toHaveBeenCalled();
    fireEvent.keyDown(document.body, { key: "Enter", ctrlKey: true });
    expect(onApprovePlan).toHaveBeenCalledTimes(1);
  });

  it("审批取消或计划为空时 Ctrl+Enter 不触发", () => {
    const onApprovePlan = vi.fn();
    const { rerender } = renderPanel({ onApprovePlan });
    fireEvent.keyDown(document.body, { key: "Enter", ctrlKey: true });
    expect(onApprovePlan).not.toHaveBeenCalled();

    rerender(<PlanPanel plan={[]} awaitingApproval onApprovePlan={onApprovePlan} />);
    fireEvent.keyDown(document.body, { key: "Enter", ctrlKey: true });
    expect(onApprovePlan).not.toHaveBeenCalled();
  });

  it("渲染阶段耗时摘要（支持折叠）以及工具瀑布条与重试恢复徽标", () => {
    const tools: ToolTraceItemType[] = [
      {
        call_id: "t1",
        name: "run_python_code",
        status: "error",
        duration_ms: 500,
        output_preview: "KeyError",
      },
      {
        call_id: "t2",
        name: "run_python_code",
        status: "done",
        duration_ms: 1000,
        output_preview: '{"ok": true}',
      },
    ];
    const { container } = renderPanel({
      plan: PLAN,
      toolTrace: tools,
      phaseTimings: { plan_analysis: 2100, execute_step: 14300, finalize: 4800 },
    });

    expect(screen.getByText("阶段耗时")).toBeInTheDocument();
    expect(container.textContent).toContain("规划 2.1s");
    expect(container.textContent).toContain("执行 14.3s");
    expect(container.textContent).toContain("汇总 4.8s");

    // 折叠与展开阶段耗时
    fireEvent.click(screen.getByRole("button", { name: /阶段耗时/ }));
    expect(container.querySelector(".phase-timings-summary")).toBeNull();

    // 瀑布条与失败/重试后恢复徽标
    expect(screen.getByText("失败")).toBeInTheDocument();
    expect(screen.getByText("重试后恢复")).toBeInTheDocument();
    const bars = container.querySelectorAll<HTMLElement>(".tool-waterfall-bar");
    expect(bars).toHaveLength(2);
    expect(bars[0].style.width).toBe("50%");
    expect(bars[1].style.width).toBe("100%");
  });

  it("防御性兼容字符串数组 plan 与 completed（完整显示中文步骤标题与已完成标记）", () => {
    const { container } = renderPanel({
      plan: ["订阅明细与 Cohort 口径校验", "NRR 与流失预警行动方案"],
      completed: ["订阅明细与 Cohort 口径校验", "NRR 与流失预警行动方案"],
    });
    expect(screen.getByText("订阅明细与 Cohort 口径校验")).toBeInTheDocument();
    expect(screen.getByText("NRR 与流失预警行动方案")).toBeInTheDocument();
    expect(container.querySelectorAll(".plan-list li.done")).toHaveLength(2);
    expect(screen.getByLabelText("已完成 2/2")).toBeInTheDocument();
  });
});

import "@testing-library/jest-dom/vitest";
import { act, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  useAnalysisStore,
  useAuthStore,
  useBusyStore,
  useChatStore,
  useConfigStore,
  useErrorStore,
  useHistoryStore,
  useKeyStore,
  useReasoningStore,
  useRetryStore,
  useSessionStore,
  useTimerStore,
  useToolTraceStore,
  useUIStore,
} from "../../store/useAppStore";

function resetStores() {
  for (const store of [
    useAnalysisStore, useAuthStore, useBusyStore, useChatStore, useConfigStore,
    useErrorStore, useHistoryStore, useKeyStore, useReasoningStore, useRetryStore,
    useSessionStore, useTimerStore, useToolTraceStore, useUIStore,
  ] as { getInitialState: () => unknown; setState: (state: unknown, replace: true) => void }[]) {
    store.setState(store.getInitialState(), true);
  }
}

// App 渲染冒烟测试：鉴权引导 → 主壳（侧栏 + 空工作台）完整挂载。
// 本轮把 App.tsx 的历史同步 / 会话操作 / 任务输入区 / Tab 导航拆分到
// 多个 hook 与组件后，需要一个端到端渲染测试兜住 hook 顺序与接线错误
//（此前只有 tsc / build，抓不住运行时的 hook 时序问题）。

// mock api 请求层（App 与 useAuthBootstrap/useHistorySync 共用同一模块）
const apiMock = vi.fn();
vi.mock("../../utils/api", async () => {
  const actual = await vi.importActual<typeof import("../../utils/api")>("../../utils/api");
  return { ...actual, api: (...args: unknown[]) => apiMock(...args) };
});

// EmptyWorkspace 的 DotField 用 canvas 2d 画点阵，jsdom 无 canvas 实现
// （getContext 返回 null），用 no-op 代理兜底。
beforeEach(() => {
  resetStores();
  // jsdom 无 IntersectionObserver：stub 为"立即可见"。
  // framer-motion 的 whileInView（EmptyWorkspace）与自研 useInView 均依赖。
  class IntersectionObserverStub {
    callback: IntersectionObserverCallback;
    constructor(callback: IntersectionObserverCallback) {
      this.callback = callback;
    }
    observe(target: Element) {
      this.callback(
        [{ isIntersecting: true, target } as unknown as IntersectionObserverEntry],
        this as unknown as IntersectionObserver,
      );
    }
    unobserve() {}
    disconnect() {}
    takeRecords() {
      return [];
    }
  }
  vi.stubGlobal("IntersectionObserver", IntersectionObserverStub);
  // 兜底 fetch：正常路径全部走 mock 的 api()，若有遗漏调用方也不至于
  // 产生未处理 rejection
  vi.stubGlobal(
    "fetch",
    vi.fn(() =>
      Promise.resolve(new Response(JSON.stringify({}), { status: 200 })),
    ),
  );
  const noopCtx = new Proxy(
    {},
    {
      get: (_target, prop) => {
        if (prop === "canvas") return undefined;
        return () => noopCtx;
      },
      set: () => true,
    },
  ) as unknown as CanvasRenderingContext2D;
  vi.spyOn(HTMLCanvasElement.prototype, "getContext").mockReturnValue(noopCtx);
});

afterEach(() => {
  resetStores();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
  apiMock.mockReset();
});

describe("App 渲染冒烟", () => {
  it(
    "鉴权免登时完整挂载主壳：侧栏 wordmark + 空工作台",
    async () => {
    apiMock.mockImplementation((url: string) => {
      if (url.startsWith("/api/auth")) {
        return Promise.resolve({ required: false, authenticated: true });
      }
      if (url.startsWith("/api/settings")) {
        return Promise.resolve({
          provider: "deepseek",
          model: "deepseek-chat",
          configured: false,
          thinking_enabled: false,
          reasoning_effort: "medium",
          max_iterations: 24,
          max_plan_steps: 8,
          max_tool_calls_per_step: 6,
          langsmith_tracing: true,
          langsmith_status: "missing_key",
          storage_status: "ok",
          max_upload_bytes: 52_428_800,
        });
      }
      if (url === "/api/sessions/sample?audit=true" || url === "/api/sessions/sample?kind=sales_audit") {
        return Promise.resolve({
          id: "sample",
          filename: "sample_sales_audit.csv",
          preview: [],
          profile: { rows: 21, columns: 8 },
          artifacts: [],
          analysis_status: "idle",
        });
      }
      if (url.startsWith("/api/sessions")) {
        return Promise.resolve({ sessions: [] });
      }
      return Promise.resolve({});
    });

    const { default: App } = await import("../../App");
    render(<App />);
    // 冲刷鉴权引导的 promise 链（auth → settings → authReady）
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });

    // 鉴权就绪后：侧栏 wordmark 与空工作台标题出现
    expect(await screen.findByText("数据台")).toBeInTheDocument();
    // SplitText/ShinyText 会把标题拆成单字 span，用 textContent 匹配 h2
    expect(
      screen.getByText((_content, el) => el?.tagName === "H2" && el.textContent === "从一份数据开始"),
    ).toBeInTheDocument();
    // 历史列表拉取已被触发（鉴权通过后 fetchHistory，带移动网络抖动重试）
    expect(apiMock).toHaveBeenCalledWith("/api/sessions?limit=100", { retries: 2 });
    expect(screen.getByText("未配置（可选）")).toBeInTheDocument();
    expect(screen.queryByRole("dialog", { name: "模型设置" })).not.toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "体验简报核验" }));
    expect(
      await screen.findByRole("tab", { name: "简报核验", selected: true }, { timeout: 10000 }),
    ).toBeInTheDocument();
    // SalesAudit 为 React.lazy 懒加载，并发 jsdom + v8 coverage 下冷导入可能超过默认 1s
    const showcase = await screen.findByRole(
      "region",
      { name: "有据经营简报路演" },
      { timeout: 10000 },
    );
    expect(showcase).toHaveTextContent("462");
    expect(showcase).toHaveTextContent("按 COUNT(DISTINCT order_id) 计算");
    fireEvent.click(screen.getByRole("button", { name: "草稿工作台" }));
    const draft = screen.getByRole<HTMLTextAreaElement>("textbox", { name: "简报草稿" });
    expect(draft.value).toContain("订单数：462 笔");
    },
    // 整壳挂载是本套件里最重的用例，耗时随机器负载波动极大：热机约 7s，
    // 12 个 jsdom worker 并行 + 机器同时跑别的重活时实测超过 30s，
    // 会偶发超时（本地实测 34.6s 被拦）。放宽到 90s：这个用例的价值是
    // "整壳能挂载"，不是"挂载快"；真挂起仍会被拦住。
    90000,
  );

  it(
    "从历史打开 seed 的销售核验会话时进入简报核验且草稿非空",
    async () => {
      const historyItem = {
        id: "seed-audit",
        filename: "sample_sales_audit.csv",
        title: "经营简报核验",
        analysis_status: "idle",
        created_at: Math.floor(Date.now() / 1000),
      };
      apiMock.mockImplementation((url: string) => {
        if (url.startsWith("/api/auth")) {
          return Promise.resolve({ required: false, authenticated: true });
        }
        if (url.startsWith("/api/settings")) {
          return Promise.resolve({
            provider: "deepseek",
            model: "deepseek-chat",
            configured: false,
            thinking_enabled: false,
            reasoning_effort: "medium",
            max_iterations: 24,
            max_plan_steps: 8,
            max_tool_calls_per_step: 6,
            langsmith_tracing: true,
            langsmith_status: "missing_key",
            storage_status: "ok",
            max_upload_bytes: 52_428_800,
          });
        }
        if (url === "/api/sessions?limit=100") {
          return Promise.resolve({ sessions: [historyItem] });
        }
        if (url === "/api/sessions/seed-audit") {
          return Promise.resolve({
            ...historyItem,
            preview: [{ order_id: "1", sales: "1", quantity: "1" }],
            profile: { rows: 21, columns: 8 },
            artifacts: [],
            // 历史列表接口通常不带 demo，这里模拟完整会话里的 demo 元数据。
            demo: {
              kind: "sales_audit",
              title: "经营简报核验",
              blurb: "草稿把销量当成订单数。",
              highlight: "复算与证据包",
              open_audit: true,
            },
          });
        }
        return Promise.resolve({});
      });

      const { default: App } = await import("../../App");
      render(<App />);
      await act(async () => {
        await Promise.resolve();
        await Promise.resolve();
      });

      const sidebar = document.getElementById("app-sidebar");
      expect(sidebar).not.toBeNull();
      const sidebarQueries = within(sidebar!);
      fireEvent.click(await sidebarQueries.findByRole("button", { name: /历史会话/ }));
      fireEvent.click(
        await sidebarQueries.findByRole("button", { name: /^经营简报核验/ }),
      );
      expect(apiMock).toHaveBeenCalledWith("/api/sessions/seed-audit", { retries: 2 });

      expect(
        await screen.findByRole("tab", { name: "简报核验", selected: true }, { timeout: 10000 }),
      ).toBeInTheDocument();
      fireEvent.click(
        await screen.findByRole("button", { name: "草稿工作台" }, { timeout: 10000 }),
      );
      const draft = screen.getByRole<HTMLTextAreaElement>("textbox", {
        name: "简报草稿",
      });
      expect(draft.value).toContain("订单数：462 笔");
    },
    90000,
  );
});

/// <reference types="vitest/globals" />
import "@testing-library/jest-dom/vitest";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import SqlExplorer, { buildCsvBlob } from "../SqlExplorer";

// jsdom 没有 ResizeObserver（DataTable 虚拟滚动依赖）
class ResizeObserverMock {
  observe() {}
  unobserve() {}
  disconnect() {}
}
globalThis.ResizeObserver = ResizeObserverMock as unknown as typeof ResizeObserver;

const SCHEMA_PAYLOAD = {
  source: "活动数据集（表名 data）",
  source_kind: "dataframe",
  table_count: 1,
  tables: [
    {
      table: "data",
      row_count: 120,
      columns: [
        { name: "region", type: "object", not_null: true },
        { name: "sales", type: "float64", not_null: false },
      ],
    },
  ],
  rls_active: true,
  pii_columns: ["phone"],
};

const QUERY_PAYLOAD = {
  columns: ["region", "total_sales"],
  rows: [
    { region: "华东", total_sales: 1200 },
    { region: "华南", total_sales: 850 },
  ],
  row_count: 2,
  truncated: false,
  elapsed_ms: 9,
  source: "活动数据集（表名 data）",
  table_names: ["data"],
};

function makeResponse(body: unknown, status = 200) {
  return {
    ok: status >= 200 && status < 300,
    status,
    headers: new Headers({ "content-type": "application/json" }),
    json: async () => body,
    text: async () => JSON.stringify(body),
  } as unknown as Response;
}

describe("SqlExplorer", () => {
  beforeEach(() => {
    vi.restoreAllMocks();
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("加载表结构、支持点击字段与模板插入、Ctrl+Enter 执行并渲染 DataTable 与导出 CSV", async () => {
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes("/sql/schema")) return makeResponse(SCHEMA_PAYLOAD);
      if (url.includes("/sql/query")) return makeResponse(QUERY_PAYLOAD);
      return makeResponse({}, 404);
    });
    vi.stubGlobal("fetch", fetchMock);

    const createObjectURL = vi.fn(() => "blob:mock-csv");
    const revokeObjectURL = vi.fn();
    vi.stubGlobal("URL", {
      ...URL,
      createObjectURL,
      revokeObjectURL,
    });
    const clickSpy = vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => {});

    const onAskAiWithSql = vi.fn();
    render(
      <SqlExplorer
        sessionId="s-sql"
        columnInfo={[
          { name: "region", dtype: "object", unique: 3, missing: 0, role: "categorical" },
          { name: "sales", dtype: "float64", unique: 100, missing: 4, role: "numeric" },
        ]}
        onAskAiWithSql={onAskAiWithSql}
      />,
    );

    await waitFor(() => expect(screen.getByText("已启用行级权限")).toBeInTheDocument());
    expect(screen.getByText("PII 列已脱敏")).toBeInTheDocument();

    // 点击模板替换 SQL
    fireEvent.click(screen.getByRole("button", { name: "按 region 汇总 sales" }));
    const editor = screen.getByRole("textbox", { name: "只读 SQL 查询输入框" }) as HTMLTextAreaElement;
    expect(editor.value).toContain("GROUP BY region");
    expect(editor.value).toContain("SUM(sales)");

    // 点击列 chip 在光标处插入列名
    editor.setSelectionRange(editor.value.length, editor.value.length);
    fireEvent.click(screen.getByTitle("sales (float64)"));
    expect(editor.value.endsWith("sales")).toBe(true);

    // Ctrl+Enter 执行查询
    fireEvent.change(editor, { target: { value: "SELECT region, SUM(sales) AS total_sales FROM data GROUP BY region" } });
    fireEvent.keyDown(editor, { key: "Enter", ctrlKey: true });

    await waitFor(() => expect(screen.getByText("9ms · 2 行")).toBeInTheDocument());
    expect(screen.getByText("华东")).toBeInTheDocument();
    expect(screen.getByText("1200")).toBeInTheDocument();

    // 导出 CSV（含 UTF-8 BOM）
    fireEvent.click(screen.getByRole("button", { name: /导出结果 CSV/ }));
    expect(createObjectURL).toHaveBeenCalledTimes(1);
    expect(clickSpy).toHaveBeenCalledTimes(1);
    expect(revokeObjectURL).toHaveBeenCalledWith("blob:mock-csv");

    // 发给 AI 分析此查询
    fireEvent.click(screen.getByRole("button", { name: /发给 AI 分析此查询/ }));
    expect(onAskAiWithSql).toHaveBeenCalledWith(
      "SELECT region, SUM(sales) AS total_sales FROM data GROUP BY region",
    );
  });

  it("SQL 执行失败时清晰展示错误，0 行时展示空结果提示", async () => {
    let call = 0;
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes("/sql/schema")) return makeResponse(SCHEMA_PAYLOAD);
      call += 1;
      if (call === 1) {
        return makeResponse({ detail: "DROP 会删除表或索引，已拒绝" }, 422);
      }
      return makeResponse({ ...QUERY_PAYLOAD, rows: [], row_count: 0, truncated: true });
    });
    vi.stubGlobal("fetch", fetchMock);

    render(<SqlExplorer sessionId="s-err" />);
    await waitFor(() => expect(screen.getByRole("button", { name: /运行查询/ })).toBeEnabled());

    const editor = screen.getByRole("textbox", { name: "只读 SQL 查询输入框" });
    fireEvent.change(editor, { target: { value: "DROP TABLE data" } });
    // IME 合成中按 Ctrl+Enter 不应触发执行
    fireEvent.keyDown(editor, { key: "Enter", ctrlKey: true, keyCode: 229 });
    expect(call).toBe(0);

    fireEvent.click(screen.getByRole("button", { name: /运行查询/ }));
    await waitFor(() => expect(screen.getByRole("alert")).toHaveTextContent("DROP"));

    fireEvent.change(editor, { target: { value: "SELECT * FROM data WHERE 1=0" } });
    fireEvent.click(screen.getByRole("button", { name: /运行查询/ }));
    await waitFor(() => expect(screen.getByText("查询执行成功，但返回 0 行结果。")).toBeInTheDocument());
    expect(screen.getByText(/已截断至上限/)).toBeInTheDocument();
  });

  it("buildCsvBlob 生成带 UTF-8 BOM 与 RFC 4180 转义的 CSV", async () => {
    const blob = buildCsvBlob(["name", "note"], [{ name: "华东", note: '含,逗号与"引号"' }]);
    const bytes = new Uint8Array(await blob.arrayBuffer());
    // UTF-8 BOM: EF BB BF
    expect(bytes[0]).toBe(0xef);
    expect(bytes[1]).toBe(0xbb);
    expect(bytes[2]).toBe(0xbf);
    const text = new TextDecoder("utf-8").decode(bytes.slice(3));
    expect(text).toBe('name,note\r\n华东,"含,逗号与""引号"""');
  });

  it("含空格与连字符的数值列在汇总模板中正确加双引号转义别名", async () => {
    const fetchMock = vi.fn(async () =>
      makeResponse({
        ...SCHEMA_PAYLOAD,
        tables: [
          {
            table: "sales-data",
            row_count: 10,
            columns: [
              { name: "Region Name", type: "object", not_null: true },
              { name: "Unit Price-USD", type: "float64", not_null: false },
            ],
          },
        ],
      }),
    );
    vi.stubGlobal("fetch", fetchMock);

    render(<SqlExplorer sessionId="s-special-col" />);
    await waitFor(() =>
      expect(screen.getByRole("button", { name: "按 Region Name 汇总 Unit Price-USD" })).toBeInTheDocument(),
    );

    fireEvent.click(screen.getByRole("button", { name: "按 Region Name 汇总 Unit Price-USD" }));
    const editor = screen.getByRole("textbox", { name: "只读 SQL 查询输入框" }) as HTMLTextAreaElement;
    expect(editor.value).toContain('SELECT "Region Name"');
    expect(editor.value).toContain('SUM("Unit Price-USD") AS "total_Unit Price-USD"');
    expect(editor.value).toContain('FROM "sales-data"');
  });
});

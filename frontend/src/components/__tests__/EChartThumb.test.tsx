/// <reference types="vitest/globals" />
import "@testing-library/jest-dom/vitest";
import { fireEvent, render, waitFor } from "@testing-library/react";

import EChartThumb, {
  boostForDark,
  formatCompact,
  simplifyForThumb,
  stripDenseLabels,
  stripFunctions,
} from "../EChartThumb";

// jsdom 没有 ResizeObserver（与 PlotlyThumb 测试同样处理）
class ResizeObserverMock {
  observe() {}
  unobserve() {}
  disconnect() {}
}
globalThis.ResizeObserver = ResizeObserverMock as unknown as typeof ResizeObserver;

// echarts 实例化被替换掉：断言"到达渲染层的 option"，而不只是纯函数的返回值
const echartsMock = vi.hoisted(() => {
  const options: Array<Record<string, unknown>> = [];
  const dispatchAction = vi.fn();
  const module = {
    init: vi.fn(() => ({
      setOption: (option: Record<string, unknown>) => {
        options.push(option);
      },
      dispatchAction,
      resize: () => {},
      dispose: () => {},
    })),
    getInstanceByDom: vi.fn(() => null),
  };
  return { module, options, dispatchAction };
});
vi.mock("echarts", () => echartsMock.module);

const BAND_COLORS_LIGHT = ["#DCE8F2", "#9BBEDC", "#4E79A7", "#1E4468"];
const BAND_COLORS_DARK = ["#2C3B4D", "#3D6E8E", "#5AABC1", "#B9E0AE"];

// 档位说明（与后端 density.band_legend 同构：1-2-5 系列，最高一档开区间）
function bands(colors: string[]) {
  return [
    { label: "1", low: 1, high: 1, color: colors[0] },
    { label: "2–4", low: 2, high: 4, color: colors[1] },
    { label: "5–9", low: 5, high: 9, color: colors[2] },
    { label: "≥10", low: 10, high: null, color: colors[3] },
  ];
}

// 密度视图 option（≥2 万行散点聚合）：顶层 densityBands 带浅/暗两套档位色，
// visualMap 的分档 pieces 是格子颜色的唯一来源，主面板与边缘分布用两套
// grids / 轴（系列靠 gridIndex 引用各自的网格）。
function densityOption(): Record<string, unknown> {
  return {
    densityBands: { light: bands(BAND_COLORS_LIGHT), dark: bands(BAND_COLORS_DARK) },
    title: { text: "销量与利润（密度）" },
    tooltip: { trigger: "item", formatter: "function(p){return p.value;}" },
    visualMap: {
      type: "piecewise",
      show: true,
      left: "center",
      bottom: 12,
      pieces: [
        { min: 1, max: 1, label: "1", color: BAND_COLORS_LIGHT[0] },
        { min: 2, max: 4, label: "2–4", color: BAND_COLORS_LIGHT[1] },
        { min: 5, max: 9, label: "5–9", color: BAND_COLORS_LIGHT[2] },
        { min: 10, label: "≥10", color: BAND_COLORS_LIGHT[3] },
      ],
    },
    grid: [
      { left: "9%", right: "12%", top: "10%", height: "62%" },
      { left: "9%", right: "12%", top: "78%", height: "16%" },
    ],
    xAxis: [
      { gridIndex: 0, type: "value", name: "销量", splitLine: { show: true } },
      { gridIndex: 1, type: "value", name: "销量", axisLabel: { show: true } },
    ],
    yAxis: [
      { gridIndex: 0, type: "value", name: "利润", axisLine: { show: true } },
      { gridIndex: 1, type: "value", axisTick: { show: true } },
    ],
    series: [
      { type: "heatmap", name: "销量 × 利润", data: [[0, 0, 2], [1, 1, 3]] },
      { type: "bar", name: "x 分布", data: [12, 30] },
    ],
  };
}

function pieceColors(option: Record<string, unknown>): string[] {
  const pieces = (option.visualMap as { pieces: Array<{ color: string }> }).pieces;
  return pieces.map((piece) => piece.color);
}

// 真实 ECharts 密度产物的锚点注记形态（取自 api_bigtest0001 的散点图_3 产物）：
// 峰值不是 markPoint，而是热力图里的**对象型数据项**（红框 itemStyle +
// "最密 N 条" label，per-item label 会盖过 series 级 label.show=false）；
// 趋势线是 silent 的 line 系列（每面板一条，插在热力图之后）；顶层 graphic
// 作为兜底形态；visualMap 用 seriesIndex 按**下标**绑定热力图系列。
function densityOverlayOption(): Record<string, unknown> {
  const option = densityOption();
  const heatmap = (name: string, peakCount: number, peakText: string) => ({
    type: "heatmap",
    name,
    itemStyle: { borderWidth: 0 },
    label: { show: false },
    emphasis: { itemStyle: { borderColor: "#E15759", borderWidth: 1.5 } },
    markPoint: { symbolSize: 42, data: [{ type: "max", name: "峰值" }] },
    markLine: { data: [{ type: "average" }] },
    data: [
      [1, 20, 2, 63.739, 126.888, 19.403, 25.373],
      {
        value: [4, 31, peakCount, 253.186, 316.335, 85.075, 91.045],
        itemStyle: {
          borderColor: "#E15759",
          borderWidth: 1.5,
          shadowBlur: 6,
          shadowColor: "rgba(225,87,89,0.55)",
        },
        label: {
          show: true,
          position: "top",
          color: "#B23A3C",
          backgroundColor: "rgba(255,255,255,0.86)",
          borderColor: "#E15759",
          borderWidth: 1,
          formatter: peakText,
        },
      },
    ],
  });
  const trend = (color: string) => ({
    name: "趋势线",
    type: "line",
    silent: true,
    legendHoverLink: false,
    showSymbol: false,
    z: 6,
    lineStyle: { color, width: 2.5 },
    tooltip: { show: false },
    data: [[1, 2], [3, 4]],
  });
  const extremes = () => ({
    name: "最外围记录",
    type: "scatter",
    symbolSize: 5,
    itemStyle: { color: "rgba(225,87,89,0.85)" },
    data: [[6, 39, 434.6, 138.51]],
  });
  option.series = [
    heatmap("食品", 10104, "最密 10,104 条"),
    trend("#E15759"),
    extremes(),
    heatmap("电子产品", 2761, "最密 2,761 条"),
    trend("#E15759"),
    extremes(),
  ];
  option.visualMap = {
    type: "piecewise",
    dimension: 2,
    // 真实产物就是按下标绑定：抽出趋势线后必须重映射，否则后一个热力图
    // 掉出档位色板、退回全局调色板（橙/红大色块）
    seriesIndex: [0, 3],
    selectedMode: false,
    pieces: [
      { min: 1, max: 4, label: "1", color: BAND_COLORS_LIGHT[0] },
      { min: 5, max: 9, label: "5–9", color: BAND_COLORS_LIGHT[2] },
      { min: 10, label: "≥10", color: BAND_COLORS_LIGHT[3] },
    ],
  };
  option.graphic = [{ type: "text", left: 10, top: 10, style: { text: "最密 10,104 条" } }];
  return option;
}

describe("EChartThumb.simplifyForThumb", () => {
  it("keeps minimal zero-transition side-wing tooltip for line/bar so hover reveals data without flicker", () => {
    const option = simplifyForThumb(
      {
        tooltip: { trigger: "axis", formatter: "function(p){return p;}" },
        xAxis: [{ type: "category", data: ["a", "b"], name: "月份" }],
        yAxis: [{ type: "value", min: 0, max: 10, name: "销售额" }],
        series: [{ type: "line", data: [1, 2] }],
      },
      false,
    );
    expect(option.tooltip).toEqual(
      expect.objectContaining({
        trigger: "axis",
        backgroundColor: "#ffffff",
        appendToBody: true,
        transitionDuration: 0,
        padding: [4, 7],
      }),
    );
    expect(String((option.tooltip as { extraCssText?: string }).extraCssText)).toContain("transition:none !important");
    expect((option.xAxis as Array<Record<string, unknown>>)[0].name).toBeUndefined();
  });

  it("locks tooltip docking side deterministically by static wing budget (216px) and centers Y stably", () => {
    const origW = window.innerWidth;
    const origH = window.innerHeight;
    Object.defineProperty(window, "innerWidth", { value: 1920, configurable: true });
    Object.defineProperty(window, "innerHeight", { value: 1080, configurable: true });
    try {
      // 右列卡片（1920×1080 下右侧仅剩 210px < 216px）：无论动态 tipW 是 150 还是 196，
      // 始终锁定在左侧翼区，绝不左右翻边；且 Y 固定居中于 plot box，不随指针上下跳动。
      const rightColRect = {
        left: 1120,
        right: 1710,
        top: 220,
        bottom: 430,
        width: 590,
        height: 210,
        x: 1120,
        y: 220,
        toJSON: () => ({}),
      } as DOMRect;
      const rightColOpt = simplifyForThumb(
        { tooltip: { trigger: "axis" }, series: [{ type: "bar", data: [1, 2] }] },
        false,
        () => rightColRect,
      );
      const posFn = (rightColOpt.tooltip as {
        position: (
          pt: [number, number],
          p: unknown,
          d: HTMLElement,
          r: unknown,
          size: { contentSize: [number, number]; viewSize: [number, number] },
        ) => [number, number];
      }).position;
      const dummyDom = document.createElement("div");
      const [x1, y1] = posFn([100, 15], null, dummyDom, null, { contentSize: [150, 70], viewSize: [590, 210] });
      const [x2, y2] = posFn([420, 195], null, dummyDom, null, { contentSize: [196, 70], viewSize: [590, 210] });
      expect(x1).toBe(-160);
      expect(x2).toBe(-206);
      expect(y1).toBe(70);
      expect(y2).toBe(70);

      // 左列卡片（右侧剩余 850px >= 216px）：始终停靠在右侧翼区
      const leftColRect = {
        left: 478,
        right: 1068,
        top: 220,
        bottom: 430,
        width: 590,
        height: 210,
        x: 478,
        y: 220,
        toJSON: () => ({}),
      } as DOMRect;
      const leftColOpt = simplifyForThumb(
        { tooltip: { trigger: "axis" }, series: [{ type: "bar", data: [1, 2] }] },
        false,
        () => leftColRect,
      );
      const leftPosFn = (leftColOpt.tooltip as { position: typeof posFn }).position;
      expect(leftPosFn([200, 30], null, dummyDom, null, { contentSize: [180, 60], viewSize: [590, 210] })).toEqual([
        600,
        75,
      ]);

      // 窄屏 390×844 单列（左右均仅 28px < 216px）：零遮挡停靠在画布上方且水平严格落在视口内
      Object.defineProperty(window, "innerWidth", { value: 390, configurable: true });
      Object.defineProperty(window, "innerHeight", { value: 844, configurable: true });
      const mobileRect = {
        left: 28,
        right: 362,
        top: 260,
        bottom: 470,
        width: 334,
        height: 210,
        x: 28,
        y: 260,
        toJSON: () => ({}),
      } as DOMRect;
      const mobileOpt = simplifyForThumb(
        { tooltip: { trigger: "axis" }, series: [{ type: "bar", data: [1, 2] }] },
        false,
        () => mobileRect,
      );
      const mobilePosFn = (mobileOpt.tooltip as { position: typeof posFn }).position;
      const [mx, my] = mobilePosFn([120, 100], null, dummyDom, null, { contentSize: [180, 72], viewSize: [334, 210] });
      expect(my).toBe(-82); // -tipH - 10，严格位于画布上方（零遮挡）
      expect(mobileRect.left + mx).toBeGreaterThanOrEqual(8);
      expect(mobileRect.left + mx + 180).toBeLessThanOrEqual(390 - 8);
    } finally {
      Object.defineProperty(window, "innerWidth", { value: origW, configurable: true });
      Object.defineProperty(window, "innerHeight", { value: origH, configurable: true });
    }
  });

  it("scales 2D scatter/line geometry proportionally and suppresses heatmap emphasis shadow bleed", () => {
    const scatterOpt = simplifyForThumb(
      {
        xAxis: { type: "value" },
        yAxis: { type: "value" },
        series: [
          { type: "scatter", symbolSize: 10, data: [[1, 2]] },
          { type: "effectScatter", symbolSize: 20, data: [[3, 4]] },
          { type: "scatter", data: [[5, 6]] },
          { type: "line", symbolSize: 8, lineStyle: { width: 3.5 }, data: [1, 2, 3] },
        ],
      },
      false,
    );
    const series = scatterOpt.series as Array<Record<string, unknown>>;
    expect(series[0].symbolSize).toBe(6);
    expect(series[1].symbolSize).toBe(8);
    expect(series[2].symbolSize).toBe(6);
    expect(series[3].symbolSize).toBe(4);
    expect((series[3].lineStyle as { width: number }).width).toBe(2);

    const hmOpt = simplifyForThumb(
      {
        visualMap: { min: 0, max: 100, inRange: { color: ["#edf3f9", "#2c5f8d"] } },
        series: [
          {
            type: "heatmap",
            emphasis: { itemStyle: { shadowBlur: 14, shadowColor: "rgba(0,0,0,0.5)", borderColor: "#102a2a" } },
            data: [[0, 0, 50]],
          },
        ],
      },
      false,
    );
    const hmEmphasis = ((hmOpt.series as Array<Record<string, unknown>>)[0].emphasis as {
      itemStyle: Record<string, unknown>;
    }).itemStyle;
    expect(hmEmphasis.shadowBlur).toBe(0);
    expect(hmEmphasis.shadowColor).toBe("transparent");
    expect(hmEmphasis.borderColor).toBe("#102a2a");
  });

  it("prevents dense 2D axis overlaps by forcing hideOverlap and overriding interval: 0 to auto", () => {
    const option = simplifyForThumb(
      {
        xAxis: {
          type: "category",
          data: ["1月", "2月", "3月", "4月", "5月", "6月", "7月", "8月", "9月", "10月", "11月", "12月"],
          axisLabel: { interval: 0, fontSize: 11 },
        },
        yAxis: { type: "value", axisLabel: { fontSize: 11 } },
        series: [{ type: "bar", data: [1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12] }],
      },
      false,
    );
    const xLabel = (option.xAxis as { axisLabel: Record<string, unknown> }).axisLabel;
    expect(xLabel.interval).toBe("auto");
    expect(xLabel.hideOverlap).toBe(true);
    expect(xLabel.fontSize).toBe(9);
    expect(xLabel.margin).toBe(4);

    // 横向柱状图放宽右侧留白，防止 100,000 等末位刻度数字贴边裁切
    const hbar = simplifyForThumb(
      {
        xAxis: { type: "value" },
        yAxis: { type: "category", data: ["门店A", "门店B"] },
        series: [{ type: "bar", data: [80000, 100000] }],
      },
      false,
    );
    expect((hbar.grid as { right: number }).right).toBe(18);
  });

  it("keeps compact visualMap for heatmap instead of falling back to a flat color", () => {
    const colors = ["#EDF3F9", "#8FB3D1", "#2C5F8D"];
    const light = simplifyForThumb(
      {
        tooltip: { trigger: "item", formatter: "function(p){return p;}" },
        visualMap: { min: 10, max: 20, calculable: true, inRange: { color: colors } },
        series: [{ type: "heatmap", data: [[0, 0, 1]] }],
      },
      false,
    );
    expect(light.visualMap).toEqual(
      expect.objectContaining({ min: 10, max: 20, show: false }),
    );
    expect((light.visualMap as { inRange: { color: string[] } }).inRange.color).toEqual(colors);
    // 热力图：tooltip formatter 剥离后默认显示原始数组，直接去掉
    expect(light.tooltip).toBeUndefined();

    // 暗色画布：深色端提亮，保证格子与 #1c2433 背景有对比
    const dark = simplifyForThumb(
      {
        visualMap: { min: 10, max: 20, inRange: { color: colors } },
        series: [{ type: "heatmap", data: [[0, 0, 1]] }],
      },
      true,
    );
    const darkColors = (dark.visualMap as { inRange: { color: string[] } }).inRange.color;
    expect(darkColors).not.toEqual(colors);
    expect(darkColors[0]).toBe("#1b1b20");
    expect(darkColors[2]).not.toBe("#2C5F8D");
    expect(/^#[0-9a-f]{6}$/i.test(darkColors[2])).toBe(true);

    // 暗色浅→深顺序热力图（如 demo_01/03）：单调暗→亮（#1b1b20 起步，绝不出现反序灰白带），且白色网格边框转为 #141417
    const seqDark = simplifyForThumb(
      {
        visualMap: {
          min: 0,
          max: 100,
          inRange: { color: ["#F8FAFC", "#E2E8F0", "#94A3B8", "#3B6C9E", "#1E3A5F"] },
        },
        series: [
          {
            type: "heatmap",
            itemStyle: { borderColor: "#ffffff", borderWidth: 1.5 },
            emphasis: { itemStyle: { shadowBlur: 8, borderColor: "#18181b" } },
            data: [[0, 0, 50]],
          },
        ],
      },
      true,
    );
    const seqColors = (seqDark.visualMap as { inRange: { color: string[] } }).inRange.color;
    expect(seqColors[0]).toBe("#1b1b20");
    const hexLightness = (h: string) => {
      const n = parseInt(h.slice(1), 16);
      const r = ((n >> 16) & 255) / 255;
      const g = ((n >> 8) & 255) / 255;
      const b = (n & 255) / 255;
      return (Math.max(r, g, b) + Math.min(r, g, b)) / 2;
    };
    for (let i = 1; i < seqColors.length; i++) {
      expect(hexLightness(seqColors[i])).toBeGreaterThan(hexLightness(seqColors[i - 1]));
    }
    const seqSeries = (seqDark.series as Array<Record<string, unknown>>)[0];
    expect((seqSeries.itemStyle as { borderColor: string }).borderColor).toBe("#141417");
    expect(((seqSeries.emphasis as { itemStyle: { borderColor: string } }).itemStyle).borderColor).toBe("#e4e4e7");

    // 暗色发散热力图（如 demo_03/03 相关性矩阵）：近白中点压至 #222228，两侧平滑亮起
    const divDark = simplifyForThumb(
      {
        visualMap: {
          min: -1,
          max: 1,
          inRange: { color: ["#BE123C", "#F4F4F5", "#1E3A5F"] },
        },
        series: [{ type: "heatmap", data: [[0, 0, 0]] }],
      },
      true,
    );
    const divColors = (divDark.visualMap as { inRange: { color: string[] } }).inRange.color;
    expect(divColors[1]).toBe("#222228");
    expect(hexLightness(divColors[0])).toBeGreaterThan(0.5);
    expect(hexLightness(divColors[2])).toBeGreaterThan(0.5);
  });

  it("hides 3D axis names and colliding tick labels, styles dark/light splitLines, and shrinks scatter3D symbols", () => {
    const option = simplifyForThumb(
      {
        xAxis3D: { name: "销售额", nameGap: 22, axisLabel: { fontSize: 10 } },
        yAxis3D: { name: "利润", nameGap: 22, axisLabel: { fontSize: 10 } },
        zAxis3D: { name: "数量", nameGap: 22, axisLabel: { fontSize: 10 } },
        series: [{ type: "scatter3D", symbolSize: 5, itemStyle: { opacity: 0.85 }, data: [[1, 2, 3]] }],
      },
      false,
    );
    expect(option.animation).toBe(false);
    expect(option.xAxis3D).toEqual(
      expect.objectContaining({
        name: "",
        axisLabel: expect.objectContaining({ show: false }),
        axisTick: expect.objectContaining({ show: false }),
        splitLine: expect.objectContaining({ show: true, lineStyle: expect.objectContaining({ color: "#e4e4e7" }) }),
      }),
    );
    // 显式置空串而非删除：避免 echarts-gl 合并默认轴名 "X"/"Y"/"Z"
    expect((option.xAxis3D as Record<string, unknown>).name).toBe("");
    expect((option.xAxis3D as Record<string, unknown>).nameGap).toBeUndefined();
    expect((option.zAxis3D as Record<string, unknown>).name).toBe("");
    // 3D 散点点径缩细、不透明度适度柔和，避免密集点云在缩略卡糊成色块
    const scatterSeries = (option.series as Array<Record<string, unknown>>)[0];
    expect(scatterSeries.symbolSize).toBe(2.75);
    expect((scatterSeries.itemStyle as { opacity: number }).opacity).toBe(0.74);
    // 纯 3D 图表不注入多余的 2D grid
    expect(option.grid).toBeUndefined();
  });

  it("centers 3D grid3D viewport, clamps viewControl distance, styles dark splitLines, and disables autoRotate", () => {
    const option = simplifyForThumb(
      {
        grid3D: {
          top: 68,
          bottom: 0,
          left: 12,
          right: 12,
          boxWidth: 102,
          boxDepth: 84,
          boxHeight: 70,
          viewControl: { alpha: 22, beta: 38, distance: 218, autoRotate: true },
        },
        xAxis3D: { type: "value", name: "温度(°C)", nameGap: 22 },
        yAxis3D: { type: "value", name: "振动(mm/s)", nameGap: 22 },
        zAxis3D: { type: "value", name: "良率(%)", nameGap: 22 },
        series: [{ type: "scatter3D", data: [[180, 2, 95]] }],
      },
      false,
    );
    const grid3D = option.grid3D as Record<string, unknown>;
    expect(grid3D.top).toBe(0);
    expect(grid3D.bottom).toBe(0);
    expect(grid3D.left).toBe(0);
    expect(grid3D.right).toBe(0);
    expect(grid3D.boxWidth).toBe(102);
    expect(grid3D.boxDepth).toBe(84);
    expect(grid3D.boxHeight).toBe(70);
    expect(grid3D.axisLabel).toEqual({ show: false });
    expect(grid3D.axisTick).toEqual({ show: false });
    expect(grid3D.axisPointer).toEqual({ show: false });
    expect(grid3D.splitLine).toEqual(
      expect.objectContaining({ show: true, lineStyle: expect.objectContaining({ color: "#e4e4e7" }) }),
    );
    expect(grid3D.viewControl).toEqual(
      expect.objectContaining({
        alpha: 22,
        beta: 38,
        center: [0, 0, 0],
        distance: 172,
        autoRotate: false,
      }),
    );
    expect((option.series as Array<Record<string, unknown>>)[0].symbolSize).toBe(2.6);
    expect(option.grid).toBeUndefined();

    // 数组形式 grid3D + 过大 box 尺寸等比缩放到 210px 全宽缩略图安全边界，未设置 distance 默认 172，暗色同步暗网格
    const multi = simplifyForThumb(
      {
        grid3D: [
          { top: 50, boxWidth: 130, boxDepth: 130, boxHeight: 100, viewControl: { alpha: 20 } },
          { top: 40, boxWidth: 90, boxDepth: 90, boxHeight: 60, viewControl: { distance: 158 } },
        ],
        series: [{ type: "scatter3D", data: [[1, 2, 3]] }],
      },
      true,
    );
    const grids = multi.grid3D as Array<Record<string, unknown>>;
    expect(grids[0].top).toBe(0);
    expect(grids[0].boxHeight).toBeLessThanOrEqual(76);
    expect(grids[0].boxWidth).toBeLessThanOrEqual(112);
    expect((grids[0].viewControl as { distance: number }).distance).toBe(172);
    expect((grids[0].splitLine as { lineStyle: { color: string } }).lineStyle.color).toBe("#27272c");
    expect((grids[1].viewControl as { distance: number }).distance).toBe(158);
  });

  it("tightens treemap, funnel, sankey, and sunburst thumbnails without 2D grid", () => {
    const treemap = simplifyForThumb(
      {
        series: [
          {
            type: "treemap",
            top: 62,
            bottom: 36,
            left: 12,
            right: 12,
            roam: true,
            breadcrumb: { bottom: 6, height: 20 },
            upperLabel: { show: true, height: 22, color: "#ffffff" },
            label: { show: true, fontSize: 11, formatter: "{b}\n{c}万" },
            data: [{ name: "华东", value: 331.2 }],
          },
        ],
      },
      false,
    );
    const tm = (treemap.series as Array<Record<string, unknown>>)[0];
    expect(tm.top).toBe(4);
    expect(tm.bottom).toBe(4);
    expect(tm.left).toBe(4);
    expect(tm.right).toBe(4);
    expect(tm.roam).toBe(false);
    expect(tm.breadcrumb).toEqual({ show: false });
    expect(tm.label).toEqual(expect.objectContaining({ show: true, fontSize: 9, overflow: "truncate", formatter: "{b}" }));
    expect(typeof tm.labelLayout).toBe("function");
    const layoutFn = tm.labelLayout as (p: { rect?: { width: number; height: number } }) => Record<string, unknown>;
    expect(layoutFn({ rect: { width: 30, height: 18 } })).toEqual({ fontSize: 0 });
    expect(layoutFn({ rect: { width: 120, height: 50 } })).toEqual({ hideOverlap: true });
    expect(tm.upperLabel).toEqual({ show: false });
    expect(tm.itemStyle).toEqual(expect.objectContaining({ borderColor: "#ffffff", borderWidth: 1, gapWidth: 1 }));
    expect(treemap.grid).toBeUndefined();

    const darkTreemap = simplifyForThumb(
      {
        series: [
          {
            type: "treemap",
            itemStyle: { borderColor: "#ffffff", borderWidth: 2 },
            levels: [
              { itemStyle: { borderColor: "#ffffff", strokeColor: "#ffffff", borderWidth: 2, gapWidth: 2 } },
              { itemStyle: { borderColor: "#ffffff", borderWidth: 1 } },
            ],
            data: [{ name: "华东", value: 10 }],
          },
        ],
      },
      true,
    );
    const darkTm = (darkTreemap.series as Array<Record<string, unknown>>)[0];
    expect(darkTm.itemStyle).toEqual(
      expect.objectContaining({ borderColor: "#141417", borderWidth: 1, gapWidth: 1 }),
    );
    const darkLevels = darkTm.levels as Array<{ itemStyle: Record<string, unknown> }>;
    expect(darkLevels[0].itemStyle.borderColor).toBe("#141417");
    expect(darkLevels[0].itemStyle.strokeColor).toBe("#141417");
    expect(darkLevels[1].itemStyle.borderColor).toBe("#141417");

    const flow = simplifyForThumb(
      {
        series: [
          { type: "funnel", top: 60, bottom: 40, left: 40, right: 40, data: [{ name: "曝光", value: 100 }] },
          { type: "sankey", top: 50, bottom: 30, data: [{ name: "A" }], links: [] },
          { type: "sunburst", center: ["40%", "60%"], radius: ["0%", "50%"], label: { show: true }, data: [] },
        ],
      },
      false,
    );
    const [funnel, sankey, sunburst] = flow.series as Array<Record<string, unknown>>;
    expect(funnel).toEqual(expect.objectContaining({ top: 8, bottom: 8, left: 14, right: 14 }));
    expect((funnel.label as { fontSize: number }).fontSize).toBe(9);
    expect(sankey).toEqual(expect.objectContaining({ top: 6, bottom: 6, left: 8, right: 8 }));
    expect(sunburst.center).toEqual(["50%", "50%"]);
    expect(sunburst.radius).toEqual(["12%", "88%"]);
    expect((sunburst.label as { show: boolean }).show).toBe(false);
    expect(flow.grid).toBeUndefined();
  });

  it("recenters single pie/donut while leaving multi-pie subplots untouched", () => {
    const donut = simplifyForThumb(
      {
        graphic: [{ type: "text", left: "42%", top: "57%", style: { text: "GMV 1.2亿" } }],
        series: [
          {
            type: "pie",
            radius: ["36%", "58%"],
            center: ["42%", "57%"],
            label: { show: true, fontSize: 11, lineHeight: 15 },
            labelLine: { length: 10, length2: 10 },
            data: [{ name: "抖音直播", value: 405.1 }],
          },
        ],
      },
      false,
    );
    const s = (donut.series as Array<Record<string, unknown>>)[0];
    expect(s.center).toEqual(["50%", "50%"]);
    expect(s.radius).toEqual(["48%", "82%"]);
    expect(s.label).toEqual({ show: false });
    expect(s.labelLine).toEqual({ show: false });
    expect((donut.graphic as Array<Record<string, unknown>>)[0]).toEqual(
      expect.objectContaining({ left: "center", top: "middle" }),
    );
    expect(donut.grid).toBeUndefined();

    // 环形图中心 KPI 标签保持可见
    const centerLabelDonut = simplifyForThumb(
      {
        series: [
          {
            type: "pie",
            radius: ["50%", "78%"],
            label: { show: true, position: "center", formatter: "总GMV" },
            data: [{ name: "抖音", value: 100 }],
          },
        ],
      },
      false,
    );
    expect((centerLabelDonut.series as Array<Record<string, unknown>>)[0].label).toEqual(
      expect.objectContaining({ show: true, position: "center", fontSize: 11 }),
    );

    const solidPie = simplifyForThumb(
      { series: [{ type: "pie", radius: "50%", center: ["35%", "60%"], data: [{ name: "A", value: 1 }] }] },
      false,
    );
    expect((solidPie.series as Array<Record<string, unknown>>)[0].radius).toBe("80%");

    // 多饼图子图：保留原有子图坐标与半径，避免叠在一起
    const multiPie = simplifyForThumb(
      {
        series: [
          { type: "pie", radius: "40%", center: ["25%", "50%"], data: [{ name: "A", value: 1 }] },
          { type: "pie", radius: "40%", center: ["75%", "50%"], data: [{ name: "B", value: 2 }] },
        ],
      },
      false,
    );
    const pies = multiPie.series as Array<Record<string, unknown>>;
    expect(pies[0].center).toEqual(["25%", "50%"]);
    expect(pies[1].center).toEqual(["75%", "50%"]);
    expect(pies[0].radius).toBe("40%");
  });

  it("recenters single radar (object or 1-item array) and keeps multi-radar intact", () => {
    const single = simplifyForThumb(
      {
        radar: {
          center: ["50%", "60%"],
          radius: "50%",
          nameGap: 8,
          axisName: { fontSize: 11, color: "#4b5563" },
          indicator: [{ name: "留存率(%)", max: 100 }],
        },
        series: [{ type: "radar", data: [{ name: "Pro", value: [89] }] }],
      },
      true,
    );
    expect(single.radar).toEqual(
      expect.objectContaining({
        center: ["50%", "52%"],
        radius: "62%",
        nameGap: 5,
        axisName: expect.objectContaining({ fontSize: 9, color: "#d4d4d8" }),
      }),
    );
    expect(single.grid).toBeUndefined();

    const singleArray = simplifyForThumb(
      {
        radar: [{ center: ["50%", "62%"], radius: "48%", indicator: [{ name: "NPS", max: 100 }] }],
        series: [{ type: "radar", data: [{ name: "Pro", value: [70] }] }],
      },
      false,
    );
    expect((singleArray.radar as Array<Record<string, unknown>>)[0].center).toEqual(["50%", "52%"]);

    const multiRadar = simplifyForThumb(
      {
        radar: [
          { center: ["25%", "50%"], radius: "40%", indicator: [{ name: "A", max: 100 }] },
          { center: ["75%", "50%"], radius: "40%", indicator: [{ name: "B", max: 100 }] },
        ],
        series: [{ type: "radar", data: [] }],
      },
      false,
    );
    expect((multiRadar.radar as Array<Record<string, unknown>>)[0].center).toEqual(["25%", "50%"]);
    expect((multiRadar.radar as Array<Record<string, unknown>>)[1].center).toEqual(["75%", "50%"]);
  });

  it("scales down markPoints and bakes formatted static labels", () => {
    const option = simplifyForThumb(
      {
        series: [
          {
            type: "line",
            data: [77401.2, 148062.5],
            markPoint: {
              symbolSize: 42,
              data: [{ type: "max", name: "峰值" }, { type: "min", name: "谷值" }],
            },
          },
        ],
      },
      false,
    );
    const series = option.series as Array<Record<string, unknown>>;
    const markPoint = series[0].markPoint as { symbolSize: number; data: Array<Record<string, unknown>> };
    // 函数字符串剥离后默认显示裸值（148062），这里换成预设好的格式化文本
    const labels = markPoint.data.map((d) => (d.label as { formatter: string }).formatter);
    expect(labels).toEqual(["14.8万", "7.7万"]);
    expect(markPoint.symbolSize).toBe(20);
    // 大头针区域顶部留白加大，防裁切
    expect((option.grid as { top: number }).top).toBe(24);
  });

  it("bakes formatted static value labels for bar charts", () => {
    const option = simplifyForThumb(
      {
        series: [
          {
            type: "bar",
            data: [54849.46, 70012.68000000001, 109179.03],
            label: { show: true, position: "top", formatter: "function(p){return p.value;}" },
          },
        ],
      },
      false,
    ) as { series: Array<{ data: Array<{ value: number; label: { formatter: string } }> }> };
    // 迷你图剥离 JS formatter 后，静态格式化文本避免裸浮点
    expect(option.series[0].data.map((d) => d.label.formatter)).toEqual(["5.5万", "7.0万", "10.9万"]);
  });

  it("密度图：整组换档位色、隐图例与轴文字，保留多 grids 几何", () => {
    const option = simplifyForThumb(densityOption(), false);
    const vm = option.visualMap as Record<string, unknown>;
    // 档位图例（分档色块 + 滑条）不再盖在数据上，但 pieces 仍是格子颜色来源
    expect(vm.show).toBe(false);
    expect(pieceColors(option)).toEqual(BAND_COLORS_LIGHT);
    // 分档结构（min/max/label）原样保留：最高一档仍是开区间
    const pieces = vm.pieces as Array<Record<string, unknown>>;
    expect(pieces.map((piece) => piece.min)).toEqual([1, 2, 5, 10]);
    expect(pieces[3].max).toBeUndefined();
    // 轴：轴名/刻度文字/轴线/分隔线全隐（主面板与边缘分布两组轴都处理）
    const axes = [
      ...(option.xAxis as Array<Record<string, unknown>>),
      ...(option.yAxis as Array<Record<string, unknown>>),
    ];
    expect(axes).toHaveLength(4);
    for (const axis of axes) {
      expect(axis.name).toBe("");
      expect((axis.axisLabel as { show: boolean }).show).toBe(false);
      expect((axis.axisLine as { show: boolean }).show).toBe(false);
      expect((axis.splitLine as { show: boolean }).show).toBe(false);
      // 类目轴交替底纹会在零记录格后面冒充数据（密度图的空格必须透明）
      expect((axis.splitArea as { show: boolean }).show).toBe(false);
    }
    // 多 grids 保留原始几何（series 用 gridIndex 引用各自的网格，不能被单个 grid 覆盖）
    const grids = option.grid as Array<Record<string, unknown>>;
    expect(grids).toHaveLength(2);
    expect(grids[0].left).toBe("9%");
    expect(grids[1].top).toBe("78%");
    // 与普通热力图一致：formatter 剥离后 hover 只剩原始数组，不给；标题/图例同样删掉
    expect(option.tooltip).toBeUndefined();
    expect(option.title).toBeUndefined();
    expect(option.legend).toBeUndefined();
  });

  it("密度图暗色主题：pieces 换成 densityBands.dark（分档边界不变）", () => {
    const option = simplifyForThumb(densityOption(), true);
    expect(pieceColors(option)).toEqual(BAND_COLORS_DARK);
    const pieces = (option.visualMap as { pieces: Array<Record<string, unknown>> }).pieces;
    expect(pieces.map((piece) => piece.min)).toEqual([1, 2, 5, 10]);

    // pieces 顺序被调过时按 label 对上档位（而不是错位换色）
    const shuffled = densityOption();
    (shuffled.visualMap as { pieces: Array<Record<string, unknown>> }).pieces.reverse();
    const out = simplifyForThumb(shuffled, true);
    expect(
      (out.visualMap as { pieces: Array<Record<string, unknown>> }).pieces.map((p) => [p.label, p.color]),
    ).toEqual([
      ["≥10", BAND_COLORS_DARK[3]],
      ["5–9", BAND_COLORS_DARK[2]],
      ["2–4", BAND_COLORS_DARK[1]],
      ["1", BAND_COLORS_DARK[0]],
    ]);
  });

  it("密度图去掉峰值红框/最密文字与趋势线，保留热力图数据与最外围记录", () => {
    const option = simplifyForThumb(densityOverlayOption(), false);
    const series = option.series as Array<Record<string, unknown>>;

    // 热力图系列与数据本体保留：普通格仍是原始数组，峰值格只剩 value
    const heatmaps = series.filter((item) => item.type === "heatmap");
    expect(heatmaps).toHaveLength(2);
    const cells = heatmaps[0].data as unknown[];
    expect(cells).toHaveLength(2);
    expect(cells[0]).toEqual([1, 20, 2, 63.739, 126.888, 19.403, 25.373]);
    const peak = cells[1] as Record<string, unknown>;
    expect(peak.value).toEqual([4, 31, 10104, 253.186, 316.335, 85.075, 91.045]);
    // 红框与"最密 N 条"文字（per-item label 会盖过 series 级 label.show=false）
    expect(peak.label).toBeUndefined();
    expect(peak.itemStyle).toBeUndefined();

    // 非交互趋势线（silent line 系列）不再进入迷你图
    expect(series.some((item) => item.type === "line")).toBe(false);
    expect(series.map((item) => item.type)).toEqual(["heatmap", "scatter", "heatmap", "scatter"]);
    // 小而有信息量的"最外围记录"散点保留
    expect(series.filter((item) => item.name === "最外围记录")).toHaveLength(2);
    // 顶层 graphic 注记同样去掉；series 级 markPoint/markLine 兜底清理
    expect(option.graphic).toBeUndefined();
    for (const heatmap of heatmaps) {
      expect(heatmap.markPoint).toBeUndefined();
      expect(heatmap.markLine).toBeUndefined();
    }
    // visualMap 按下标绑定系列：抽出趋势线后必须重映射，否则后一个热力图
    // 掉出档位色板、退回全局调色板（橙/红大色块）
    const vm = option.visualMap as Record<string, unknown>;
    expect(vm.seriesIndex).toEqual([0, 2]);
    expect(vm.selectedMode).toBe(false);
    expect(vm.dimension).toBe(2);
    expect((vm.pieces as unknown[]).length).toBe(3);
  });

  it("普通图表的 markPoint/markLine 保持现状（只缩尺寸、不删除）", () => {
    const option = simplifyForThumb(
      {
        series: [
          {
            type: "line",
            data: [77401.2, 148062.5],
            markPoint: { symbolSize: 42, data: [{ type: "max", name: "峰值" }] },
            markLine: { data: [{ type: "average" }] },
            label: { show: true, formatter: "function(p){return p.value;}" },
          },
        ],
      },
      false,
    );
    const series = (option.series as Array<Record<string, unknown>>)[0];
    const markPoint = series.markPoint as { symbolSize: number; data: Array<Record<string, unknown>> };
    expect(markPoint.symbolSize).toBe(20); // 仍走原有的缩小逻辑
    expect(markPoint.data).toHaveLength(1);
    expect((series.markLine as { data: unknown[] }).data).toHaveLength(1);
  });

  it("密度图的 px 内边距收小，缺 grid 时给紧凑默认值", () => {
    const pixelGrid = simplifyForThumb(
      { ...densityOption(), grid: { left: 100, right: 120, top: 60, bottom: 80, containLabel: true } },
      false,
    );
    expect(pixelGrid.grid).toEqual({ left: 8, right: 8, top: 8, bottom: 8, containLabel: false });

    const noGrid = simplifyForThumb({ ...densityOption(), grid: undefined }, false);
    expect(noGrid.grid).toEqual({ left: 4, right: 4, top: 4, bottom: 4, containLabel: false });
  });

  it("densityBands 缺失或损坏时退回普通图表行为且不抛错", () => {
    const base = {
      tooltip: { trigger: "item", formatter: "function(p){return p.value;}" },
      visualMap: { min: 0, max: 3, inRange: { color: ["#EDF3F9", "#2C5F8D"] } },
      xAxis: [{ type: "value", name: "销量" }],
      yAxis: [{ type: "value", name: "利润" }],
      series: [{ type: "heatmap", data: [[0, 0, 1]] }],
    };
    const malformed: Array<Record<string, unknown>> = [
      { ...base, densityBands: "154×80" },
      { ...base, densityBands: { light: [{ label: "1", color: 3 }] } },
      { ...base, densityBands: { light: [], dark: [] } },
      { ...base, densityBands: null },
    ];
    for (const option of malformed) {
      const out = simplifyForThumb(option, false);
      // 普通热力图行为：visualMap 收敛成 inRange 色板，档位 pieces 不参与
      expect((out.visualMap as { inRange: { color: string[] } }).inRange.color).toEqual(["#EDF3F9", "#2C5F8D"]);
      // 轴只去轴名，刻度文字保留（只有密度分支才隐刻度）
      const axis = (out.xAxis as Array<Record<string, unknown>>)[0];
      expect(axis.name).toBeUndefined();
      expect((axis.axisLabel as { show?: boolean }).show).toBeUndefined();
      expect(out.grid).toEqual({ left: 4, right: 10, top: 14, bottom: 6, containLabel: true });
    }

    // 分档 visualMap 但没有 densityBands（旧产物）：同样走当前行为
    const piecewise = simplifyForThumb(
      { ...base, visualMap: { type: "piecewise", show: true, pieces: [{ min: 1, max: 4, color: "#4E79A7" }] } },
      false,
    );
    const vm = piecewise.visualMap as Record<string, unknown>;
    expect(vm.show).toBe(false);
    expect(vm.pieces).toBeUndefined();
    expect(Array.isArray((vm.inRange as { color: string[] }).color)).toBe(true);
  });
});

describe("EChartThumb.stripFunctions", () => {  it("removes function strings without executing anything", () => {
    const out = stripFunctions({
      tooltip: { formatter: "function(p){return p.value;}" },
      series: [{ type: "bar", data: [1], label: { formatter: "function(v){return v;}" } }],
    }) as Record<string, unknown>;
    // 函数字段剥离后对象保留空壳（无任何可执行内容）
    expect(out.tooltip).toEqual({});
    expect((out.series as Array<Record<string, unknown>>)[0].label).toEqual({});
  });
});

describe("EChartThumb helpers", () => {
  it("formats compact values with 万 unit", () => {
    expect(formatCompact(148062.5)).toBe("14.8万");
    expect(formatCompact(77401.2)).toBe("7.7万");
    expect(formatCompact(999)).toBe("999");
    expect(formatCompact(2913.33)).toBe("2913.33");
  });

  it("boosts dark colors for dark canvases", () => {
    expect(boostForDark("#2C5F8D")).not.toBe("#2C5F8D");
    expect(boostForDark("#EDF3F9")).toBe("#EDF3F9"); // 浅色端不动
    expect(boostForDark("not-a-color")).toBe("not-a-color");
  });
});

describe("EChartThumb component", () => {
  beforeEach(() => {
    echartsMock.options.length = 0;
    echartsMock.module.init.mockClear();
    echartsMock.dispatchAction.mockClear();
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => Promise.resolve({ ok: true, json: async () => densityOption() })),
    );
    document.documentElement.dataset.theme = "light";
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("主题切换后把暗色档位色板真正交给 setOption", async () => {
    render(<EChartThumb previewUrl="/api/sessions/x/artifacts/散点图_1.html/preview" alt="销量与利润" />);
    await waitFor(() => expect(echartsMock.options.length).toBeGreaterThan(0), { timeout: 3000 });
    expect(pieceColors(echartsMock.options[0])).toEqual(BAND_COLORS_LIGHT);

    document.documentElement.dataset.theme = "dark";
    await waitFor(() => expect(echartsMock.options.length).toBeGreaterThan(1), { timeout: 3000 });
    const rendered = echartsMock.options[echartsMock.options.length - 1];
    expect(pieceColors(rendered)).toEqual(BAND_COLORS_DARK);
    // 缩略图里没有标题/图例/档位图例，只剩一块小热力图
    expect(rendered.title).toBeUndefined();
    expect(rendered.legend).toBeUndefined();
    expect((rendered.visualMap as { show: boolean }).show).toBe(false);
  });

  it("未进入视口（inView === false）时不加载也不初始化 echarts", async () => {
    class HiddenObserver {
      observe() {}
      unobserve() {}
      disconnect() {}
    }
    vi.stubGlobal("IntersectionObserver", HiddenObserver);
    const fetchMock = vi.fn(async () => Promise.resolve({ ok: true, json: async () => densityOption() }));
    vi.stubGlobal("fetch", fetchMock);

    render(<EChartThumb previewUrl="/api/sessions/x/artifacts/offscreen.html/preview" alt="离屏图表" />);
    await new Promise((r) => setTimeout(r, 20));
    expect(fetchMock).not.toHaveBeenCalled();
    expect(echartsMock.module.init).not.toHaveBeenCalled();
  });

  it("previewUrl 变化时失效旧缓存并重新拉取", async () => {
    const fetchMock = vi.fn(async (url: string) =>
      Promise.resolve({
        ok: true,
        json: async () => ({
          series: [{ type: "bar", data: url.includes("second") ? [99] : [1] }],
        }),
      }),
    );
    vi.stubGlobal("fetch", fetchMock);
    const { rerender } = render(
      <EChartThumb previewUrl="/api/sessions/x/artifacts/first.html/preview" alt="图一" />,
    );
    await waitFor(() => expect(echartsMock.options.length).toBeGreaterThan(0));
    expect(fetchMock).toHaveBeenCalledTimes(1);

    rerender(<EChartThumb previewUrl="/api/sessions/x/artifacts/second.html/preview" alt="图二" />);
    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(2));
    await waitFor(() => {
      const last = echartsMock.options[echartsMock.options.length - 1] as {
        series?: Array<{ data?: number[] }>;
      };
      expect(last.series?.[0]?.data).toEqual([99]);
    });
  });

  it("日历热力图、仪表盘与桑基图在暗色缩略图中正确收紧并换肤", () => {
    const cal = simplifyForThumb(
      {
        calendar: { top: 108, left: 38, range: "2025", monthLabel: { show: true } },
        visualMap: { min: 10, max: 100, inRange: { color: ["#e8f4f2", "#2A9D8F", "#1b5e58"] } },
        series: [{ type: "heatmap", coordinateSystem: "calendar", data: [["2025-01-01", 40]] }],
      },
      true,
    );
    expect(cal.grid).toBeUndefined();
    const calComp = cal.calendar as Record<string, unknown>;
    expect(calComp.top).toBe(10);
    expect((calComp.monthLabel as Record<string, unknown>).show).toBe(false);

    const gauge = simplifyForThumb(
      {
        series: [{ type: "gauge", title: { fontSize: 12 }, detail: { fontSize: 18 }, data: [{ value: 88, name: "ORR" }] }],
      },
      true,
    );
    const gs = (gauge.series as Array<Record<string, unknown>>)[0];
    expect((gs.title as Record<string, unknown>).color).toBe("#d4d4d8");
    expect((gs.title as Record<string, unknown>).offsetCenter).toEqual([0, "74%"]);
    expect((gs.detail as Record<string, unknown>).offsetCenter).toEqual([0, "18%"]);
    expect(((gs.axisLine as Record<string, unknown>).lineStyle as Record<string, unknown>).color).toEqual([[1, "#27272c"]]);

    const sankey = simplifyForThumb(
      {
        series: [{ type: "sankey", data: [{ name: "A" }], links: [] }],
      },
      true,
    );
    const sk = (sankey.series as Array<Record<string, unknown>>)[0];
    expect((sk.label as Record<string, unknown>).show).toBe(false);
    expect((sk.label as Record<string, unknown>).color).toBe("#d4d4d8");
  });

  it("剥离热力图单元格级 data[i].label、不撑大圆点 markPoint、隐藏对象型系列 markLine 及易裁切标注", () => {
    // 1. 热力图单元格级 label 必须被 stripDenseLabels 彻底剥离
    const hm = {
      series: [
        {
          type: "heatmap",
          label: { show: true },
          data: [
            { value: [0, 0, 16], label: { show: true, formatter: "16%" } },
            [1, 0, 20],
          ],
        },
      ],
    };
    stripDenseLabels(hm);
    expect(hm.series[0].label).toBeUndefined();
    expect(hm.series[0].data[0]).toEqual({ value: [0, 0, 16] });

    // 2. circle markPoint 不应被反向放大为 20px 红球；boundaryGap=false 时 X 轴首尾刻度贴边对齐
    const lineOpt = simplifyForThumb(
      {
        xAxis: { type: "category", boundaryGap: false, data: ["11-10 00:00", "11-11 00:00"] },
        yAxis: { type: "value" },
        series: [
          {
            type: "line",
            data: [100, 3634.7],
            label: { show: true, position: "top" },
            markPoint: {
              symbol: "circle",
              symbolSize: 8,
              label: { show: true, fontSize: 11, distance: 10 },
              data: [{ type: "max", name: "峰值" }],
            },
          },
        ],
      },
      false,
    );
    const xLbl = (lineOpt.xAxis as { axisLabel: Record<string, unknown> }).axisLabel;
    expect(xLbl.alignMinLabel).toBe("left");
    expect(xLbl.alignMaxLabel).toBe("right");
    const ls = (lineOpt.series as Array<Record<string, unknown>>)[0];
    expect((ls.label as { show: boolean }).show).toBe(false);
    expect((ls.markPoint as { symbolSize: number }).symbolSize).toBe(6);

    // 3. 对象型数据的柱状图 / 箱线图仍必须隐藏 markLine 文字；横向条形图隐藏易溢出右侧标签；密集旋转 X 轴归零水平
    const barOpt = simplifyForThumb(
      {
        xAxis: { type: "value" },
        yAxis: { type: "category", data: ["A", "B"] },
        series: [
          {
            type: "bar",
            label: { show: true, position: "right" },
            markLine: {
              label: { show: true, formatter: "均值" },
              data: [{ xAxis: 50, label: { show: true } }],
            },
            data: [{ value: 80, label: { show: true, formatter: "$80k" } }],
          },
        ],
      },
      false,
    );
    const bs = (barOpt.series as Array<Record<string, unknown>>)[0];
    expect((bs.label as { show: boolean }).show).toBe(false);
    expect((bs.data as Array<Record<string, unknown>>)[0].label).toBeUndefined();
    expect(((bs.markLine as Record<string, unknown>).label as { show: boolean }).show).toBe(false);

    const denseX = simplifyForThumb(
      {
        xAxis: {
          type: "category",
          data: Array.from({ length: 15 }, (_, i) => `${i * 2}-${i * 2 + 2}天`),
          axisLabel: { interval: 0, rotate: 28 },
        },
        yAxis: { type: "value" },
        series: [{ type: "bar", data: [{ value: 10 }], markLine: { data: [{ xAxis: 4, label: { show: true } }] } }],
      },
      false,
    );
    expect((denseX.xAxis as { axisLabel: { rotate: number; interval: string } }).axisLabel.rotate).toBe(0);
    expect((denseX.xAxis as { axisLabel: { interval: string } }).axisLabel.interval).toBe("auto");

    // 4. 多表盘 KPI 缩略卡剥离富文本次行副标题，避免压住圆弧
    const multiGauge = simplifyForThumb(
      {
        series: [
          { type: "gauge", detail: { formatter: "{val|{value}%}\n{sub|较对照组 +35pp}" }, data: [{ value: 54 }] },
          { type: "gauge", detail: { formatter: "{val|{value}%}\n{sub|目标 ≥85%}" }, data: [{ value: 98.9 }] },
        ],
      },
      false,
    );
    const g0 = (multiGauge.series as Array<Record<string, unknown>>)[0];
    expect((g0.detail as { formatter: string }).formatter).toBe("{val|{value}%}");
  });

  it("wraps long tooltip text via extraCssText, clamps Y against viewport edges, and clamps fallback X inside viewport", () => {
    const origW = window.innerWidth;
    const origH = window.innerHeight;
    try {
      const dummyDom = document.createElement("div");

      // 1. extraCssText 覆盖 ECharts 默认 white-space: nowrap，长文本在 200px 侧翼内平滑换行
      const baseOpt = simplifyForThumb(
        { tooltip: { trigger: "axis" }, series: [{ type: "bar", data: [1, 2] }] },
        false,
      );
      const cssText = String((baseOpt.tooltip as { extraCssText?: string }).extraCssText);
      expect(cssText).toContain("white-space:normal");
      expect(cssText).toContain("overflow-wrap:anywhere");
      expect(cssText).toContain("word-break:break-word");
      expect(cssText).toContain("box-sizing:border-box");

      type PosFn = (
        pt: [number, number],
        p: unknown,
        d: HTMLElement,
        r: unknown,
        size: { contentSize: [number, number]; viewSize: [number, number] },
      ) => [number, number];

      // 2. 动态 wingBudget = max(tipW, 200) + gap + margin：tipW=240 时右侧 220px 不足 258px，自动停靠左侧防裁切
      Object.defineProperty(window, "innerWidth", { value: 1280, configurable: true });
      Object.defineProperty(window, "innerHeight", { value: 844, configurable: true });
      const wideTipRect = {
        left: 500,
        right: 1060,
        top: 220,
        bottom: 430,
        width: 560,
        height: 210,
        x: 500,
        y: 220,
        toJSON: () => ({}),
      } as DOMRect;
      const wideOpt = simplifyForThumb(
        { tooltip: { trigger: "item" }, series: [{ type: "bar", data: [1, 2] }] },
        false,
        () => wideTipRect,
      );
      const widePos = (wideOpt.tooltip as { position: PosFn }).position;
      const [wx, wy] = widePos([100, 100], null, dummyDom, null, { contentSize: [240, 80], viewSize: [560, 210] });
      expect(wx).toBe(-250); // -tipW - 10，落到左侧翼区而非溢出右视口
      expect(wy).toBe(65);

      // 3. 视口顶部与底部 Y-clamping：卡片滚出一半出顶边或贴近底边时，浮窗严格落在 [8, innerHeight - 8] 内
      const topClippedRect = {
        left: 40,
        right: 440,
        top: -120,
        bottom: 90,
        width: 400,
        height: 210,
        x: 40,
        y: -120,
        toJSON: () => ({}),
      } as DOMRect;
      const topOpt = simplifyForThumb(
        { tooltip: { trigger: "item" }, series: [{ type: "bar", data: [1] }] },
        false,
        () => topClippedRect,
      );
      const [, topY] = (topOpt.tooltip as { position: PosFn }).position([50, 50], null, dummyDom, null, {
        contentSize: [180, 80],
        viewSize: [400, 210],
      });
      expect(topClippedRect.top + topY).toBe(8);

      const bottomClippedRect = {
        left: 40,
        right: 440,
        top: 740,
        bottom: 950,
        width: 400,
        height: 210,
        x: 40,
        y: 740,
        toJSON: () => ({}),
      } as DOMRect;
      const bottomOpt = simplifyForThumb(
        { tooltip: { trigger: "item" }, series: [{ type: "bar", data: [1] }] },
        false,
        () => bottomClippedRect,
      );
      const [, bottomY] = (bottomOpt.tooltip as { position: PosFn }).position([50, 50], null, dummyDom, null, {
        contentSize: [180, 80],
        viewSize: [400, 210],
      });
      expect(bottomClippedRect.top + bottomY + 80).toBe(844 - 8);

      // 4. 极端窄短视口四侧均放不下（左右<wingBudget、上下<minVerticalNeeded）：fallback 水平/垂直双 clamp 在视口内
      Object.defineProperty(window, "innerWidth", { value: 320, configurable: true });
      Object.defineProperty(window, "innerHeight", { value: 260, configurable: true });
      const crampedRect = {
        left: -20,
        right: 300,
        top: 25,
        bottom: 235,
        width: 320,
        height: 210,
        x: -20,
        y: 25,
        toJSON: () => ({}),
      } as DOMRect;
      const crampedOpt = simplifyForThumb(
        { tooltip: { trigger: "item" }, series: [{ type: "bar", data: [1] }] },
        false,
        () => crampedRect,
      );
      const [fx, fy] = (crampedOpt.tooltip as { position: PosFn }).position([100, 100], null, dummyDom, null, {
        contentSize: [200, 90],
        viewSize: [320, 210],
      });
      expect(crampedRect.left + fx).toBeGreaterThanOrEqual(8);
      expect(crampedRect.left + fx + 200).toBeLessThanOrEqual(320 - 8);
      expect(crampedRect.top + fy).toBeGreaterThanOrEqual(8);
      expect(crampedRect.top + fy + 90).toBeLessThanOrEqual(260 - 8);
    } finally {
      Object.defineProperty(window, "innerWidth", { value: origW, configurable: true });
      Object.defineProperty(window, "innerHeight", { value: origH, configurable: true });
    }
  });

  it("hides ECharts side-wing tooltip immediately on scroll (capture) and window resize", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async () =>
        Promise.resolve({
          ok: true,
          json: async () => ({
            xAxis: { type: "category", data: ["A", "B"] },
            yAxis: { type: "value" },
            series: [{ type: "bar", data: [10, 20] }],
          }),
        }),
      ),
    );
    const { container, unmount } = render(
      <EChartThumb previewUrl="/api/sessions/x/artifacts/bar_scroll.html/preview" alt="滚动收起测试" />,
    );
    await waitFor(() => expect(echartsMock.options.length).toBeGreaterThan(0), { timeout: 3000 });
    echartsMock.dispatchAction.mockClear();

    // 捕获阶段监听子容器滚动 + window resize 均触发 hideTip
    fireEvent.scroll(container);
    expect(echartsMock.dispatchAction).toHaveBeenCalledWith({ type: "hideTip" });

    echartsMock.dispatchAction.mockClear();
    fireEvent.resize(window);
    expect(echartsMock.dispatchAction).toHaveBeenCalledWith({ type: "hideTip" });

    // 卸载后不再触发 hideTip
    echartsMock.dispatchAction.mockClear();
    unmount();
    fireEvent.scroll(window);
    fireEvent.resize(window);
    expect(echartsMock.dispatchAction).not.toHaveBeenCalled();
  });

  it("builds safe HTML-escaped side-wing tooltips for matrix and calendar heatmaps while leaving bare heatmaps undefined", () => {
    // 1. 标准矩阵热力图（字符串类目 + XSS 字符转义）
    const matrix = simplifyForThumb(
      {
        xAxis: { type: "category", data: ["00", "10<script>", "23"] },
        yAxis: { type: "category", data: ["gpt-4o & \"mini\"", "claude'3"] },
        visualMap: { min: 0, max: 20, inRange: { color: ["#FAF5F2", "#A84436"] } },
        series: [
          {
            name: "错误/限流率 <%>",
            type: "heatmap",
            coordinateSystem: "cartesian2d",
            data: [{ value: [1, 0, 14.5] }],
          },
        ],
      },
      true,
    );
    const matrixTip = matrix.tooltip as { trigger: string; formatter: (p: unknown) => string; extraCssText: string };
    expect(matrixTip).toBeDefined();
    expect(matrixTip.trigger).toBe("item");
    expect(matrixTip.extraCssText).toContain("white-space:normal");
    const html = matrixTip.formatter({ value: [1, 0, 14.5] });
    expect(html).toBe(
      "<strong>gpt-4o &amp; &quot;mini&quot; · 10&lt;script&gt;</strong><br/>错误/限流率 &lt;%&gt;: 14.5",
    );
    expect(html).not.toContain("<script>");

    // 单引号转义 + 大数紧凑格式化
    expect(matrixTip.formatter({ value: [2, 1, 14800] })).toBe(
      "<strong>claude&#39;3 · 23</strong><br/>错误/限流率 &lt;%&gt;: 1.5万",
    );

    // 2. 数值型类目轴（coordinateSystem !== "calendar"）与直接字符串类目名均准确解析，不把 "1" 或 "" 误当下标
    const numericCats = simplifyForThumb(
      {
        xAxis: { type: "category", data: [2023, 2024, 2025] },
        yAxis: { type: "category", data: [1, 2, 3] },
        visualMap: { min: 0, max: 100, inRange: { color: ["#F1F5F9", "#224B70"] } },
        series: [{ name: "GMV", type: "heatmap", data: [[0, 2, 92.4]] }],
      },
      false,
    );
    const numFmt = (numericCats.tooltip as { formatter: (p: unknown) => string }).formatter;
    expect(numFmt({ value: [0, 2, 92.4] })).toBe("<strong>3 · 2023</strong><br/>GMV: 92.4");
    // 直接传字符串类目名 "1" 绝不误查为下标 1 ("2024")；空串不误查为下标 0
    expect(numFmt({ value: ["1", "Q2", 55] })).toBe("<strong>Q2 · 1</strong><br/>GMV: 55");
    expect(numFmt({ value: ["", "", 5] })).toBe("GMV: 5");
    expect(numFmt({ value: [0, 1] })).toBe("");

    // 3. 日历热力图（coordinateSystem === "calendar"）+ HTML 转义
    const calendar = simplifyForThumb(
      {
        calendar: { range: "2025" },
        visualMap: { min: 10, max: 20000, inRange: { color: ["#EFF7F6", "#1C5C57"] } },
        series: [
          {
            name: "日交付量 <b>台</b>",
            type: "heatmap",
            coordinateSystem: "calendar",
            data: [["2025-11-11", 15600]],
          },
        ],
      },
      true,
    );
    const calTip = calendar.tooltip as { trigger: string; formatter: (p: unknown) => string };
    expect(calTip).toBeDefined();
    expect(calTip.trigger).toBe("item");
    expect(calTip.formatter({ value: ["2025-11-11", 15600] })).toBe(
      "<strong>2025-11-11</strong><br/>日交付量 &lt;b&gt;台&lt;/b&gt;: 1.6万",
    );
    expect(calTip.formatter({ value: ["<img onerror=1>", 42] })).toBe(
      "<strong>&lt;img onerror=1&gt;</strong><br/>日交付量 &lt;b&gt;台&lt;/b&gt;: 42",
    );
    expect(calTip.formatter({ value: ["2025-01-01"] })).toBe("");

    // 4. 无类目轴数据的裸热力图与非笛卡尔热力图保持 tooltip undefined
    const bare = simplifyForThumb(
      {
        xAxis: { type: "value" },
        yAxis: { type: "value" },
        visualMap: { min: 0, max: 10, inRange: { color: ["#F1F5F9", "#224B70"] } },
        series: [{ type: "heatmap", data: [[0, 0, 5]] }],
      },
      false,
    );
    expect(bare.tooltip).toBeUndefined();

    const geoHm = simplifyForThumb(
      {
        xAxis: { type: "category", data: ["A"] },
        yAxis: { type: "category", data: ["B"] },
        visualMap: { min: 0, max: 10, inRange: { color: ["#F1F5F9", "#224B70"] } },
        series: [{ type: "heatmap", coordinateSystem: "geo", data: [[121, 31, 5]] }],
      },
      false,
    );
    expect(geoHm.tooltip).toBeUndefined();
  });

  it("lifts dark-mode bar/canvas labels (#3f3f46), syncs #94a3b3/#6b7a8c, maps textBorderColor, and preserves inside-fill labels", () => {
    // 1. 复现 demo_03/06 帕累托柱图（363次白字柱内 vs 56次 #3F3F46 柱顶外侧）+ 统一色板映射 + textBorderColor
    const paretoDark = simplifyForThumb(
      {
        color: ["#2B5B84", "#6B7A8C", "#94A3B3"],
        xAxis: { type: "category", data: ["划痕", "色差", "杂质"] },
        yAxis: { type: "value" },
        series: [
          {
            name: "不良批次",
            type: "bar",
            itemStyle: { color: "#2B5B84" },
            markLine: {
              lineStyle: { color: "#6B7A8C" },
              label: { position: "insideEndTop", color: "#6b7280", textBorderColor: "#ffffff" },
              data: [{ yAxis: 80, label: { color: "#3f3f46" } }],
            },
            data: [
              {
                value: 363,
                itemStyle: { color: "#2B5B84" },
                label: { show: true, position: "insideTop", formatter: "363次", color: "#ffffff" },
              },
              {
                value: 112,
                itemStyle: { color: "#94A3B3" },
                label: { show: true, position: "inside", formatter: "112次", color: "#18181b" },
              },
              {
                value: 56,
                itemStyle: { color: "#6B7A8C" },
                label: {
                  show: true,
                  position: "top",
                  formatter: "56次",
                  color: "#3F3F46",
                  textBorderColor: "#ffffff",
                },
              },
            ],
          },
        ],
      },
      true,
    );

    expect(paretoDark.color).toEqual(["#6ca4d6", "#7e8fa3", "#5b697b"]);
    const barSeries = (paretoDark.series as Array<Record<string, unknown>>)[0];
    expect((barSeries.itemStyle as { color: string }).color).toBe("#6ca4d6");
    const items = barSeries.data as Array<{
      itemStyle: { color: string };
      label: { color: string; textBorderColor?: string };
    }>;
    // 柱内白字 363次 保持纯白
    expect(items[0].itemStyle.color).toBe("#6ca4d6");
    expect(items[0].label.color).toBe("#ffffff");
    // 柱内深墨字（亮色块内）不被误反转成浅白字，且次级柱 #94A3B3 压暗为 #5b697b
    expect(items[1].itemStyle.color).toBe("#5b697b");
    expect(items[1].label.color).toBe("#18181b");
    // 柱顶画布外侧 56次 #3F3F46 提亮为 #d4d4d8，白色描边光晕转为 #141417，石板灰 #6B7A8C 映射为 #7e8fa3
    expect(items[2].itemStyle.color).toBe("#7e8fa3");
    expect(items[2].label.color).toBe("#d4d4d8");
    expect(items[2].label.textBorderColor).toBe("#141417");
    // markLine 画布标签与线条同步映射
    const ml = barSeries.markLine as {
      lineStyle: { color: string };
      label: { color: string; textBorderColor: string };
      data: Array<{ label: { color: string } }>;
    };
    expect(ml.lineStyle.color).toBe("#7e8fa3");
    expect(ml.label.color).toBe("#a1a1aa");
    expect(ml.label.textBorderColor).toBe("#141417");
    expect(ml.data[0].label.color).toBe("#d4d4d8");

    // 2. treemap 与多饼图内部深色标签不被误反转；多饼图外部画布标签正常提亮
    const insideFillGuard = simplifyForThumb(
      {
        series: [
          {
            type: "treemap",
            label: { show: true, color: "#18181b" },
            data: [{ name: "华东", value: 100, itemStyle: { color: "#C89B3C" }, label: { color: "#27272a" } }],
          },
          {
            type: "pie",
            radius: "40%",
            center: ["25%", "50%"],
            label: { show: true, position: "inside", color: "#18181b" },
            data: [{ name: "A", value: 60 }],
          },
          {
            type: "pie",
            radius: "40%",
            center: ["75%", "50%"],
            label: { show: true, position: "outside", color: "#3f3f46", textBorderColor: "#fff" },
            data: [{ name: "B", value: 40 }],
          },
        ],
      },
      true,
    );
    const [tmS, pieIn, pieOut] = insideFillGuard.series as Array<Record<string, unknown>>;
    expect((tmS.label as { color: string }).color).toBe("#18181b");
    const tmNode = (tmS.data as Array<{ itemStyle: { color: string }; label: { color: string } }>)[0];
    expect(tmNode.itemStyle.color).toBe("#e2bc6b");
    expect(tmNode.label.color).toBe("#27272a");
    expect((pieIn.label as { color: string }).color).toBe("#18181b");
    expect((pieOut.label as { color: string; textBorderColor: string }).color).toBe("#d4d4d8");
    expect((pieOut.label as { color: string; textBorderColor: string }).textBorderColor).toBe("#141417");

    // 3. 浅色模式下原色与白色 textBorderColor 均保持不变
    const lightBar = simplifyForThumb(
      {
        color: ["#94A3B3"],
        xAxis: { type: "category", data: ["杂质"] },
        yAxis: { type: "value" },
        series: [
          {
            type: "bar",
            data: [{ value: 56, label: { show: true, position: "top", color: "#3F3F46", textBorderColor: "#ffffff" } }],
          },
        ],
      },
      false,
    );
    expect(lightBar.color).toEqual(["#94A3B3"]);
    const lightItem = ((lightBar.series as Array<{ data: Array<{ label: Record<string, unknown> }> }>)[0].data)[0];
    expect(lightItem.label.color).toBe("#3F3F46");
    expect(lightItem.label.textBorderColor).toBe("#ffffff");
  });
});

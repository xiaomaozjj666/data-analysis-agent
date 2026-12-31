/// <reference types="vitest/globals" />
import "@testing-library/jest-dom/vitest";
import { act, fireEvent, render, waitFor } from "@testing-library/react";
import { readFileSync } from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

import PlotlyThumb, { simplifyPlotlyForThumb } from "../PlotlyThumb";

// jsdom 没有 ResizeObserver（与 DataTable 测试同样的处理）
class ResizeObserverMock {
  observe() {}
  unobserve() {}
  disconnect() {}
}
globalThis.ResizeObserver = ResizeObserverMock as unknown as typeof ResizeObserver;

const plotlyModule = {
  newPlot: vi.fn(async (_el: HTMLElement, _data?: unknown[], _layout?: Record<string, unknown>, _config?: Record<string, unknown>) => undefined),
  react: vi.fn(async (_el: HTMLElement, _data?: unknown[], _layout?: Record<string, unknown>, _config?: Record<string, unknown>) => undefined),
  purge: vi.fn(),
  Plots: { resize: vi.fn() },
  Fx: { unhover: vi.fn() },
};
vi.mock("plotly.js-dist-min", () => ({ default: plotlyModule }));

const figureResponse = {
  data: [
    {
      type: "scatter",
      x: [1, 2, 3],
      y: [2, 4, 6],
      name: "华东",
      marker: { color: "#4E79A7" },
    },
  ],
  layout: {
    title: { text: "销量与利润关系" },
    xaxis: { title: { text: "销量" } },
    margin: { l: 64, r: 36, t: 108, b: 120 },
  },
};

// 档位色标（后端 colorscale_from_bands 的硬边界形式：每档一段纯色）
const DENSITY_BAND_COLORS_LIGHT = ["#DCE8F2", "#9BBEDC", "#4E79A7", "#1E4468"];
const DENSITY_BAND_COLORS_DARK = ["#2C3B4D", "#3D6E8E", "#5AABC1", "#B9E0AE"];

function bandScale(colors: string[]): Array<[number, string]> {
  const scale: Array<[number, string]> = [];
  colors.forEach((color, index) => {
    scale.push([index / colors.length, color] as [number, string]);
    scale.push([(index + 1) / colors.length, color] as [number, string]);
  });
  return scale;
}

// 密度视图 figure（data_agent/tools/density_plotly.py）：分面热力图 + 边缘
// 直方图 + 最外围原始点，标注与 shapes 是面板标题/峰值框/均值参考线。
function densityFigureResponse() {
  return {
    data: [
      {
        type: "heatmap",
        x: [0.5, 1.5],
        y: [0.5, 1.5],
        z: [[1, -1], [2, 0]],
        zmin: -0.5,
        zmax: 3.5,
        showscale: true,
        customdata: [[[0, 1, 0, 1, 12, 4], [0, 1, 0, 1, 0, 0]]],
        hovertemplate: "销量 %{customdata[0]} ~ %{customdata[1]}<br>记录数 %{customdata[4]:,.0f}",
        colorscale: bandScale(DENSITY_BAND_COLORS_LIGHT),
        colorbar: { title: { text: "记录数/格" }, thickness: 13, tickvals: [0, 1, 2, 3] },
        hoverongaps: false,
        name: "华东",
      },
      {
        type: "heatmap",
        x: [0.5, 1.5],
        y: [0.5, 1.5],
        z: [[0, 1], [1, 1]],
        zmin: -0.5,
        zmax: 3.5,
        showscale: false,
        colorbar: { title: { text: "记录数/格" }, thickness: 13 },
        hoverongaps: false,
        xaxis: "x2",
        yaxis: "y2",
        name: "华南",
      },
      { type: "scattergl", x: [1], y: [2], mode: "markers", name: "最外围记录" },
      { type: "bar", x: [0.5, 1.5], y: [3, 4], name: "x 分布" },
    ],
    layout: {
      title: { text: "销量与利润（密度）" },
      meta: {
        density_view: {
          bins: "154×80",
          panels: 4,
          bands: ["1", "2–4", "5–9", "≥10"],
          total: 300000,
          colorscales: {
            light: bandScale(DENSITY_BAND_COLORS_LIGHT),
            dark: bandScale(DENSITY_BAND_COLORS_DARK),
          },
        },
      },
      annotations: [
        { text: "华东 · 12,000 条（40%）· r=0.62", x: 0.1, y: 0.9 },
        { text: "最密 812 条", x: 1, y: 2 },
        { text: "x 均值 1,200", x: 0.5, y: 0 },
      ],
      shapes: [
        { type: "rect", x0: 0, x1: 1, y0: 0, y1: 1 },
        { type: "line", x0: 0, y0: 0, x1: 1, y1: 1 },
      ],
      xaxis: { title: { text: "销量" } },
      yaxis: { title: { text: "利润" }, showticklabels: true },
      xaxis2: { title: { text: "销量" }, matches: "x" },
      yaxis2: { title: { text: "利润" }, matches: "y" },
      margin: { l: 64, r: 128, t: 108, b: 96 },
    },
  };
}

function heatmapTraces(data: unknown[]): Array<Record<string, unknown>> {
  return (data as Array<Record<string, unknown>>).filter((trace) => trace.type === "heatmap");
}

describe("PlotlyThumb.simplifyPlotlyForThumb", () => {
  it("strips title/legend/axis-titles keeps traces and themes the canvas", () => {
    const { data, layout } = simplifyPlotlyForThumb(figureResponse, false);
    expect(data).toHaveLength(1);
    expect((data[0] as { type: string }).type).toBe("scatter");
    expect(layout.title).toBeUndefined();
    expect(layout.showlegend).toBe(false);
    expect(layout.paper_bgcolor).toBe("#ffffff");
    // 迷你卡不做拖拽缩放（点击卡片是打开完整交互图）
    expect(layout.dragmode).toBe(false);
    expect(layout.hovermode).not.toBe(false);
    expect(layout.hoverlabel).toEqual(
      expect.objectContaining({ bgcolor: "#18181b" }),
    );
    expect((layout.xaxis as Record<string, unknown>).title).toBeUndefined();
    expect((layout.margin as { t: number }).t).toBeLessThan(20); // 大图边距被压缩
  });

  it("uses dark theme colors when isDark", () => {
    const { layout } = simplifyPlotlyForThumb(figureResponse, true);
    expect(layout.paper_bgcolor).toBe("#141417");
    expect((layout.font as { color: string }).color).toBe("#d4d4d8");
    expect((layout.hoverlabel as { bgcolor: string }).bgcolor).toBe("#18181c");
  });

  it("暗色模式下提亮极深色线条与色板，防止预分析折线图在暗底隐形", () => {
    const darkLineFig = {
      data: [
        {
          type: "scatter",
          mode: "lines+markers",
          x: ["1月", "2月", "3月"],
          y: [100, 180, 240],
          line: { color: "#18181b", width: 2 },
          marker: { color: "#18181b" },
        },
      ],
      layout: {
        colorway: ["#18181b", "#0f766e"],
      },
    };
    const { data, layout } = simplifyPlotlyForThumb(darkLineFig, true);
    const trace = data[0] as { line: { color: string }; marker: { color: string } };
    expect(trace.line.color).toBe("#e4e4e7");
    expect(trace.marker.color).toBe("#e4e4e7");
    expect((layout.colorway as string[])[0]).toBe("#e4e4e7");
    expect((layout.colorway as string[])[1]).toBe("#0f766e");
    // 原 figure 不被污染
    expect(darkLineFig.data[0].line.color).toBe("#18181b");

    // 有彩度机构深蓝 #1E3A5F 在暗色下保留蓝色相平滑提亮（绝不漂白成 #e4e4e7），漏斗深→浅单色梯阶保持单调递进
    const navyAndFunnelFig = {
      data: [
        {
          type: "scatter",
          mode: "markers",
          x: [1, 2],
          y: [3, 4],
          marker: { color: "#1E3A5F", size: 8 },
        },
        {
          type: "funnel",
          y: ["曝光", "详情", "加购", "下单", "成交"],
          x: [100, 62, 31, 18.5, 14.2],
          marker: { color: ["#1E3A5F", "#2D5A88", "#4B7BA8", "#7BA1C7", "#B0CBE3"] },
        },
      ],
      layout: { colorway: ["#18181b", "#1E3A5F", "#0F766E"] },
    };
    const { data: navyData, layout: navyLayout } = simplifyPlotlyForThumb(navyAndFunnelFig, true);
    const navyScatter = navyData[0] as { marker: { color: string } };
    expect(navyScatter.marker.color).not.toBe("#e4e4e7");
    expect(navyScatter.marker.color).not.toBe("#1E3A5F");
    // 保留蓝色相（B 通道明显大于 R 通道）
    const hexRgb = (hex: string) => {
      const n = parseInt(hex.slice(1), 16);
      return [(n >> 16) & 255, (n >> 8) & 255, n & 255] as const;
    };
    const [nr, , nb] = hexRgb(navyScatter.marker.color);
    expect(nb).toBeGreaterThan(nr + 60);

    const funnelColors = (navyData[1] as { marker: { color: string[] } }).marker.color;
    expect(funnelColors[0]).not.toBe("#e4e4e7");
    const lums = funnelColors.map((hex) => {
      const [r, g, b] = hexRgb(hex);
      return (Math.max(r, g, b) + Math.min(r, g, b)) / 2;
    });
    for (let i = 1; i < lums.length; i++) {
      expect(lums[i]).toBeGreaterThan(lums[i - 1]);
    }
    const cw = navyLayout.colorway as string[];
    expect(cw[0]).toBe("#e4e4e7"); // 无彩度碳黑 -> 银白
    expect(cw[1]).not.toBe("#e4e4e7"); // 机构深蓝 -> 钢蓝
    expect(cw[2]).toBe("#0F766E"); // 矿物青 -> 保留
  });

  it("普通图也去掉图内按钮（迷你图不是交互目标）", () => {
    const figure = {
      data: [{ type: "scatter", x: [1, 2, 3], y: [1, 2, 3], mode: "markers" }],
      layout: {
        updatemenus: [{ buttons: [{ label: "主体尺度", method: "relayout", args: [{}] }] }],
      },
    };
    const { layout } = simplifyPlotlyForThumb(figure, false);
    expect(layout.updatemenus).toBeUndefined();
  });

  it("简化密度图：去标注与色标，保留热量网格与档位色标（浅色主题）", () => {
    const figure = densityFigureResponse();
    const { data, layout } = simplifyPlotlyForThumb(figure, false);
    const traces = data as Array<Record<string, unknown>>;

    // 面板标题 / "最密 N 条" / 均值参考线（annotations）、峰值框与趋势线（shapes）
    expect(layout.annotations).toBeUndefined();
    expect(layout.shapes).toBeUndefined();
    // 图内按钮（显示抽样原始点 / 只看密度图）在迷你图里会浮在数据上遮住格子
    expect(layout.updatemenus).toBeUndefined();
    // 色标（colorbar）在 209×131 里挤掉近三分之一宽度：每条 trace 都关掉
    for (const trace of traces) {
      expect(trace.showscale).toBe(false);
      expect(trace.colorbar).toBeUndefined();
    }
    // 热量网格本体保留：z / zmin / zmax / 分箱 customdata / hover 文案 / hoverongaps
    const heatmaps = heatmapTraces(data);
    expect(heatmaps).toHaveLength(2);
    expect(heatmaps[0].z).toEqual(figure.data[0].z);
    expect(heatmaps[0].zmin).toBe(-0.5);
    expect(heatmaps[0].zmax).toBe(3.5);
    expect(heatmaps[0].customdata).toEqual(figure.data[0].customdata);
    expect(String(heatmaps[0].hovertemplate)).toContain("记录数");
    expect(heatmaps[1].hoverongaps).toBe(false);
    // 档位色标换成当前主题的一套（浅色主题 → colorscales.light）
    const scales = figure.layout.meta.density_view.colorscales;
    expect(heatmaps[0].colorscale).toEqual(scales.light);
    expect(heatmaps[1].colorscale).toEqual(scales.light);
    // 轴：刻度文字/刻度线/网格线/轴名全隐（分面与边缘分布的轴同样处理）
    for (const key of ["xaxis", "yaxis", "xaxis2", "yaxis2"]) {
      const axis = layout[key] as Record<string, unknown>;
      expect(axis.showticklabels).toBe(false);
      expect(axis.ticks).toBe("");
      expect(axis.showgrid).toBe(false);
      expect(axis.title).toBeUndefined();
    }
    expect(layout.showlegend).toBe(false);
    expect((layout.margin as { t: number }).t).toBeLessThan(10);
    // 原 figure 不被就地改写：卡片按主题重渲染时复用同一份缓存的 figure
    expect((figure.data[0] as Record<string, unknown>).colorbar).toBeTruthy();
    expect(figure.layout.annotations).toHaveLength(3);
  });

  it("深色主题下换成暗色档位色标", () => {
    const figure = densityFigureResponse();
    const { data } = simplifyPlotlyForThumb(figure, true);
    const scales = figure.layout.meta.density_view.colorscales;
    const heatmaps = heatmapTraces(data);
    expect(heatmaps).toHaveLength(2);
    for (const trace of heatmaps) {
      expect(trace.colorscale).toEqual(scales.dark);
    }
    expect(heatmaps[0].colorscale).not.toEqual(scales.light);
  });

  it("普通小热力图（<25 格，没有 meta.density_view）保留色标并去标注与压缩边距", () => {
    const correlation = {
      data: [
        {
          type: "heatmap",
          z: [[1, 0.2], [0.2, 1]],
          colorscale: [[0, "#2166AC"], [1, "#B2182B"]],
          showscale: true,
          colorbar: { thickness: 13, ticktext: ["-1", "1"] },
        },
      ],
      layout: {
        annotations: [{ text: "强正相关：销量 × 利润" }],
        xaxis: { title: { text: "销量" } },
      },
    };
    const { data, layout } = simplifyPlotlyForThumb(correlation, false);
    const trace = data[0] as Record<string, unknown>;
    // 小热力图（4 格 < 25）保留色标；所有缩略图统一去除 layout.annotations 防文字重叠
    expect(trace.showscale).toBe(true);
    expect(trace.colorbar).toEqual({ thickness: 13, ticktext: ["-1", "1"] });
    expect(trace.colorscale).toEqual([[0, "#2166AC"], [1, "#B2182B"]]);
    expect(layout.annotations).toBeUndefined();
    // 通用精简：只去轴名与标题，刻度文字照旧
    expect((layout.xaxis as Record<string, unknown>).title).toBeUndefined();
    expect((layout.xaxis as Record<string, unknown>).showticklabels).toBeUndefined();
    expect(layout.margin).toEqual({ l: 36, r: 8, t: 14, b: 22 });
  });

  it("密集热力图（>=25 格）与瀑布图在缩略图中剥离拥挤文本与色标", () => {
    const denseZ = Array.from({ length: 6 }, () => Array.from({ length: 6 }, (_, i) => i * 10));
    const denseHeatmap = {
      data: [
        {
          type: "heatmap",
          z: denseZ,
          text: denseZ.map((r) => r.map((v) => `${v}%`)),
          texttemplate: "%{text}",
          colorbar: { thickness: 12 },
        },
      ],
      layout: { annotations: [{ text: "峰值" }] },
    };
    const hmRes = simplifyPlotlyForThumb(denseHeatmap, false);
    const hmTrace = hmRes.data[0] as Record<string, unknown>;
    expect(hmTrace.text).toBeUndefined();
    expect(hmTrace.texttemplate).toBeUndefined();
    expect(hmTrace.showscale).toBe(false);
    expect(hmTrace.colorbar).toBeUndefined();
    expect(hmRes.layout.annotations).toBeUndefined();

    const waterfall = {
      data: [
        {
          type: "waterfall",
          x: ["GMV", "折扣", "毛利"],
          y: [100, -20, 80],
          text: ["+100万", "-20万", "80万"],
          texttemplate: "%{text}",
        },
      ],
      layout: { annotations: [{ text: "毛利率 80%" }] },
    };
    const wfRes = simplifyPlotlyForThumb(waterfall, false);
    const wfTrace = wfRes.data[0] as Record<string, unknown>;
    expect(wfTrace.text).toBeUndefined();
    expect(wfTrace.texttemplate).toBeUndefined();
    expect(wfRes.layout.annotations).toBeUndefined();
    expect(wfRes.layout.margin).toEqual({ l: 36, r: 8, t: 14, b: 22 });
  });

  it("3D scene 缩略图使用紧凑边距、铺满 domain、收小叠加 scatter3d 点径并适度拉近过远视距", () => {
    const surfaceFig = {
      data: [
        {
          type: "surface",
          opacity: 0.88,
          z: [[90, 95], [92, 97]],
          colorbar: { len: 0.78, thickness: 12, title: { text: "良率(%)" } },
        },
        {
          type: "scatter3d",
          x: [180, 190],
          y: [3, 4],
          z: [91, 96],
          marker: { size: 3.2, opacity: 0.72, showscale: true, colorbar: { thickness: 10 } },
        },
      ],
      layout: {
        title: { text: "温度 × 压力 × 良率 3D 曲面" },
        margin: { l: 8, r: 72, t: 68, b: 8 },
        scene: {
          camera: { eye: { x: 1.65, y: -1.55, z: 0.95 } },
          domain: { x: [0, 0.9], y: [0, 1] },
          xaxis: { title: { text: "温度 (°C)" } },
          yaxis: { title: { text: "压力 (bar)" } },
          zaxis: { title: { text: "良率 (%)" } },
        },
      },
    };

    const light = simplifyPlotlyForThumb(surfaceFig, false);
    expect(light.layout.margin).toEqual({ l: 2, r: 2, t: 2, b: 2 });
    const lightScene = light.layout.scene as Record<string, unknown>;
    expect(lightScene.domain).toEqual({ x: [0, 1], y: [0, 1] });
    expect(lightScene.bgcolor).toBe("#ffffff");
    const lightEye = (lightScene.camera as { eye: { x: number; y: number; z: number } }).eye;
    expect(Math.hypot(lightEye.x, lightEye.y, lightEye.z)).toBeCloseTo(1.92, 2);
    for (const axisKey of ["xaxis", "yaxis", "zaxis"]) {
      const axis = lightScene[axisKey] as Record<string, unknown>;
      expect(axis.title).toEqual({ text: "" });
      expect(axis.showticklabels).toBe(false);
      expect(axis.backgroundcolor).toBe("#ffffff");
      expect((axis.tickfont as { size: number }).size).toBe(7);
    }
    const [surfaceTrace, scatterTrace] = light.data as Array<Record<string, unknown>>;
    expect(surfaceTrace.showscale).toBe(false);
    expect(surfaceTrace.colorbar).toBeUndefined();
    expect(surfaceTrace.opacity).toBe(0.94);
    expect(scatterTrace.showscale).toBe(false);
    const scatterMarker = scatterTrace.marker as Record<string, unknown>;
    expect(scatterMarker.showscale).toBe(false);
    expect(scatterMarker.colorbar).toBeUndefined();
    // 与 surface 叠加时 scatter3d 按 210px 满幅画布比例微缩（3.2 * 0.42 = 1.34），清透不盖死响应曲面
    expect(scatterMarker.size).toBe(1.34);
    expect(scatterMarker.opacity).toBe(0.68);

    // 独立 scatter3d（无 surface 衬底）保留更易读的点云尺寸（4 * 0.52 = 2.08）
    const standaloneScatter = simplifyPlotlyForThumb(
      {
        data: [{ type: "scatter3d", x: [1, 2], y: [3, 4], z: [5, 6], marker: { size: 4, opacity: 0.85 } }],
        layout: { scene: { camera: { eye: { x: 1.1, y: -1.1, z: 0.8 } } } },
      },
      false,
    );
    const standaloneMarker = (standaloneScatter.data[0] as Record<string, unknown>).marker as Record<string, unknown>;
    expect(standaloneMarker.size).toBe(2.08);
    expect(standaloneMarker.opacity).toBe(0.85);
    expect(((standaloneScatter.layout.scene as Record<string, unknown>).camera as { eye: { x: number } }).eye.x).toBe(1.1);

    // 暗色模式同步 scene 背景与墙面底色，不污染原 figure
    const dark = simplifyPlotlyForThumb(surfaceFig, true);
    const darkScene = dark.layout.scene as Record<string, unknown>;
    expect(darkScene.bgcolor).toBe("#141417");
    expect((darkScene.xaxis as Record<string, unknown>).backgroundcolor).toBe("#141417");
    expect((surfaceFig.data[0] as Record<string, unknown>).colorbar).toBeTruthy();
    expect(((surfaceFig.data[1] as Record<string, unknown>).marker as { size: number }).size).toBe(3.2);
  });

  it("密度元数据缺失或损坏时不抛错：能认出的仍精简，认不出的退回通用行为", () => {
    // meta.density_view 不是对象 → 当作普通图（色标不动，缩略图 annotations 仍剥离）
    const stringMeta = {
      data: [{ type: "heatmap", z: [[1]], showscale: true, colorbar: { thickness: 13 } }],
      layout: { meta: { density_view: "154×80" }, annotations: [{ text: "最密 812 条" }] },
    };
    const fallback = simplifyPlotlyForThumb(stringMeta, false);
    expect(fallback.layout.annotations).toBeUndefined();
    expect((fallback.data[0] as Record<string, unknown>).showscale).toBe(true);

    // density_view 在但色标损坏：仍按密度图精简，只是不换色标（不写坏数据）
    const brokenScales = {
      data: [{ type: "heatmap", z: [[1]], showscale: true, colorscale: "not-a-scale" }],
      layout: {
        meta: { density_view: { colorscales: { light: [[0, "#fff"]], dark: "nope" } } },
        annotations: [{ text: "最密 812 条" }],
        xaxis: { title: { text: "销量" } },
      },
    };
    const density = simplifyPlotlyForThumb(brokenScales, true);
    expect(density.layout.annotations).toBeUndefined();
    const trace = density.data[0] as Record<string, unknown>;
    expect(trace.showscale).toBe(false);
    expect(trace.colorbar).toBeUndefined();
    expect(trace.colorscale).toBe("not-a-scale");

    // 空 meta、非数组 data、空 density_view 都不能抛
    expect(() => simplifyPlotlyForThumb({ layout: { meta: null } }, true)).not.toThrow();
    expect(() => simplifyPlotlyForThumb({ layout: {} }, false)).not.toThrow();
    expect(() =>
      simplifyPlotlyForThumb(
        { data: "oops" as unknown as unknown[], layout: { meta: { density_view: {} } } },
        false,
      ),
    ).not.toThrow();
  });
});

describe("PlotlyThumb component", () => {
  beforeEach(() => {
    plotlyModule.newPlot.mockClear();
    plotlyModule.react.mockClear();
    plotlyModule.purge.mockClear();
    plotlyModule.Fx.unhover.mockClear();
    vi.stubGlobal(
      "fetch",
      vi.fn(async () =>
        Promise.resolve({
          ok: true,
          json: async () => figureResponse,
        }),
      ),
    );
    document.documentElement.dataset.theme = "light";
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("renders an interactive mini chart with themed layout", async () => {
    render(
      <PlotlyThumb previewUrl="/api/sessions/x/artifacts/散点图_1.html/preview" alt="销量与利润" />,
    );
    await waitFor(() => expect(plotlyModule.newPlot).toHaveBeenCalledTimes(1));
    const [, data, layout, config] = plotlyModule.newPlot.mock.calls[0] as unknown as [
      HTMLElement,
      unknown[],
      Record<string, unknown>,
      Record<string, unknown>,
    ];
    expect(data).toHaveLength(1);
    expect(layout.showlegend).toBe(false);
    expect(config.displayModeBar).toBe(false);
  });

  it("re-themes via react when data-theme toggles", async () => {
    render(
      <PlotlyThumb previewUrl="/api/sessions/x/artifacts/散点图_1.html/preview" alt="销量与利润" />,
    );
    await waitFor(() => expect(plotlyModule.newPlot).toHaveBeenCalledTimes(1));
    document.documentElement.dataset.theme = "dark";
    await waitFor(() => expect(plotlyModule.react).toHaveBeenCalledTimes(1));
    const [, , layout] = plotlyModule.react.mock.calls[0] as unknown as [
      HTMLElement,
      unknown[],
      Record<string, unknown>,
    ];
    expect(layout.paper_bgcolor).toBe("#141417");
  });

  it("密度图切主题后把暗色档位色标真正交给 plotly.react", async () => {
    const figure = densityFigureResponse();
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => Promise.resolve({ ok: true, json: async () => figure })),
    );
    render(
      <PlotlyThumb previewUrl="/api/sessions/x/artifacts/散点图_1.html/preview" alt="销量与利润（密度）" />,
    );
    await waitFor(() => expect(plotlyModule.newPlot).toHaveBeenCalledTimes(1));
    const [, firstData, firstLayout] = plotlyModule.newPlot.mock.calls[0] as unknown as [
      HTMLElement,
      unknown[],
      Record<string, unknown>,
    ];
    expect(firstLayout.annotations).toBeUndefined();
    for (const trace of heatmapTraces(firstData)) {
      expect(trace.showscale).toBe(false);
    }

    document.documentElement.dataset.theme = "dark";
    await waitFor(() => expect(plotlyModule.react).toHaveBeenCalledTimes(1));
    const [, darkData] = plotlyModule.react.mock.calls[0] as unknown as [HTMLElement, unknown[]];
    for (const trace of heatmapTraces(darkData)) {
      expect(trace.colorscale).toEqual(figure.layout.meta.density_view.colorscales.dark);
    }
  });

  it("falls back to static thumbnail when plotly-json is missing", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => Promise.resolve({ ok: false, status: 404 })),
    );
    render(
      <PlotlyThumb
        previewUrl="/api/sessions/x/artifacts/散点图_1.html/preview"
        fallbackSrc="/api/sessions/x/artifacts/散点图_1.html/thumbnail"
        alt="销量与利润"
      />,
    );
    // 失败后不渲染 plotly（newPlot 不应被调用），回退组件接管；若静态 PNG 也失败（503）则展示图标兜底
    await waitFor(() => expect(plotlyModule.newPlot).not.toHaveBeenCalled());
    await waitFor(() => expect(document.querySelector(".echart-thumb-fallback")).toBeTruthy());
  });

  it("compacts sankey, parcoords, splom, and scatter text overlays in thumbnails", () => {
    const sankey = simplifyPlotlyForThumb(
      {
        data: [
          {
            type: "sankey",
            node: { label: ["A", "B", "C", "D", "E", "F"] },
            link: { source: [0], target: [1], value: [10] },
          },
        ],
        layout: {},
      },
      true,
    );
    const skTrace = sankey.data[0] as { node: { label: string[] }; arrangement: string; textfont: { color: string } };
    expect(skTrace.arrangement).toBe("snap");
    expect(skTrace.node.label).toEqual(["A", "B", "C", "D", "E", "F"]);
    expect(skTrace.textfont.color).toBe("rgba(0,0,0,0)");

    const parcoords = simplifyPlotlyForThumb(
      {
        data: [{ type: "parcoords", dimensions: [{ label: "续航", values: [500, 600] }] }],
        layout: {},
      },
      false,
    );
    expect((parcoords.layout.margin as { t: number }).t).toBe(18);

    const splom = simplifyPlotlyForThumb(
      {
        data: [{ type: "splom", dimensions: [{ label: "ctDNA", values: [1, 2] }] }],
        layout: { xaxis: {}, yaxis: {} },
      },
      false,
    );
    expect(((splom.data[0] as { dimensions: Array<{ label: string }> }).dimensions)[0].label).toBe("");
    expect((splom.layout.yaxis as { showticklabels: boolean }).showticklabels).toBe(false);

    const scatter = simplifyPlotlyForThumb(
      {
        data: [
          { type: "scatter", mode: "markers+text", x: [1, 2], y: [3, 4], text: ["A", "B"], marker: { size: [20, 40] } },
          { type: "scatter", mode: "text", x: [1.1], y: [3], text: ["0.58 (0.50-0.67)"] },
        ],
        layout: {},
      },
      false,
    );
    expect((scatter.data[0] as { mode: string; marker: { size: number[] } }).mode).toBe("markers");
    expect((scatter.data[0] as { text?: unknown }).text).toBeUndefined();
    expect((scatter.data[0] as { hovertext?: unknown }).hovertext).toEqual(["A", "B"]);
    expect((scatter.data[0] as { marker: { size: number[] } }).marker.size).toEqual([9.6, 12]);
    expect((scatter.data[1] as { visible: boolean }).visible).toBe(false);

    // 统一微缩比例：普通 scatter/scattergl 标量点径（含默认 6 与 6..11 区间）、线宽、箱线/小提琴离群点与边线全部比例收细
    const unified = simplifyPlotlyForThumb(
      {
        data: [
          { type: "scatter", mode: "markers", x: [1, 2], y: [3, 4], marker: { size: 8, line: { width: 1.5 } } },
          { type: "scattergl", mode: "markers", x: [1, 2], y: [3, 4] },
          { type: "scatter", mode: "lines", x: [1, 2], y: [3, 4], line: { width: 3.5 } },
          { type: "scatter", mode: "markers", x: [1], y: [2], marker: { size: [100, 400], sizemode: "area", sizeref: 2 } },
          { type: "box", y: [1, 2, 3, 20], marker: { size: 7, line: { width: 1.2 } }, line: { width: 2.2 } },
          { type: "violin", y: [1, 2, 3, 4] },
        ],
        layout: {},
      },
      false,
    );
    const [sScalar, sDefault, sLine, sArea, boxT, violinT] = unified.data as Array<Record<string, unknown>>;
    expect((sScalar.marker as { size: number; line: { width: number } }).size).toBe(4.4);
    expect((sScalar.marker as { line: { width: number } }).line.width).toBe(0.7);
    expect((sDefault.marker as { size: number }).size).toBe(3.3);
    expect((sLine.line as { width: number }).width).toBe(2);
    expect(sLine.marker).toBeUndefined();
    expect((sArea.marker as { sizeref: number }).sizeref).toBe(6);
    expect((boxT.marker as { size: number; line: { width: number } }).size).toBe(3.8);
    expect((boxT.marker as { line: { width: number } }).line.width).toBe(0.7);
    expect((boxT.line as { width: number }).width).toBe(1.4);
    expect((violinT.marker as { size: number }).size).toBe(3.8);
    expect((violinT.line as { width: number }).width).toBe(1.4);

    const geo = simplifyPlotlyForThumb(
      {
        data: [{ type: "scattergeo", lat: [31], lon: [121], text: ["上海港"], marker: { size: [36], showscale: true, colorbar: { title: "CII" } } }],
        layout: { geo: { bgcolor: "#fbfaf5" } },
      },
      true,
    );
    const geoTrace = geo.data[0] as { showscale: boolean; text?: unknown; hovertext?: unknown; marker: { size: number[]; showscale: boolean; colorbar?: unknown } };
    expect(geoTrace.showscale).toBe(false);
    expect(geoTrace.text).toBeUndefined();
    expect(geoTrace.hovertext).toEqual(["上海港"]);
    expect(geoTrace.marker.showscale).toBe(false);
    expect(geoTrace.marker.colorbar).toBeUndefined();
    expect(geoTrace.marker.size).toEqual([10]);
    expect((geo.layout.geo as { domain: { x: number[]; y: number[] } }).domain).toEqual({ x: [0, 1], y: [0, 1] });

    const funnel = simplifyPlotlyForThumb(
      {
        data: [{ type: "funnel", y: ["曝光", "点击"], x: [100, 20], textinfo: "value+percent initial" }],
        layout: {},
      },
      false,
    );
    expect((funnel.data[0] as { textinfo: string }).textinfo).toBe("none");

    const surface = simplifyPlotlyForThumb(
      {
        data: [{ type: "surface", z: [[1, 2], [3, 4]] }],
        layout: { scene: { xaxis: { title: "航速" } } },
      },
      false,
    );
    expect(((surface.layout.scene as Record<string, { title: { text: string } }>).xaxis).title).toEqual({ text: "" });
    expect(((surface.layout.scene as Record<string, { title: { text: string } }>).yaxis).title).toEqual({ text: "" });
  });

  it("previewUrl 变化时重新拉取新图表数据", async () => {
    const fetchMock = vi.fn(async (url: string) =>
      Promise.resolve({
        ok: true,
        json: async () => ({
          ...figureResponse,
          data: [{ type: "scatter", x: [1], y: [url.includes("second") ? 99 : 1] }],
        }),
      }),
    );
    vi.stubGlobal("fetch", fetchMock);
    const { rerender } = render(
      <PlotlyThumb previewUrl="/api/sessions/x/artifacts/first.html/preview" alt="图一" />,
    );
    await waitFor(() => expect(plotlyModule.newPlot).toHaveBeenCalledTimes(1));

    rerender(<PlotlyThumb previewUrl="/api/sessions/x/artifacts/second.html/preview" alt="图二" />);
    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(2));
    await waitFor(() => expect(plotlyModule.newPlot).toHaveBeenCalledTimes(2));
  });

  it("暗色缩略图同步 geo、polar 及多子图坐标轴（xaxis2/yaxis2）主题色", () => {
    const geoRes = simplifyPlotlyForThumb(
      {
        data: [{ type: "scattergeo", lon: [121.47], lat: [31.23] }],
        layout: { geo: { bgcolor: "#eaf3f8", projection: { type: "natural earth" } } },
      },
      true,
    );
    expect((geoRes.layout.geo as Record<string, unknown>).bgcolor).toBe("#111114");
    expect(geoRes.layout.margin).toEqual({ l: 2, r: 2, t: 2, b: 2 });

    const polarRes = simplifyPlotlyForThumb(
      {
        data: [{ type: "barpolar", r: [10], theta: ["东亚"] }],
        layout: { polar: { bgcolor: "#ffffff" } },
      },
      true,
    );
    expect((polarRes.layout.polar as Record<string, unknown>).bgcolor).toBe("#141417");

    const multiAxisRes = simplifyPlotlyForThumb(
      {
        data: [{ type: "candlestick" }, { type: "bar", yaxis: "y2" }],
        layout: {
          xaxis: { title: { text: "日期" } },
          yaxis: { title: { text: "股价" } },
          yaxis2: { title: { text: "成交量" } },
        },
      },
      true,
    );
    expect((multiAxisRes.layout.yaxis2 as Record<string, unknown>).title).toBeUndefined();
    expect((multiAxisRes.layout.yaxis2 as Record<string, unknown>).gridcolor).toBe("#27272c");
  });

  it("renders a zero-overlap Side-Wing portal tooltip on plotly_hover and clears cleanly on unhover/leave/click/scroll", async () => {
    type Listener = (payload?: unknown) => void;
    const listeners = new Map<string, Set<Listener>>();
    const emit = (event: string, payload?: unknown) => {
      for (const fn of listeners.get(event) ?? []) fn(payload);
    };

    const hostRect = {
      left: 360,
      right: 571,
      top: 180,
      bottom: 312,
      width: 211,
      height: 132,
      x: 360,
      y: 180,
      toJSON: () => ({}),
    } as DOMRect;

    plotlyModule.newPlot.mockImplementationOnce(async (el: HTMLElement) => {
      const graphEl = el as HTMLElement & {
        on?: (ev: string, fn: Listener) => void;
        removeListener?: (ev: string, fn: Listener) => void;
        calcdata?: unknown[];
      };
      graphEl.on = (ev, fn) => {
        if (!listeners.has(ev)) listeners.set(ev, new Set());
        listeners.get(ev)!.add(fn);
      };
      graphEl.removeListener = (ev, fn) => {
        listeners.get(ev)?.delete(fn);
      };
      graphEl.calcdata = [
        [{ min: 98.1, lf: 98.1, q1: 389.05, med: 571.6, q3: 889.125, uf: 1637.4, max: 11928.3 }],
      ];
      vi.spyOn(el, "getBoundingClientRect").mockReturnValue(hostRect);
    });

    const origInnerWidth = window.innerWidth;
    Object.defineProperty(window, "innerWidth", { value: 1280, configurable: true });
    try {
      const { container } = render(
        <PlotlyThumb previewUrl="/api/sessions/x/artifacts/03_latency.html/preview" alt="各模型延迟箱线图" />,
      );
      await waitFor(() => expect(plotlyModule.newPlot).toHaveBeenCalledTimes(1));

      // 触发 7 点水平箱线图悬停爆发 → 仅渲染 1 张紧凑侧翼卡且位于 document.body，不与迷你画布重叠
      act(() => {
        emit("plotly_hover", {
          event: { clientX: 460, clientY: 240 },
          points: [98.1, 98.1, 389.05, 571.6, 889.125, 1637.4, 11928.3].map((x) => ({
            curveNumber: 0,
            pointNumber: 0,
            hoverOnBox: true,
            x,
            y: "gpt-4.1-mini",
            data: { type: "box", name: "gpt-4.1-mini", orientation: "h" },
            fullData: { line: { color: "#4E79A7" } },
          })),
        });
      });

      const tip = document.body.querySelector<HTMLElement>(".plotly-thumb-tooltip");
      expect(tip).toBeTruthy();
      expect(container.contains(tip)).toBe(false); // 挂载在 body Portal，绝不被卡片 overflow:hidden 裁切
      expect(tip?.getAttribute("data-placement")).toBe("right");
      expect(tip?.textContent).toContain("gpt-4.1-mini");
      expect(tip?.textContent).toContain("中位");
      expect(tip?.textContent).toContain("571.6");
      expect(tip?.textContent).toContain("Q1–Q3");
      expect(tip?.textContent).toContain("389.05 – 889.13");
      expect(tip?.textContent).toContain("98.1 – 11,928.3");
      // 零遮挡断言：浮窗左边界严格位于 hostRect.right 之外（overlapW = 0）
      expect(parseFloat(tip!.style.left)).toBeGreaterThanOrEqual(hostRect.right + 10);

      // plotly_unhover 清理
      act(() => emit("plotly_unhover"));
      expect(document.body.querySelector(".plotly-thumb-tooltip")).toBeNull();

      // mouseLeave 清理并调用 Plotly.Fx.unhover
      act(() => {
        emit("plotly_hover", {
          event: { clientY: 220 },
          points: [{ curveNumber: 0, x: 1, y: 2, data: { type: "scatter", name: "系列A" } }],
        });
      });
      expect(document.body.querySelector(".plotly-thumb-tooltip")).toBeTruthy();
      const thumbEl = container.querySelector(".plotly-thumb")!;
      fireEvent.mouseLeave(thumbEl);
      expect(document.body.querySelector(".plotly-thumb-tooltip")).toBeNull();
      expect(plotlyModule.Fx.unhover).toHaveBeenCalledTimes(1);

      // 点击打开预览弹窗前立即收起
      act(() => {
        emit("plotly_hover", {
          event: { clientY: 220 },
          points: [{ curveNumber: 0, x: 1, y: 2, data: { type: "scatter", name: "系列A" } }],
        });
      });
      expect(document.body.querySelector(".plotly-thumb-tooltip")).toBeTruthy();
      fireEvent.click(thumbEl);
      expect(document.body.querySelector(".plotly-thumb-tooltip")).toBeNull();

      // 滚动页面时立即收起
      act(() => {
        emit("plotly_hover", {
          event: { clientY: 220 },
          points: [{ curveNumber: 0, x: 1, y: 2, data: { type: "scatter", name: "系列A" } }],
        });
      });
      expect(document.body.querySelector(".plotly-thumb-tooltip")).toBeTruthy();
      fireEvent.scroll(window);
      expect(document.body.querySelector(".plotly-thumb-tooltip")).toBeNull();

      // 主题切换触发 react 时先解绑旧监听器，不产生重复监听
      document.documentElement.dataset.theme = "dark";
      await waitFor(() => expect(plotlyModule.react).toHaveBeenCalledTimes(1));
      expect(listeners.get("plotly_hover")?.size).toBe(1);
      expect(listeners.get("plotly_unhover")?.size).toBe(1);
    } finally {
      Object.defineProperty(window, "innerWidth", { value: origInnerWidth, configurable: true });
    }
  });

  it("暗色模式同步 geo 陆地/海洋/海岸线/国界配色及统一色板 #94a3b3/#6b7a8c/#cbd8e6", () => {
    // 1. 启用 showland/showocean/showcoastlines/showcountries 时，暗色覆写四项地理配色，亮色不覆写
    const geoFlagFig = {
      data: [{ type: "scattergeo", lon: [121.47], lat: [31.23] }],
      layout: {
        geo: {
          bgcolor: "#F4F6F8",
          showland: true,
          showocean: true,
          showcoastlines: true,
          showcountries: true,
          landcolor: "#f4f4f5",
          oceancolor: "#e6f2ff",
          coastlinecolor: "#a1a1aa",
          countrycolor: "#d4d4d8",
        },
      },
    };
    const darkGeo = simplifyPlotlyForThumb(geoFlagFig, true);
    const darkGeoLayout = darkGeo.layout.geo as Record<string, unknown>;
    expect(darkGeoLayout.bgcolor).toBe("#111114");
    expect(darkGeoLayout.landcolor).toBe("#222227");
    expect(darkGeoLayout.oceancolor).toBe("#141417");
    expect(darkGeoLayout.coastlinecolor).toBe("#52525b");
    expect(darkGeoLayout.countrycolor).toBe("#3f3f46");

    // 暗→亮切换不污染原 figure，亮色地理配色无损保留
    const lightGeo = simplifyPlotlyForThumb(geoFlagFig, false);
    const lightGeoLayout = lightGeo.layout.geo as Record<string, unknown>;
    expect(lightGeoLayout.bgcolor).toBe("#F4F6F8");
    expect(lightGeoLayout.landcolor).toBe("#f4f4f5");
    expect(lightGeoLayout.oceancolor).toBe("#e6f2ff");
    expect(lightGeoLayout.coastlinecolor).toBe("#a1a1aa");
    expect(lightGeoLayout.countrycolor).toBe("#d4d4d8");

    // 2. 仅存在颜色属性键（未显式声明 show* 标志）时暗色同样覆写；全部关闭且无颜色键时不强行注入
    const implicitKeyGeo = simplifyPlotlyForThumb(
      {
        data: [{ type: "choropleth", locations: ["CHN"], z: [1] }],
        layout: { geo: { landcolor: "#eeeeee", coastlinecolor: "#999999" } },
      },
      true,
    );
    const impGeo = implicitKeyGeo.layout.geo as Record<string, unknown>;
    expect(impGeo.landcolor).toBe("#222227");
    expect(impGeo.coastlinecolor).toBe("#52525b");
    expect(impGeo.oceancolor).toBeUndefined();
    expect(impGeo.countrycolor).toBeUndefined();

    const minimalGeo = simplifyPlotlyForThumb(
      {
        data: [{ type: "scattergeo", lon: [121.47], lat: [31.23] }],
        layout: { geo: { showland: false, showocean: false, showcoastlines: false, showcountries: false } },
      },
      true,
    );
    const minGeo = minimalGeo.layout.geo as Record<string, unknown>;
    expect(minGeo.landcolor).toBeUndefined();
    expect(minGeo.oceancolor).toBeUndefined();
    expect(minGeo.coastlinecolor).toBeUndefined();
    expect(minGeo.countrycolor).toBeUndefined();

    // 3. 统一色板暗色双射：#94a3b3 -> #5b697b，#6b7a8c -> #7e8fa3，#cbd8e6 -> #3b4758（风玫瑰平静层/次级柱）
    const paletteFig = {
      data: [
        { type: "barpolar", r: [10], theta: ["东亚"], marker: { color: "#CBD8E6" } },
        { type: "bar", x: ["H1"], y: [100], marker: { color: "#94A3B3" } },
        { type: "scatter", mode: "lines", x: [1, 2], y: [3, 4], line: { color: "#6B7A8C" } },
      ],
      layout: {
        colorway: ["#6B7A8C", "#94A3B3", "#CBD8E6"],
      },
    };
    const darkPal = simplifyPlotlyForThumb(paletteFig, true);
    const [windTrace, silverBar, slateLine] = darkPal.data as Array<Record<string, unknown>>;
    expect((windTrace.marker as { color: string }).color).toBe("#3b4758");
    expect((silverBar.marker as { color: string }).color).toBe("#5b697b");
    expect((slateLine.line as { color: string }).color).toBe("#7e8fa3");
    expect(darkPal.layout.colorway).toEqual(["#7e8fa3", "#5b697b", "#3b4758"]);

    const lightPal = simplifyPlotlyForThumb(paletteFig, false);
    expect(((lightPal.data[0] as Record<string, unknown>).marker as { color: string }).color).toBe("#CBD8E6");
    expect(lightPal.layout.colorway).toEqual(["#6B7A8C", "#94A3B3", "#CBD8E6"]);
  });

  it("suppresses Plotly native .hoverlayer and 3D .hovertext in thumbnail preview CSS only", () => {
    const baseDir = path.dirname(fileURLToPath(import.meta.url));
    const artifactsCss = readFileSync(path.resolve(baseDir, "../../styles/artifacts.css"), "utf8");
    expect(artifactsCss).toMatch(/\.plotly-thumb\s+\.hoverlayer\s*\{[^}]*visibility:\s*hidden\s*!important/);
    expect(artifactsCss).toMatch(/\.plotly-thumb\s+\.hoverlayer\s*\{[^}]*opacity:\s*0\s*!important/);
    expect(artifactsCss).toMatch(/\.plotly-thumb\s+\.hoverlayer\s*\{[^}]*pointer-events:\s*none\s*!important/);
    expect(artifactsCss).toMatch(/\.plotly-thumb\s+\.hovertext\s*\{[^}]*visibility:\s*hidden\s*!important/);
    expect(artifactsCss).toMatch(/\.plotly-thumb\s+\.hovertext\s*\{[^}]*opacity:\s*0\s*!important/);
    expect(artifactsCss).toMatch(/\.plotly-thumb\s+\.hovertext\s*\{[^}]*pointer-events:\s*none\s*!important/);
    // 锚点滚动留白与侧翼提示卡标题 2 行折行防截断
    expect(artifactsCss).toMatch(/\.chart-card-spotlight\s*\{[^}]*scroll-margin-top:\s*72px/);
    expect(artifactsCss).toMatch(/\.chart-card\s*\{[^}]*scroll-margin-top:\s*72px/);
    expect(artifactsCss).toMatch(/\.plotly-thumb-tooltip-title\s*\{[^}]*-webkit-line-clamp:\s*2/);
    expect(artifactsCss).toMatch(/\.plotly-thumb-tooltip-title\s*\{[^}]*white-space:\s*normal/);
    expect(artifactsCss).toMatch(/\.plotly-thumb-tooltip-title\s*\{[^}]*overflow-wrap:\s*anywhere/);

    // 移动端抽屉数据集标题弹性收缩 + 省略号截断，避免 GlareHover grid 隐式列撑破 280px 抽屉导致右边框硬裁切
    const sidebarCss = readFileSync(path.resolve(baseDir, "../../styles/sidebar.css"), "utf8");
    expect(sidebarCss).toMatch(/\.sidebar-glare\s*\{[^}]*grid-template-columns:\s*minmax\(0,\s*1fr\)/);
    expect(sidebarCss).toMatch(
      /\.dataset-button\s*\{[^}]*min-width:\s*0[^}]*max-width:\s*100%[^}]*overflow:\s*hidden/,
    );
    expect(sidebarCss).toMatch(
      /\.dataset-button\s+span\s*\{[^}]*flex:\s*1\s+1\s+0[^}]*min-width:\s*0[^}]*overflow:\s*hidden/,
    );
  });
});

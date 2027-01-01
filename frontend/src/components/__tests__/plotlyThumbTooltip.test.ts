/// <reference types="vitest/globals" />
import {
  buildPlotlyThumbTooltip,
  computeSideWingPosition,
  extractAxisLabels,
  formatPlotlyNumber,
  resolveHoverAnchorY,
  type PlotlyHoverEvent,
  type WingRect,
} from "../plotlyThumbTooltip";

function horizontalOverlap(aLeft: number, aRight: number, bLeft: number, bRight: number): number {
  return Math.max(0, Math.min(aRight, bRight) - Math.max(aLeft, bLeft));
}

function verticalOverlap(aTop: number, aBottom: number, bTop: number, bBottom: number): number {
  return Math.max(0, Math.min(aBottom, bBottom) - Math.max(aTop, bTop));
}

describe("plotlyThumbTooltip.formatPlotlyNumber & extractAxisLabels", () => {
  it("formats zero, decimals, thousands, 万/亿, tiny values, and rejects non-finite numbers", () => {
    expect(formatPlotlyNumber(0)).toBe("0");
    expect(formatPlotlyNumber(-0)).toBe("0");
    expect(formatPlotlyNumber(88.97)).toBe("88.97");
    expect(formatPlotlyNumber(571.6)).toBe("571.6");
    expect(formatPlotlyNumber(0.555)).toBe("0.555");
    expect(formatPlotlyNumber(0.0025)).toBe("2.50e-3");
    expect(formatPlotlyNumber(11928.3)).toBe("11,928.3");
    expect(formatPlotlyNumber(26422750)).toBe("2642.3万");
    expect(formatPlotlyNumber(350000000)).toBe("3.5亿");
    expect(formatPlotlyNumber(Number.NaN)).toBe("");
    expect(formatPlotlyNumber(Number.POSITIVE_INFINITY)).toBe("");
    expect(formatPlotlyNumber("123")).toBe("");
  });

  it("extracts concise axis labels from 2D and 3D scene layouts", () => {
    expect(
      extractAxisLabels({
        xaxis: { title: { text: "端到端延迟（ms，对数刻度）" } },
        yaxis: { title: "评测质量 (分)" },
      }),
    ).toEqual({ x: "端到端延迟", y: "评测质量", z: undefined });

    expect(
      extractAxisLabels({
        scene: {
          xaxis: { title: { text: "温度 (°C)" } },
          yaxis: { title: { text: "压力 (bar)" } },
          zaxis: { title: { text: "良率 (%)" } },
        },
      }),
    ).toEqual({ x: "温度", y: "压力", z: "良率" });
  });
});

describe("plotlyThumbTooltip.buildPlotlyThumbTooltip - box & violin consolidation", () => {
  it("consolidates 7-point horizontal box-plot hover burst into ONE compact card without calcdata", () => {
    // 复现 03_latency_log_distribution.plotly.json 的真实 7 点爆发事件
    const event: PlotlyHoverEvent = {
      points: [98.1, 98.1, 389.05, 571.6, 889.125, 1637.4, 11928.3].map((x) => ({
        curveNumber: 4,
        pointNumber: 0,
        hoverOnBox: true,
        x,
        y: "qwen-max",
        data: { type: "box", name: "qwen-max", orientation: "h" },
        fullData: { line: { color: "#9C755F" }, fillcolor: "rgba(156,117,95,0.5)" },
      })),
    };
    const tip = buildPlotlyThumbTooltip(event);
    expect(tip).toEqual({
      title: "qwen-max",
      subtitle: undefined,
      color: "#9C755F",
      rows: [
        { label: "中位", value: "571.6" },
        { label: "Q1–Q3", value: "389.05 – 889.13" },
        { label: "范围", value: "98.1 – 11,928.3" },
      ],
    });
  });

  it("uses live Plotly calcdata for exact box/violin statistics even when KDE cursor point is included", () => {
    const calcdata = [
      [
        { pos: 0, min: -82, lf: -68.8, q1: -24.525, med: -7.5, mean: -8.52, q3: 7.475, uf: 51.5, max: 62 },
        { pos: 1, min: -78, lf: -70, q1: -24.525, med: -7.3, mean: -8.64, q3: 8.575, uf: 55, max: 62 },
      ],
    ];
    const event: PlotlyHoverEvent = {
      points: [33.7, 62, 8.575, -7.3, -8.64, -24.525, -78].map((y) => ({
        curveNumber: 0,
        pointNumber: 1,
        x: "低表达(1-49%)",
        y,
        data: { type: "violin", name: "对照组" },
        fullData: { fillcolor: "rgba(225,87,89,0.35)" },
      })),
    };
    const tip = buildPlotlyThumbTooltip(event, { calcdata });
    expect(tip).toEqual({
      title: "低表达(1-49%)",
      subtitle: "对照组",
      color: "rgba(225,87,89,0.35)",
      rows: [
        { label: "中位", value: "-7.3" },
        { label: "Q1–Q3", value: "-24.52 – 8.57" },
        { label: "范围", value: "-78 – 62" },
        { label: "均值", value: "-8.64" },
      ],
    });
  });

  it("parses explicit labeled box stat strings (including Unicode minus and k suffix)", () => {
    const event: PlotlyHoverEvent = {
      points: [
        { curveNumber: 1, y: "gpt-4.1-mini", hovertext: "(min: 85.2, gpt-4.1-mini)", data: { type: "box", orientation: "h", name: "gpt-4.1-mini" } },
        { curveNumber: 1, y: "gpt-4.1-mini", hovertext: "(q1: 298.0, gpt-4.1-mini)", data: { type: "box", orientation: "h", name: "gpt-4.1-mini" } },
        { curveNumber: 1, y: "gpt-4.1-mini", hovertext: "(median: 412.5, gpt-4.1-mini)", data: { type: "box", orientation: "h", name: "gpt-4.1-mini" } },
        { curveNumber: 1, y: "gpt-4.1-mini", hovertext: "(q3: 615.4, gpt-4.1-mini)", data: { type: "box", orientation: "h", name: "gpt-4.1-mini" } },
        { curveNumber: 1, y: "gpt-4.1-mini", hovertext: "(max: 5.42k, gpt-4.1-mini)", data: { type: "box", orientation: "h", name: "gpt-4.1-mini" } },
      ],
    };
    const tip = buildPlotlyThumbTooltip(event);
    expect(tip?.title).toBe("gpt-4.1-mini");
    expect(tip?.rows).toEqual([
      { label: "中位", value: "412.5" },
      { label: "Q1–Q3", value: "298 – 615.4" },
      { label: "范围", value: "85.2 – 5,420" },
    ]);
  });

  it("formats single outlier hover on box plot as one concise sample point", () => {
    const event: PlotlyHoverEvent = {
      points: [
        {
          curveNumber: 3,
          pointNumber: 415,
          x: 1259.7,
          y: "deepseek-v3",
          data: { type: "box", name: "deepseek-v3", orientation: "h" },
          fullData: { line: { color: "#E15759" } },
        },
      ],
    };
    const tip = buildPlotlyThumbTooltip(event);
    expect(tip).toEqual({
      title: "deepseek-v3",
      subtitle: undefined,
      color: "#E15759",
      rows: [{ label: "样本点", value: "1,259.7" }],
    });
  });

  it("consolidates 5-point vertical box plot cleanly", () => {
    const event: PlotlyHoverEvent = {
      points: [120, 200, 260, 340, 500].map((y) => ({
        curveNumber: 0,
        hoverOnBox: true,
        x: "数码配件",
        y,
        data: { type: "box", name: "数码配件" },
      })),
    };
    const tip = buildPlotlyThumbTooltip(event);
    expect(tip?.title).toBe("数码配件");
    expect(tip?.rows).toEqual([
      { label: "中位", value: "260" },
      { label: "Q1–Q3", value: "200 – 340" },
      { label: "范围", value: "120 – 500" },
    ]);

    // 双负区间使用 `~` 分隔，避免 `-55.22 – -28.15` 的双减号视觉混淆
    const negViolin = buildPlotlyThumbTooltip(
      {
        points: [-93.9, -55.22, -42.4, -28.15, 15.5].map((y) => ({
          curveNumber: 0,
          pointNumber: 0,
          x: "高表达(≥50%)",
          y,
          data: { type: "violin", name: "实验组" },
        })),
      },
      { calcdata: [[{ min: -93.9, q1: -55.22, med: -42.4, q3: -28.15, max: 15.5 }]] },
    );
    expect(negViolin?.rows).toEqual([
      { label: "中位", value: "-42.4" },
      { label: "Q1–Q3", value: "-55.22 ~ -28.15" },
      { label: "范围", value: "-93.9 – 15.5" },
    ]);
  });
});

describe("plotlyThumbTooltip.buildPlotlyThumbTooltip - all Plotly trace types", () => {
  it("handles scatter with hovertext + axis labels, multi-series shared X, and horizontal/vertical bars", () => {
    const scatter = buildPlotlyThumbTooltip(
      {
        points: [
          {
            curveNumber: 1,
            x: 0.68,
            y: 88.97,
            hovertext: "<b>deepseek-v3</b>",
            data: { type: "scatter", name: "前沿最优模型" },
            fullData: { marker: { color: "#2A9D8F" } },
          },
        ],
      },
      { axisLabels: { x: "单价", y: "评测质量" } },
    );
    expect(scatter).toEqual({
      title: "deepseek-v3",
      subtitle: "前沿最优模型",
      color: "#2A9D8F",
      rows: [
        { label: "单价", value: "0.68" },
        { label: "评测质量", value: "88.97" },
      ],
    });

    const multiLine = buildPlotlyThumbTooltip({
      points: [
        { curveNumber: 0, x: "2025-03", y: 1280.5, data: { type: "scatter", name: "GMV" }, fullData: { line: { color: "#4E79A7" } } },
        { curveNumber: 1, x: "2025-03", y: 34.2, data: { type: "scatter", name: "毛利率" } },
      ],
    });
    expect(multiLine).toEqual({
      title: "2025-03",
      color: "#4E79A7",
      rows: [
        { label: "GMV", value: "1,280.5" },
        { label: "毛利率", value: "34.2" },
      ],
    });

    const hBar = buildPlotlyThumbTooltip({
      points: [{ curveNumber: 0, x: 4200, y: "华东", data: { type: "bar", orientation: "h", name: "销售额" } }],
    });
    expect(hBar).toEqual({
      title: "华东",
      color: undefined,
      rows: [{ label: "销售额", value: "4,200" }],
    });

    const vBar = buildPlotlyThumbTooltip({
      points: [{ curveNumber: 0, pointNumber: 1, x: "Q2", y: 980, data: { type: "bar", name: "订单数" }, fullData: { marker: { color: ["#111", "#2563eb"] } } }],
    });
    expect(vBar).toEqual({
      title: "Q2",
      color: "#2563eb",
      rows: [{ label: "订单数", value: "980" }],
    });
  });

  it("handles heatmap (regular and density), barpolar, scattergeo, and choropleth", () => {
    const cohortHeatmap = buildPlotlyThumbTooltip({
      points: [{ curveNumber: 0, x: "M+4", y: "2025-06-01", z: 83.3, text: "83%", data: { type: "heatmap" } }],
    });
    expect(cohortHeatmap).toEqual({
      title: "2025-06-01 · M+4",
      subtitle: undefined,
      color: undefined,
      rows: [{ label: "数值", value: "83%" }],
    });

    const densityHeatmap = buildPlotlyThumbTooltip(
      {
        points: [
          {
            curveNumber: 0,
            x: 1,
            y: 2,
            z: 3,
            customdata: [10, 20, 100, 200, 812, 4.5],
            data: { type: "heatmap", name: "华东", hovertemplate: "记录数 %{customdata[4]}" },
          },
        ],
      },
      { axisLabels: { x: "销量", y: "利润" } },
    );
    expect(densityHeatmap).toEqual({
      title: "华东",
      color: undefined,
      rows: [
        { label: "记录数", value: "812" },
        { label: "销量", value: "10 ~ 20" },
        { label: "利润", value: "100 ~ 200" },
      ],
    });

    const polar = buildPlotlyThumbTooltip({
      points: [{ curveNumber: 3, r: 43.5, theta: "东亚近海", data: { type: "barpolar", name: "台风气旋" }, fullData: { marker: { color: "#E15759" } } }],
    });
    expect(polar).toEqual({
      title: "台风气旋",
      color: "#E15759",
      rows: [
        { label: "方向", value: "东亚近海" },
        { label: "数值", value: "43.5" },
      ],
    });

    const geo = buildPlotlyThumbTooltip({
      points: [
        {
          curveNumber: 14,
          lat: 40.67,
          lon: -74.04,
          hovertext: "纽约新泽西港",
          "marker.color": 13.84,
          data: { type: "scattergeo", name: "枢纽港口" },
        },
      ],
    });
    expect(geo).toEqual({
      title: "纽约新泽西港",
      subtitle: "枢纽港口",
      color: undefined,
      rows: [
        { label: "指标", value: "13.84" },
        { label: "坐标", value: "40.7°, -74.0°" },
      ],
    });
  });

  it("handles pie, sunburst, treemap, sankey (node & link), funnel, waterfall, candlestick, and 3D surface", () => {
    const pie = buildPlotlyThumbTooltip({
      points: [{ curveNumber: 0, label: "华南", value: 310, percent: 0.3406, color: "#ff7f0e", data: { type: "pie", name: "区域占比" } }],
    });
    expect(pie).toEqual({
      title: "华南",
      subtitle: "区域占比",
      color: "#ff7f0e",
      rows: [
        { label: "数值", value: "310" },
        { label: "占比", value: "34.1%" },
      ],
    });

    const sunburst = buildPlotlyThumbTooltip({
      points: [{ curveNumber: 0, label: "华南", parent: "总计", value: 310, percentRoot: 0.425, data: { type: "sunburst", name: "trace 0" } }],
    });
    expect(sunburst).toEqual({
      title: "华南",
      subtitle: "总计",
      color: undefined,
      rows: [
        { label: "数值", value: "310" },
        { label: "占比", value: "42.5%" },
      ],
    });

    const sankeyNode = buildPlotlyThumbTooltip({
      points: [{ curveNumber: 0, label: "整车毛利", value: 688.4, color: "#59A14F", trace: { type: "sankey" } }],
    });
    expect(sankeyNode).toEqual({
      title: "整车毛利",
      color: "#59A14F",
      rows: [{ label: "合计", value: "688.4" }],
    });

    const sankeyLink = buildPlotlyThumbTooltip({
      points: [
        {
          curveNumber: 0,
          source: { label: "欧洲营收" },
          target: { label: "全球整车营收" },
          value: 688,
          color: "rgba(42,157,143,0.32)",
          trace: { type: "sankey" },
        },
      ],
    });
    expect(sankeyLink).toEqual({
      title: "欧洲营收 → 全球整车营收",
      color: "rgba(42,157,143,0.32)",
      rows: [{ label: "流量", value: "688" }],
    });

    const longSankeyLink = buildPlotlyThumbTooltip({
      points: [
        {
          curveNumber: 0,
          source: { label: "亚太营收 · $1,363M" },
          target: { label: "全球整车营收 · $2,739M" },
          value: 1363,
          color: "rgba(43,91,132,0.32)",
          trace: { type: "sankey" },
        },
      ],
    });
    expect(longSankeyLink).toEqual({
      title: "亚太营收 · $1,363M",
      subtitle: "→ 全球整车营收 · $2,739M",
      color: "rgba(43,91,132,0.32)",
      rows: [{ label: "流量", value: "1,363" }],
    });

    const funnel = buildPlotlyThumbTooltip({
      points: [
        {
          curveNumber: 0,
          x: 26422750,
          y: "广告曝光",
          percentInitial: 1,
          percentPrevious: 1,
          data: { type: "funnel", name: "trace 0", orientation: "h" },
        },
      ],
    });
    expect(funnel).toEqual({
      title: "广告曝光",
      subtitle: undefined,
      color: undefined,
      rows: [
        { label: "数量", value: "2642.3万" },
        { label: "较首步", value: "100%" },
      ],
    });

    const waterfall = buildPlotlyThumbTooltip({
      points: [{ curveNumber: 0, x: "营销扣减", delta: -120.5, final: 1391.2, measure: "relative", data: { type: "waterfall" } }],
    });
    expect(waterfall).toEqual({
      title: "营销扣减",
      subtitle: undefined,
      color: undefined,
      rows: [
        { label: "变动", value: "-120.5" },
        { label: "累计", value: "1,391.2" },
      ],
    });

    const candlestick = buildPlotlyThumbTooltip({
      points: [{ curveNumber: 0, x: "2025-02-17", open: 218.5, high: 226.0, low: 215.2, close: 224.8, data: { type: "candlestick", name: "NEV 日K线" } }],
    });
    expect(candlestick).toEqual({
      title: "2025-02-17",
      subtitle: "NEV 日K线",
      color: undefined,
      rows: [
        { label: "开 / 收", value: "218.5 / 224.8" },
        { label: "高 / 低", value: "226 / 215.2" },
      ],
    });

    const surface3d = buildPlotlyThumbTooltip(
      {
        points: [{ curveNumber: 1, x: 184.52, y: 3.821, z: 99.45, data: { type: "scatter3d", name: "实测采样批次" } }],
      },
      { axisLabels: { x: "温度", y: "压力", z: "良率" } },
    );
    expect(surface3d).toEqual({
      title: "实测采样批次",
      color: undefined,
      rows: [
        { label: "温度", value: "184.52" },
        { label: "压力", value: "3.82" },
        { label: "良率", value: "99.45" },
      ],
    });
  });

  it("returns null on empty/malformed hover events and strips HTML safely", () => {
    expect(buildPlotlyThumbTooltip(null)).toBeNull();
    expect(buildPlotlyThumbTooltip({ points: [] })).toBeNull();
    const multiline = buildPlotlyThumbTooltip({
      points: [{ curveNumber: 0, hovertext: "<b>核心样本</b><br>评分：95.4<br>置信：高<extra></extra>", data: { type: "scatter", name: "trace 0" } }],
    });
    expect(multiline).toEqual({
      title: "核心样本",
      subtitle: undefined,
      color: undefined,
      rows: [
        { label: "评分", value: "95.4" },
        { label: "置信", value: "高" },
      ],
    });

    // 覆盖无冒号多行文本、纯数值兜底、长文本截断与空点防护
    const plainLines = buildPlotlyThumbTooltip({
      points: [{ curveNumber: 0, text: "第一行非常非常长的标题文字明显超出二十八个字符应该被自动截断省略掉\n无分隔纯说明", data: { type: "scatter", name: "备注" } }],
    });
    expect(plainLines?.title.endsWith("…")).toBe(true);
    expect(plainLines?.rows).toEqual([{ label: "", value: "无分隔纯说明" }]);

    expect(buildPlotlyThumbTooltip({ points: [{ curveNumber: 0, value: 42, data: { type: "indicator", name: "KPI" } }] })).toEqual({
      title: "KPI",
      color: undefined,
      rows: [{ label: "数值", value: "42" }],
    });
    expect(buildPlotlyThumbTooltip({ points: [{ curveNumber: 0, data: { type: "candlestick" } }] })).toBeNull();
    expect(buildPlotlyThumbTooltip({ points: [{ curveNumber: 0, data: { type: "scatter" } }] })).toBeNull();
  });

  it("covers edge branches for box/violin stat inference, choropleth, waterfall, funnel, and calcdata recovery", () => {
    // calcdata 索引与事件中位不匹配时，按中位数扫描匹配正确分组
    const calcdata = [
      [
        { min: 1, q1: 2, med: 3, q3: 4, max: 5 },
        { min: 10, q1: 20, med: 30, q3: 40, max: 50 },
      ],
    ];
    const recovered = buildPlotlyThumbTooltip(
      {
        points: [10, 20, 30, 40, 50].map((y) => ({
          curveNumber: 0,
          pointNumber: 0,
          hoverOnBox: true,
          x: "第二组",
          y,
          data: { type: "box", name: "第二组" },
        })),
      },
      { calcdata },
    );
    expect(recovered?.rows).toEqual([
      { label: "中位", value: "30" },
      { label: "Q1–Q3", value: "20 – 40" },
      { label: "范围", value: "10 – 50" },
    ]);

    // 6 点与 8 点箱线推断、lower/upper fence 与 mean 文本解析（含 Unicode 负号与 M/B 后缀）
    const sixPts = buildPlotlyThumbTooltip({
      points: [10, 20, 25, 30, 40, 60].map((y) => ({ curveNumber: 0, x: "G6", y, data: { type: "box" } })),
    });
    expect(sixPts?.rows[0]).toEqual({ label: "中位", value: "30" });

    const eightPts = buildPlotlyThumbTooltip({
      points: [1, 5, 10, 15, 20, 25, 30, 40].map((y) => ({ curveNumber: 0, x: "G8", y, data: { type: "box" } })),
    });
    expect(eightPts?.rows.map((r) => r.label)).toEqual(["中位", "Q1–Q3", "范围"]);

    const labeledStats = buildPlotlyThumbTooltip({
      points: [
        { curveNumber: 0, x: "S", hovertext: "lower fence: −1.5m, upper fence: 2.5b, mean: 120", data: { type: "box" } },
      ],
    });
    expect(labeledStats?.rows).toEqual([
      { label: "范围", value: "-150万 – 25亿" },
      { label: "均值", value: "120" },
    ]);

    // choropleth（带 z 值）、waterfall（正变动 + 前缀与无 delta 兜底）、funnel（垂直 + 不同上步占比）
    const choropleth = buildPlotlyThumbTooltip({
      points: [{ curveNumber: 0, location: "CHN", z: 92.5, data: { type: "choropleth", name: "指数" } }],
    });
    expect(choropleth?.rows).toEqual([{ label: "数值", value: "92.5" }]);

    const wfPlus = buildPlotlyThumbTooltip({
      points: [{ curveNumber: 0, x: "新增收入", delta: 350, final: 1860, measure: "relative", data: { type: "waterfall" } }],
    });
    expect(wfPlus?.rows[0]).toEqual({ label: "变动", value: "+350" });

    const wfFallback = buildPlotlyThumbTooltip({
      points: [{ curveNumber: 0, x: "初始", y: 500, data: { type: "waterfall" } }],
    });
    expect(wfFallback?.rows).toEqual([{ label: "数值", value: "500" }]);

    const funnelStep2 = buildPlotlyThumbTooltip({
      points: [
        { curveNumber: 0, x: "下单", y: 5000, percentInitial: 0.25, percentPrevious: 0.5, data: { type: "funnel", orientation: "v" } },
      ],
    });
    expect(funnelStep2?.rows).toEqual([
      { label: "数量", value: "5,000" },
      { label: "较首步", value: "25%" },
      { label: "较上步", value: "50%" },
    ]);
  });
});

describe("plotlyThumbTooltip.computeSideWingPosition & resolveHoverAnchorY", () => {
  const hostCenter: WingRect = { left: 400, right: 611, top: 200, bottom: 332, width: 211, height: 132 };

  it("docks to right side wing with overlapW === 0 when space permits", () => {
    const pos = computeSideWingPosition({
      hostRect: hostCenter,
      tipSize: { width: 170, height: 78 },
      anchorY: 260,
      viewport: { width: 1280, height: 800 },
    });
    expect(pos.placement).toBe("right");
    expect(pos.left).toBe(621);
    expect(horizontalOverlap(pos.left, pos.left + 170, hostCenter.left, hostCenter.right)).toBe(0);
    expect(pos.top).toBeGreaterThanOrEqual(hostCenter.top);
    expect(pos.top + 78).toBeLessThanOrEqual(hostCenter.bottom);
  });

  it("flips to left side wing with overlapW === 0 near the right viewport edge", () => {
    const rightEdgeHost: WingRect = { left: 1020, right: 1231, top: 200, bottom: 332, width: 211, height: 132 };
    const pos = computeSideWingPosition({
      hostRect: rightEdgeHost,
      tipSize: { width: 175, height: 78 },
      anchorY: 250,
      viewport: { width: 1280, height: 800 },
    });
    expect(pos.placement).toBe("left");
    expect(pos.left).toBe(1020 - 10 - 175);
    expect(horizontalOverlap(pos.left, pos.left + 175, rightEdgeHost.left, rightEdgeHost.right)).toBe(0);
    expect(pos.left).toBeGreaterThanOrEqual(8);
  });

  it("falls back above/below the mini canvas with zero overlap on narrow mobile viewports", () => {
    const narrowHost: WingRect = { left: 80, right: 291, top: 240, bottom: 372, width: 211, height: 132 };
    const topPos = computeSideWingPosition({
      hostRect: narrowHost,
      tipSize: { width: 180, height: 76 },
      anchorY: 300,
      viewport: { width: 375, height: 667 },
    });
    expect(topPos.placement).toBe("top");
    expect(verticalOverlap(topPos.top, topPos.top + 76, narrowHost.top, narrowHost.bottom)).toBe(0);
    expect(topPos.left).toBeGreaterThanOrEqual(8);
    expect(topPos.left + 180).toBeLessThanOrEqual(375 - 8);

    // 顶部空间不足时自动落到画布下方（同样零重叠）
    const topEdgeHost: WingRect = { left: 80, right: 291, top: 20, bottom: 152, width: 211, height: 132 };
    const bottomPos = computeSideWingPosition({
      hostRect: topEdgeHost,
      tipSize: { width: 180, height: 76 },
      anchorY: 80,
      viewport: { width: 375, height: 667 },
    });
    expect(bottomPos.placement).toBe("bottom");
    expect(verticalOverlap(bottomPos.top, bottomPos.top + 76, topEdgeHost.top, topEdgeHost.bottom)).toBe(0);

    // 极端极小视口（四向均放不下）时走安全边界兜底，绝不溢出视口
    const tinyPos = computeSideWingPosition({
      hostRect: topEdgeHost,
      tipSize: { width: 180, height: 160 },
      anchorY: 80,
      viewport: { width: 220, height: 200 },
    });
    expect(tinyPos.placement).toBe("fallback");
    expect(tinyPos.left).toBeGreaterThanOrEqual(8);
    expect(tinyPos.top).toBeGreaterThanOrEqual(8);
  });

  it("locks docking side by fixed wing budget (>=200px) and stabilizes vertical position against cursor Y jitter", () => {
    // 右列卡片右侧仅剩 210px（< 200 + 10 + 8 = 218px），左侧充裕：
    // 即使 tipW 从 150 变到 196、anchorY 从顶边扫到底边，始终锁定在左侧翼区且 top 完全不动！
    const rightColHost: WingRect = { left: 1120, right: 1710, top: 220, bottom: 430, width: 590, height: 210 };
    const posA = computeSideWingPosition({
      hostRect: rightColHost,
      tipSize: { width: 150, height: 74 },
      anchorY: 230,
      viewport: { width: 1920, height: 1080 },
    });
    const posB = computeSideWingPosition({
      hostRect: rightColHost,
      tipSize: { width: 196, height: 74 },
      anchorY: 420,
      viewport: { width: 1920, height: 1080 },
    });
    expect(posA.placement).toBe("left");
    expect(posB.placement).toBe("left");
    expect(posA.top).toBe(288); // 220 + (210 - 74) / 2
    expect(posB.top).toBe(288);
    expect(horizontalOverlap(posA.left, posA.left + 150, rightColHost.left, rightColHost.right)).toBe(0);
    expect(horizontalOverlap(posB.left, posB.left + 196, rightColHost.left, rightColHost.right)).toBe(0);
  });

  it("resolves anchorY from event.clientY, 3D bbox midpoint, yPixel, or hostRect midpoint", () => {
    expect(resolveHoverAnchorY({ event: { clientY: 245 } }, hostCenter)).toBe(245);
    expect(resolveHoverAnchorY({ event: null, points: [{ bbox: { y0: 220, y1: 260 } }] }, hostCenter)).toBe(240);
    expect(resolveHoverAnchorY({ event: null, points: [{ yPixel: 42 }] }, hostCenter)).toBe(242);
    expect(resolveHoverAnchorY({ event: null, points: [{}] }, hostCenter)).toBe(266);
  });
});

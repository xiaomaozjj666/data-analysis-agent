import React, { useEffect, useRef, useState } from "react";
import { pickChartIcon } from "../constants";
import { fetchJsonWithTimeout } from "../utils/api";
import useInView from "../hooks/useInView";
import {
  asRecord,
  pickBands,
  readDensityBands,
  type DensityBand,
  type DensityBands,
} from "./densityThumb";

interface EChartThumbProps {
  /** 图表 preview_url（/api/sessions/{sid}/artifacts/{name}/preview），
      用于推导 echarts-json 地址与点击预览回调。 */
  previewUrl: string;
  alt: string;
}

// 递归移除 option 中以字符串存档的 JS 函数（"function(...){...}"）。
// 迷你图只渲染基础图形，不执行任何代码——避免 new Function 执行
// 产物 JSON 里任意字符串的安全风险（与 dashboard 服务端还原不同，
// 前端没有可信的执行上下文）。
function stripFunctions(node: unknown): unknown {
  if (typeof node === "string") {
    const s = node.trim();
    if (s.startsWith("function(") && s.endsWith("}")) return undefined;
    return node;
  }
  if (Array.isArray(node)) {
    const cleaned = node.map(stripFunctions).filter((v) => v !== undefined);
    return cleaned;
  }
  if (node && typeof node === "object") {
    const out: Record<string, unknown> = {};
    for (const [key, value] of Object.entries(node as Record<string, unknown>)) {
      const cleaned = stripFunctions(value);
      if (cleaned !== undefined) out[key] = cleaned;
    }
    return out;
  }
  return node;
}

function parseHexRgb(color: string): [number, number, number] | null {
  const m = /^#([0-9a-f]{3}|[0-9a-f]{6})$/i.exec(color.trim());
  if (!m) return null;
  const raw = m[1];
  const hex = raw.length === 3 ? raw.split("").map((c) => c + c).join("") : raw;
  const n = parseInt(hex, 16);
  return [(n >> 16) & 255, (n >> 8) & 255, n & 255];
}

function isLightBorderColor(color: unknown): boolean {
  if (typeof color !== "string") return false;
  const trimmed = color.trim().toLowerCase();
  if (trimmed === "white") return true;
  const rgb = parseHexRgb(trimmed);
  if (!rgb) return false;
  const [, , l] = rgbToHsl(rgb[0], rgb[1], rgb[2]);
  return l >= 0.85;
}

function isVeryDarkColor(color: unknown): boolean {
  if (typeof color !== "string") return false;
  const rgb = parseHexRgb(color);
  if (!rgb) return false;
  const [, , l] = rgbToHsl(rgb[0], rgb[1], rgb[2]);
  return l < 0.25;
}

// 暗色画布热力图色带自适应：
// 1. 浅→深单调色带（如 #F8FAFC → #1E3A5F 或 #F4F4F5 → #D97706 → #9F1239）：
//    整体翻转为严格单调的暗→亮阶梯（#1b1b20 起步至高值亮色 L≈0.66），保留各段色相，消除反序灰白带；
// 2. 发散色带含近白中点（如相关性矩阵红→#F4F4F5→蓝）：
//    将近白中点压至曜石中性灰 #222228，两侧翼平滑升亮至两端高对比度；
// 3. 其它常规色带：沿用深色提亮策略。
function adaptHeatmapColorsForDark(sourceColors: string[]): string[] {
  const parsed = sourceColors.map((hex) => {
    const rgb = parseHexRgb(hex);
    return { hex, hsl: rgb ? rgbToHsl(rgb[0], rgb[1], rgb[2]) : null };
  });
  const n = parsed.length;
  const firstHsl = parsed[0]?.hsl;
  const lastHsl = parsed[n - 1]?.hsl;

  if (n >= 2 && firstHsl && lastHsl && firstHsl[2] >= 0.85 && lastHsl[2] <= 0.45) {
    const [anchorH, anchorS] = lastHsl;
    return parsed.map((entry, idx) => {
      if (idx === 0) return "#1b1b20";
      if (!entry.hsl) return entry.hex;
      const t = idx / (n - 1);
      const targetL = 0.11 + t * (0.66 - 0.11);
      const [h, s] = entry.hsl;
      const useOwnHue = s >= 0.2;
      const outH = useOwnHue ? h : anchorH;
      const outS = useOwnHue
        ? Math.min(0.82, Math.max(s, 0.38))
        : Math.min(0.55, Math.max(anchorS * (0.45 + 0.55 * t), 0.24));
      return hslToHex(outH, outS, targetL);
    });
  }

  if (n >= 3) {
    let midIdx = -1;
    let maxMidL = 0;
    for (let i = 1; i < n - 1; i++) {
      const l = parsed[i].hsl?.[2] ?? 0;
      if (l >= 0.88 && l > maxMidL) {
        maxMidL = l;
        midIdx = i;
      }
    }
    if (midIdx > 0) {
      return parsed.map((entry, idx) => {
        if (idx === midIdx) return "#222228";
        if (!entry.hsl) return entry.hex;
        const sideLen = idx < midIdx ? midIdx : n - 1 - midIdx;
        const d = Math.abs(idx - midIdx) / Math.max(1, sideLen);
        const targetL = 0.24 + d * (0.60 - 0.24);
        const [h, s] = entry.hsl;
        return hslToHex(h, Math.min(0.78, Math.max(s, 0.42)), targetL);
      });
    }
  }

  return sourceColors.map((hex, idx) => {
    if (idx === 0 && n >= 3 && (parsed[0].hsl?.[2] ?? 0) >= 0.9) return "#1b1b20";
    return boostForDark(hex);
  });
}

// #RRGGBB → HSL，暗色画布上把深色系提亮：热力图单元格颜色是
// visualMap 阶色板（浅→深蓝/红），深色端在 #141417 画布上几乎与
// 背景融为一体；只提亮明度 < 0.6 的颜色，浅色端保持不变，色相不受影响。
function boostForDark(hex: string): string {
  const m = /^#([0-9a-f]{6})$/i.exec(hex);
  if (!m) return hex;
  const n = parseInt(m[1], 16);
  const r = (n >> 16) & 255;
  const g = (n >> 8) & 255;
  const b = n & 255;
  const [h, s, l] = rgbToHsl(r, g, b);
  // 浅色端保持原样（含大小写），只提亮深色端
  if (l >= 0.6) return hex;
  const boosted = Math.min(0.82, l * 1.9);
  return hslToHex(h, s, boosted);
}

function rgbToHsl(r: number, g: number, b: number): [number, number, number] {
  const rr = r / 255;
  const gg = g / 255;
  const bb = b / 255;
  const max = Math.max(rr, gg, bb);
  const min = Math.min(rr, gg, bb);
  const l = (max + min) / 2;
  if (max === min) return [0, 0, l];
  const d = max - min;
  const s = l > 0.5 ? d / (2 - max - min) : d / (max + min);
  let h = 0;
  if (max === rr) h = ((gg - bb) / d + (gg < bb ? 6 : 0)) / 6;
  else if (max === gg) h = ((bb - rr) / d + 2) / 6;
  else h = ((rr - gg) / d + 4) / 6;
  return [h, s, l];
}

function hslToHex(h: number, s: number, l: number): string {
  if (s === 0) {
    const v = Math.round(l * 255);
    return `#${[v, v, v].map((x) => x.toString(16).padStart(2, "0")).join("")}`;
  }
  const hue2rgb = (p: number, q: number, t: number): number => {
    let tt = t;
    if (tt < 0) tt += 1;
    if (tt > 1) tt -= 1;
    if (tt < 1 / 6) return p + (q - p) * 6 * tt;
    if (tt < 1 / 2) return q;
    if (tt < 2 / 3) return p + (q - p) * (2 / 3 - tt) * 6;
    return p;
  };
  const q = l < 0.5 ? l * (1 + s) : l + s - l * s;
  const p = 2 * l - q;
  const toHex = (x: number) => Math.round(x * 255).toString(16).padStart(2, "0");
  return `#${toHex(hue2rgb(p, q, h + 1 / 3))}${toHex(hue2rgb(p, q, h))}${toHex(hue2rgb(p, q, h - 1 / 3))}`;
}

const DEFAULT_HEATMAP_PALETTE = ["#F1F5F9", "#8FB0CE", "#224B70"];

// 全局统一色板暗色双射映射（与后端 chart_palette.py 一致），保证暗色缩略图与全屏预览明度一致。
const UNIFIED_EC_LIGHT_TO_DARK: Record<string, string> = {
  "#2b5b84": "#6ca4d6",
  "#2a8c82": "#5ac2b7",
  "#d16d52": "#e58e75",
  "#6b7a8c": "#7e8fa3",
  "#c89b3c": "#e2bc6b",
  "#9e5a78": "#ca8aa6",
  "#6e9060": "#98ba8a",
  "#4a8ba8": "#7cc0dc",
  "#8c7a6b": "#b5a495",
  "#94a3b3": "#5b697b",
  "#c84b52": "#e3747a",
};

const DARK_TEXT_LIFT: Record<string, string> = {
  "#18181b": "#e4e4e7",
  "#1a1d29": "#e4e4e7",
  "#27272a": "#e4e4e7",
  "#3f3f46": "#d4d4d8",
  "#52525b": "#b4b4be",
  "#606069": "#a1a1aa",
  "#6b7280": "#a1a1aa",
  "#71717a": "#a1a1aa",
};

function isInsideFillLabel(label: Record<string, unknown>, forceInside: boolean): boolean {
  if (forceInside) return true;
  const pos = typeof label.position === "string" ? label.position.trim().toLowerCase() : "";
  return (
    pos === "inner" ||
    pos === "inside" ||
    (pos.startsWith("inside") &&
      !pos.startsWith("insideend") &&
      !pos.startsWith("insidestart") &&
      !pos.startsWith("insidemiddle"))
  );
}

function mapDarkColorStr(value: string, liftDarkInk: boolean): string {
  const low = value.trim().toLowerCase();
  if (UNIFIED_EC_LIGHT_TO_DARK[low]) return UNIFIED_EC_LIGHT_TO_DARK[low];
  if (liftDarkInk && DARK_TEXT_LIFT[low]) return DARK_TEXT_LIFT[low];
  return value;
}

function mapUnifiedColorForDark(node: unknown, liftDarkInk = false, forceInsideLabels = false): unknown {
  if (typeof node === "string") {
    return mapDarkColorStr(node, liftDarkInk);
  }
  if (Array.isArray(node)) {
    return node.map((item) => mapUnifiedColorForDark(item, liftDarkInk, forceInsideLabels));
  }
  if (node && typeof node === "object") {
    const rec = node as Record<string, unknown>;
    const out: Record<string, unknown> = { ...rec };
    if ("color" in out) out.color = mapUnifiedColorForDark(out.color, liftDarkInk, forceInsideLabels);
    if ("textBorderColor" in out && typeof out.textBorderColor === "string" && liftDarkInk) {
      if (/^#fff(?:fff)?$/i.test(out.textBorderColor.trim())) {
        out.textBorderColor = "#141417";
      }
    }
    if ("label" in out && out.label && typeof out.label === "object") {
      const insideFill = isInsideFillLabel(out.label as Record<string, unknown>, forceInsideLabels);
      out.label = mapUnifiedColorForDark(out.label, !insideFill, forceInsideLabels);
    }
    if ("itemStyle" in out && out.itemStyle && typeof out.itemStyle === "object") {
      out.itemStyle = mapUnifiedColorForDark(out.itemStyle, false, forceInsideLabels);
    }
    if ("lineStyle" in out && out.lineStyle && typeof out.lineStyle === "object") {
      out.lineStyle = mapUnifiedColorForDark(out.lineStyle, false, forceInsideLabels);
    }
    if ("areaStyle" in out && out.areaStyle && typeof out.areaStyle === "object") {
      out.areaStyle = mapUnifiedColorForDark(out.areaStyle, false, forceInsideLabels);
    }
    if ("markLine" in out && out.markLine && typeof out.markLine === "object") {
      out.markLine = mapUnifiedColorForDark(out.markLine, true, false);
    }
    if ("markPoint" in out && out.markPoint && typeof out.markPoint === "object") {
      out.markPoint = mapUnifiedColorForDark(out.markPoint, true, false);
    }
    if ("data" in out && Array.isArray(out.data) && liftDarkInk) {
      out.data = out.data.map((item) => mapUnifiedColorForDark(item, true, forceInsideLabels));
    }
    if ("children" in out && Array.isArray(out.children)) {
      out.children = out.children.map((item) => mapUnifiedColorForDark(item, liftDarkInk, forceInsideLabels));
    }
    return out;
  }
  return node;
}

function escapeTooltipHtml(raw: string): string {
  return raw
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

function extractAxisCategories(axis: unknown, index = 0): string[] | null {
  const first = Array.isArray(axis) ? asRecord(axis[index]) ?? asRecord(axis[0]) : asRecord(axis);
  if (!first || !Array.isArray(first.data) || first.data.length === 0) return null;
  return first.data.map((item) => {
    if (typeof item === "string" || typeof item === "number") return String(item);
    const rec = asRecord(item);
    return rec && rec.value !== undefined ? String(rec.value) : "";
  });
}

function resolveHeatmapCategory(raw: unknown, categories: string[]): string {
  if (typeof raw === "number") {
    return Number.isInteger(raw) && categories[raw] !== undefined ? categories[raw] : String(raw);
  }
  return String(raw ?? "");
}

function buildHeatmapThumbFormatter(
  option: Record<string, unknown>,
): ((params: unknown) => string) | null {
  const seriesList = Array.isArray(option.series) ? option.series : [];
  const hmSeries = seriesList.find((s) => asRecord(s)?.type === "heatmap") as Record<string, unknown> | undefined;
  if (!hmSeries) return null;
  const fallbackSeriesName = typeof hmSeries.name === "string" ? hmSeries.name.trim() : "";

  if (hmSeries.coordinateSystem === "calendar") {
    return (params: unknown) => {
      const rec = asRecord(params);
      const val = Array.isArray(rec?.value) ? rec.value : asRecord(rec?.data)?.value;
      if (!Array.isArray(val) || val.length < 2) return "";
      const dateStr = escapeTooltipHtml(String(val[0] ?? ""));
      const num = typeof val[1] === "number" ? formatCompact(val[1]) : String(val[1] ?? "");
      const activeName =
        typeof rec?.seriesName === "string" && rec.seriesName.trim() ? rec.seriesName.trim() : fallbackSeriesName;
      const label = activeName ? `${escapeTooltipHtml(activeName)}: ` : "";
      const head = dateStr ? `<strong>${dateStr}</strong><br/>` : "";
      return `${head}${label}${escapeTooltipHtml(num)}`;
    };
  }

  if (hmSeries.coordinateSystem && hmSeries.coordinateSystem !== "cartesian2d") return null;

  const xIdx = typeof hmSeries.xAxisIndex === "number" && Number.isInteger(hmSeries.xAxisIndex) ? hmSeries.xAxisIndex : 0;
  const yIdx = typeof hmSeries.yAxisIndex === "number" && Number.isInteger(hmSeries.yAxisIndex) ? hmSeries.yAxisIndex : 0;
  const xCats = extractAxisCategories(option.xAxis, xIdx);
  const yCats = extractAxisCategories(option.yAxis, yIdx);
  if (!xCats || !yCats) return null;
  return (params: unknown) => {
    const rec = asRecord(params);
    const val = Array.isArray(rec?.value) ? rec.value : asRecord(rec?.data)?.value;
    if (!Array.isArray(val) || val.length < 3) return "";
    const xLabel = resolveHeatmapCategory(val[0], xCats);
    const yLabel = resolveHeatmapCategory(val[1], yCats);
    const rawMetric = val[2];
    const numStr = typeof rawMetric === "number" ? formatCompact(rawMetric) : String(rawMetric ?? "");
    const activeName =
      typeof rec?.seriesName === "string" && rec.seriesName.trim() ? rec.seriesName.trim() : fallbackSeriesName;
    const headText = escapeTooltipHtml([yLabel, xLabel].filter(Boolean).join(" · "));
    const head = headText ? `<strong>${headText}</strong><br/>` : "";
    const prefix = activeName ? `${escapeTooltipHtml(activeName)}: ` : "";
    return `${head}${prefix}${escapeTooltipHtml(numStr)}`;
  };
}

function hasSeriesType(option: Record<string, unknown>, type: string): boolean {
  const series = option.series;
  if (!Array.isArray(series)) return false;
  return series.some((item) => {
    const t = typeof item === "object" && item !== null ? (item as { type?: unknown }).type : undefined;
    return t === type;
  });
}

// 大数值在迷你卡里的紧凑格式（与全图 "x万" 口径一致）
function formatCompact(value: number): string {
  if (!Number.isFinite(value)) return "";
  if (Math.abs(value) >= 10000) return `${(value / 10000).toFixed(1)}万`;
  return String(Number(value.toFixed(2)));
}

// === 密度视图（≥2 万行散点聚合成的分档热力图）===
// 语义见 src/data_agent/density.py：颜色按 1-2-5 系列分档表达每格记录数，
// 浅/暗两套档位色板随产物一起带过来（顶层非标准键 densityBands）。
// 缩略图只做两件事：① 整组换成当前主题的档位色（同一颜色在两种主题下必须
// 代表同一档记录数）；② 去掉轴文字/分隔线/档位图例——209×131 里它们全压在
// 格子上，"一块小热力图"才是缩略图该有的样子。densityBands 缺失或损坏时
// readDensityBands 返回 null，整个函数退回普通图表行为。

// 档位 → visualMap piece：只用于 pieces 缺失/损坏时的兜底重建（后端 pieces
// 自带 min/max，这里按档位边界补，语义一致——档位边界都是整数记录数）。
function bandPiece(band: DensityBand): Record<string, unknown> {
  const piece: Record<string, unknown> = { color: band.color };
  if (band.label) piece.label = band.label;
  if (band.low !== null) piece.min = band.low;
  if (band.high !== null) piece.max = band.high;
  return piece;
}

// pieces 是密度格子的唯一色源（图例隐藏后仍负责着色）：整组换成当前主题的
// 档位色，min/max/label 等结构原样保留。优先按 label 匹配（顺序被后端调过也
// 能对上），退回下标；两处都拿不到就保留原色。
function swapPieceColors(pieces: unknown[], palette: DensityBand[]): unknown[] {
  const byLabel = new Map(palette.map((band) => [band.label, band.color]));
  return pieces.map((piece, index) => {
    const record = asRecord(piece);
    if (!record) return piece;
    const matched = typeof record.label === "string" ? byLabel.get(record.label) : undefined;
    return { ...record, color: matched ?? palette[index]?.color ?? record.color };
  });
}

function densityVisualMap(source: unknown, bands: DensityBands, isDark: boolean): unknown {
  const palette = pickBands(bands, isDark);
  if (source === undefined || source === null) {
    // 没有 visualMap：档位色板是密度的唯一色源，补一套隐藏的分档映射
    // （否则 ECharts 退回默认色板，深浅不再代表记录数）
    return palette ? { show: false, type: "piecewise", pieces: palette.map(bandPiece) } : source;
  }
  const isList = Array.isArray(source);
  const updated = (isList ? source : [source]).map((entry, index) => {
    const record = asRecord(entry);
    if (!record) return entry;
    // 档位图例（分档色块 + 滑条）在迷你卡里会盖住半个绘图区
    const copy: Record<string, unknown> = { ...record, show: false };
    if (index > 0 || !palette) return copy;
    const inRange = asRecord(copy.inRange);
    if (Array.isArray(copy.pieces)) {
      copy.pieces = swapPieceColors(copy.pieces, palette);
    } else if (inRange) {
      copy.inRange = { ...inRange, color: palette.map((band) => band.color) };
    } else {
      copy.type = "piecewise";
      copy.pieces = palette.map(bandPiece);
    }
    return copy;
  });
  return isList ? updated : updated[0];
}

// 密度图的轴只负责定位格子：轴名、刻度文字、轴线与分隔线在缩略图里都压在
// 格子上。分面 / 边缘分布会有多组轴（xAxis、yAxis 数组按 gridIndex 对应各自
// 的 grid），逐个按同一规则处理。
// splitArea 是类目轴交替底纹（普通热力图用它读行列），它在**零记录格**后面
// 画出来会冒充数据（密度图的空格必须是透明的，见 density.py），一并关掉。
function densityAxis(axis: unknown): unknown {
  if (!axis || typeof axis !== "object") return axis;
  const copy: Record<string, unknown> = { ...(axis as Record<string, unknown>) };
  copy.name = "";
  delete copy.nameTextStyle;
  for (const key of ["axisLabel", "axisLine", "axisTick", "splitLine", "splitArea"]) {
    copy[key] = { ...(asRecord(copy[key]) ?? {}), show: false };
  }
  return copy;
}

// 多 grids（边缘分布 / 分面）保留原始几何：series 用 gridIndex 引用各自的
// 网格，换成单个 grid 会让所有面板叠在第一个网格上。只把**数值型（px）**内边距
// 收小——图例与轴名已隐藏，大图里的那些留白在 209×131 卡里只会挤掉数据；
// 百分比写法是多面板的比例布局，原样保留。
const DENSITY_GRID_INSET = 8;
const DENSITY_GRID_TIGHT = { left: 4, right: 4, top: 4, bottom: 4, containLabel: false };

function densityGrids(grid: unknown): unknown {
  const adjust = (entry: unknown): unknown => {
    const record = asRecord(entry);
    if (!record) return { ...DENSITY_GRID_TIGHT };
    const copy: Record<string, unknown> = { ...record, containLabel: false };
    for (const key of ["left", "right", "top", "bottom"]) {
      const value = record[key];
      if (typeof value === "number" && Number.isFinite(value)) {
        copy[key] = Math.min(value, DENSITY_GRID_INSET);
      }
    }
    return copy;
  };
  if (Array.isArray(grid)) return grid.map(adjust);
  const record = asRecord(grid);
  return record ? adjust(record) : { ...DENSITY_GRID_TIGHT };
}

// 密度图的锚点注记（与 Plotly 侧删掉的 layout.annotations / layout.shapes 对位）。
//
// 实测产物（api_bigtest0001 的散点图_3.echarts.json）里它们**不是** markPoint/
// markLine，而是两种更隐蔽的形态：
//   ① 每个热力图系列恰有一个"对象型"数据项，带 itemStyle（#E15759 红框 + 阴影）
//      与 label（"最密 10,104 条" 红字白底框）。per-item 的 label 会盖过 series
//      级的 label.show=false，所以 209×131 里四个分面各顶一个红框文字，整张缩略图
//      被读成"红框"而不是密度图；
//   ② 每面板一条趋势线，是 silent（legendHoverLink:false、tooltip.show:false）的
//      line 系列——非交互，属锚点注记而非数据系列。
// markPoint/markLine/graphic 一并兜底清理（其他后端版本可能这么存）。
// 只对密度选项生效：普通图表（含 correlation_heatmap）的标注必须逐字不变。
function stripDensityOverlays(option: Record<string, unknown>): void {
  delete option.graphic;
  if (!Array.isArray(option.series)) return;
  const kept: unknown[] = [];
  // 抽掉趋势线会改变后续系列的下标，而 visualMap 是按**下标**绑定系列的
  // （实测产物：seriesIndex [0,3,6,9] 指四个热力图）。不重映射的话，后两个
  // 热力图会掉出档位色板、退回全局调色板（橙/红大色块）——比注记更糟。
  const indexMap = new Map<number, number>();
  option.series.forEach((item, index) => {
    const series = asRecord(item);
    let keptItem: unknown = item;
    if (series) {
      // 非交互的趋势线是锚点注记：整条系列不再进入迷你图
      if (series.type === "line" && (series.silent === true || series.legendHoverLink === false)) return;
      const copy: Record<string, unknown> = { ...series };
      delete copy.markPoint;
      delete copy.markLine;
      if (copy.type === "heatmap" && Array.isArray(copy.data)) {
        // 峰值格只留 value（数据本体）；红框与"最密 N 条"文字去掉
        copy.data = copy.data.map((cell) => {
          const record = asRecord(cell);
          if (!record) return cell;
          const trimmed: Record<string, unknown> = { ...record };
          delete trimmed.label;
          delete trimmed.itemStyle;
          return trimmed;
        });
      }
      keptItem = copy;
    }
    indexMap.set(index, kept.length);
    kept.push(keptItem);
  });
  option.series = kept;
  option.visualMap = remapVisualMapSeries(option.visualMap, indexMap);
}

// 按系列重映射后的下标改写 visualMap.seriesIndex（数组或单值；被删掉的系列
// 不再保留引用）。其余字段（piecewise 的 pieces / dimension / selectedMode…）
// 原样保留——pieces 是格子颜色的唯一来源。返回改写后的结构（不就地改写入参）。
function remapVisualMapSeries(visualMap: unknown, indexMap: Map<number, number>): unknown {
  const remap = (value: unknown): number | undefined =>
    typeof value === "number" && Number.isFinite(value) ? indexMap.get(value) : undefined;
  const rewrite = (entry: unknown): unknown => {
    const record = asRecord(entry);
    if (!record || record.seriesIndex === undefined) return entry;
    const copy: Record<string, unknown> = { ...record };
    if (Array.isArray(copy.seriesIndex)) {
      copy.seriesIndex = copy.seriesIndex.map(remap).filter((value) => value !== undefined);
    } else {
      const mapped = remap(copy.seriesIndex);
      if (mapped === undefined) delete copy.seriesIndex;
      else copy.seriesIndex = mapped;
    }
    return copy;
  };
  if (Array.isArray(visualMap)) return visualMap.map(rewrite);
  return visualMap === undefined ? visualMap : rewrite(visualMap);
}

// 大图 option 直接塞进 140px 迷你会让图例/标题/坐标轴挤压重叠、文字
// 错乱。渲染迷你图前精简：删标题/图例/交互组件/轴标题，放大绘图区，
// 坐标文字用默认深色（画布是浅色底，无论原图深浅主题都可读）。
// 数据系列（柱条/箱线/散点）与关键标注（markPoint 等）全部保留；
// 但保留最小 tooltip（剥离 formatter 后走默认样式），卡片悬停即可
// 读数——与 Plotly 交互迷你图体验一致。
function simplifyForThumb(
  option: Record<string, unknown>,
  isDark: boolean,
  getHostRect?: () => DOMRect | undefined,
): Record<string, unknown> {
  const output: Record<string, unknown> = { ...option };
  // 迷你图不需要的顶层组件；显式关闭动画（delete 会退回 ECharts 默认 animation: true），
  // 避免卡片滚入视口时出现近 1 秒空白或半绘制过渡帧。
  delete output.title;
  delete output.legend;
  delete output.toolbox;
  delete output.dataZoom;
  delete output.backgroundColor;
  output.animation = false;

  // 文字/轴线/网格与 tokens.css 纯黑白灰精密体系对齐：
  // 浅色画布 #ffffff、深色画布 #141417，彻底去除米黄与蓝灰。
  const textColor = isDark ? "#d4d4d8" : "#3f3f46";
  const axisColor = isDark ? "#3f3f46" : "#d4d4d8";
  const gridColor = isDark ? "#27272c" : "#eceef1";

  // 密度视图（大数据散点）走独立分支：档位色板、轴与 grids 的处理都与普通
  // 图表不同，且必须是"整组换色"而不是按亮度提亮（见上方 density 区块）。
  const densityBands = readDensityBands(output);
  const density = densityBands !== null;

  const buildSideWingTooltip = (
    trigger: "axis" | "item",
    formatter?: (params: unknown) => string,
  ): Record<string, unknown> => {
    const THUMB_TOOLTIP_FIXED_WING = 200;
    const THUMB_TOOLTIP_GAP = 10;
    const THUMB_TOOLTIP_MARGIN = 8;
    const THUMB_TOOLTIP_VERTICAL_BUDGET = 140;
    const thumbTooltipPosition = (
      _point: [number, number],
      _params: unknown,
      _dom: HTMLElement,
      _rect: unknown,
      size: { contentSize: [number, number]; viewSize: [number, number] },
    ): [number, number] => {
      // 零抖动侧翼停靠：
      // 1. 按静态容器位置与固定最坏翼宽（max(tipW, 200) + gap + margin）锁定停靠侧，绝不随动态 tipW 翻边；
      // 2. 纵坐标稳定居中于画布并严格约束在视口上下边界内，不跟随指针跳动也不裁切；
      // 3. 窄屏两侧均不足以停靠时优先零遮挡置于画布上方或下方，兜底水平 clamp 在视口内。
      const [tipW, tipH] = size.contentSize;
      const [viewW, viewH] = size.viewSize;
      const rawY = Math.max(0, Math.min(Math.round((viewH - tipH) / 2), viewH - tipH));
      const hostRect = getHostRect?.();
      if (!hostRect) return [viewW + THUMB_TOOLTIP_GAP, rawY];

      const minViewportY = THUMB_TOOLTIP_MARGIN - hostRect.top;
      const maxViewportY = window.innerHeight - hostRect.top - tipH - THUMB_TOOLTIP_MARGIN;
      const y = maxViewportY >= minViewportY
        ? Math.max(minViewportY, Math.min(rawY, maxViewportY))
        : rawY;

      const wingBudget = Math.max(tipW, THUMB_TOOLTIP_FIXED_WING) + THUMB_TOOLTIP_GAP + THUMB_TOOLTIP_MARGIN;
      const spaceRight = window.innerWidth - hostRect.right;
      const spaceLeft = hostRect.left;
      if (spaceRight >= wingBudget) {
        return [viewW + THUMB_TOOLTIP_GAP, y];
      }
      if (spaceLeft >= wingBudget) {
        return [-tipW - THUMB_TOOLTIP_GAP, y];
      }

      const centeredX = Math.max(
        THUMB_TOOLTIP_MARGIN - hostRect.left,
        Math.min(
          Math.round((viewW - tipW) / 2),
          window.innerWidth - hostRect.left - tipW - THUMB_TOOLTIP_MARGIN,
        ),
      );
      const spaceTop = hostRect.top;
      const spaceBottom = window.innerHeight - hostRect.bottom;
      const minVerticalNeeded = tipH + THUMB_TOOLTIP_GAP + THUMB_TOOLTIP_MARGIN;
      const verticalBudget = Math.max(minVerticalNeeded, THUMB_TOOLTIP_VERTICAL_BUDGET);
      if (spaceTop >= verticalBudget) {
        return [centeredX, -tipH - THUMB_TOOLTIP_GAP];
      }
      if (spaceBottom >= verticalBudget) {
        return [centeredX, viewH + THUMB_TOOLTIP_GAP];
      }
      if (spaceTop >= minVerticalNeeded) {
        return [centeredX, -tipH - THUMB_TOOLTIP_GAP];
      }
      if (spaceBottom >= minVerticalNeeded) {
        return [centeredX, viewH + THUMB_TOOLTIP_GAP];
      }
      return [centeredX, y];
    };
    const cfg: Record<string, unknown> = {
      trigger,
      appendToBody: true,
      confine: false,
      transitionDuration: 0,
      position: thumbTooltipPosition,
      padding: [4, 7],
      backgroundColor: isDark ? "#18181c" : "#ffffff",
      borderColor: isDark ? "#27272c" : "#e4e4e7",
      borderWidth: 1,
      textStyle: { color: isDark ? "#f7f7f8" : "#18181b", fontSize: 11 },
      extraCssText:
        "max-width:200px;white-space:normal;overflow-wrap:anywhere;word-break:break-word;box-sizing:border-box;border-radius:6px;box-shadow:0 4px 12px rgba(0,0,0,0.14);line-height:1.38;pointer-events:none;transition:none !important;",
    };
    if (formatter) cfg.formatter = formatter;
    return cfg;
  };

  // 热力图：color 映射完全来自 visualMap，直接删除会让所有格子
  // 退化成同一个色块（global 色板第一色）。保留精简 visualMap
  // （隐藏滑条、只留 inRange），暗色画布下把深色端提亮保证对比度。
  // 标准矩阵/日历热力图用纯前端安全 formatter 合成悬停读数；
  // 密度图与缺少类目轴的裸热力图则隐藏 tooltip（避免原始数组 [x,y,v]）。
  if (density) {
    // 密度图分箱索引无可读类目名，悬停留给完整交互图
    delete output.tooltip;
    // 峰值红框/"最密 N 条"、分面趋势线与 graphic 注记在迷你卡里盖过密度本身
    stripDensityOverlays(output);
    output.visualMap = densityVisualMap(output.visualMap, densityBands, isDark);
  } else if (hasSeriesType(output, "heatmap")) {
    const hmFormatter = buildHeatmapThumbFormatter(output);
    if (hmFormatter) {
      output.tooltip = buildSideWingTooltip("item", hmFormatter);
    } else {
      delete output.tooltip;
    }
    const sourceVm = (output.visualMap ?? {}) as Record<string, unknown>;
    const sourceColors = (
      ((sourceVm.inRange as Record<string, unknown> | undefined)?.color as string[] | undefined) ?? DEFAULT_HEATMAP_PALETTE
    );
    const mappedColors = isDark ? adaptHeatmapColorsForDark(sourceColors) : sourceColors;
    output.visualMap = {
      min: sourceVm.min,
      max: sourceVm.max,
      show: false,
      inRange: { color: mappedColors },
    };
  } else {
    const trigger =
      output.tooltip &&
      typeof output.tooltip === "object" &&
      (output.tooltip as { trigger?: unknown }).trigger === "axis"
        ? "axis"
        : "item";
    output.tooltip = buildSideWingTooltip(trigger);
  }

  const firstXAxis = Array.isArray(output.xAxis) ? asRecord(output.xAxis[0]) : asRecord(output.xAxis);
  const firstYAxis = Array.isArray(output.yAxis) ? asRecord(output.yAxis[0]) : asRecord(output.yAxis);
  const isHorizontalBarLayout = firstXAxis?.type === "value" && firstYAxis?.type === "category";

  const ax = (axis: unknown, isXAxis: boolean): unknown => {
    if (!axis || typeof axis !== "object") return axis;
    const a: Record<string, unknown> = { ...(axis as Record<string, unknown>) };
    delete a.name;
    // 默认值放在展开之后：全宽 210px 缩略图使用清晰 9px 刻度、hideOverlap 与主题色，
    // 并将强制全量绘制的 interval: 0 改为 "auto" 以消除密集类目 X 轴重叠。
    const rawLabel = asRecord(a.axisLabel) ?? {};
    const label: Record<string, unknown> = {
      ...rawLabel,
      fontSize: 9,
      margin: 4,
      hideOverlap: true,
      color: textColor,
    };
    if (label.interval === 0 || label.interval === "0") {
      label.interval = "auto";
    }
    if (isXAxis) {
      // 密集类目（>8 项）在缩略卡内强制旋转会绕过 hideOverlap 导致斜字挤成一团，归零水平让 auto 稀疏排布
      if (Array.isArray(a.data) && a.data.length > 8 && typeof label.rotate === "number" && label.rotate !== 0) {
        label.rotate = 0;
      }
      // 无留白或密集（>8 项）水平类目 X 轴首尾刻度贴齐左右边界，避免长时间戳首刻度向左探出与 Y 轴 0 叠字、末刻度向右裁切
      const isDenseHorizontal =
        Array.isArray(a.data) && a.data.length > 8 && (!label.rotate || label.rotate === 0);
      if (a.boundaryGap === false || isDenseHorizontal) {
        label.alignMinLabel = "left";
        label.alignMaxLabel = "right";
      }
    }
    a.axisLabel = label;
    const rawAxisLine = asRecord(a.axisLine);
    if (!rawAxisLine) {
      a.axisLine = { lineStyle: { color: axisColor } };
    } else if (rawAxisLine.show !== false) {
      a.axisLine = {
        ...rawAxisLine,
        lineStyle: { ...(asRecord(rawAxisLine.lineStyle) ?? {}), color: axisColor },
      };
    }
    const rawSplitLine = asRecord(a.splitLine);
    if (rawSplitLine && rawSplitLine.show !== false) {
      a.splitLine = {
        ...rawSplitLine,
        lineStyle: { ...(asRecord(rawSplitLine.lineStyle) ?? {}), color: gridColor },
      };
    }
    return a;
  };
  // 密度图没有可读的轴（分箱坐标在 209×131 里读不出数值），轴名/刻度/分隔线
  // 一律去掉，只留格子的颜色分布
  const mapXAxis = (axis: unknown) => (density ? densityAxis(axis) : ax(axis, true));
  const mapYAxis = (axis: unknown) => (density ? densityAxis(axis) : ax(axis, false));
  if (Array.isArray(output.xAxis)) output.xAxis = output.xAxis.map(mapXAxis);
  else if (output.xAxis) output.xAxis = mapXAxis(output.xAxis);
  if (Array.isArray(output.yAxis)) output.yAxis = output.yAxis.map(mapYAxis);
  else if (output.yAxis) output.yAxis = mapYAxis(output.yAxis);

  // 3D 轴（xAxis3D 等）：echarts-gl 缺省会把 undefined name 回填成 "X"/"Y"/"Z"，
  // 且透视投影下三条 3D 轴的刻度数字在缩略图里必然在角落撞车叠字（如 205/0、0..7 糊成一片）。
  // 与 Plotly 3D 缩略图保持一致：隐掉轴名、刻度文字与刻度线，仅保留随主题着色的干净 3D 空间网格；
  // 悬停仍通过侧翼提示卡读取精确三维坐标。
  const grid3dSplitColor = isDark ? "#27272c" : "#e4e4e7";
  const ax3d = (axis: unknown): unknown => {
    const record = asRecord(axis);
    if (!record) return axis;
    const a: Record<string, unknown> = { ...record };
    a.name = "";
    delete a.nameGap;
    a.axisLabel = {
      ...(asRecord(a.axisLabel) ?? {}),
      show: false,
    };
    a.axisTick = {
      ...(asRecord(a.axisTick) ?? {}),
      show: false,
    };
    a.axisLine = { lineStyle: { color: axisColor, width: 1 } };
    a.splitLine = { show: true, lineStyle: { color: grid3dSplitColor, width: 0.7 } };
    return a;
  };
  for (const key of ["xAxis3D", "yAxis3D", "zAxis3D"]) {
    const axis = output[key];
    if (Array.isArray(axis)) output[key] = axis.map(ax3d);
    else if (axis && typeof axis === "object") output[key] = ax3d(axis);
  }

  // 3D 容器（grid3D，对象或数组）：全图常带 top: 68 给标题/图例让位，
  // 落进缩略图会吃掉一半以上高度导致 3D 立方体被截断在底边。
  // 清零四边留白、同步暗/浅色网格线（修复 echarts-gl 暗色下默认刺眼白框）、
  // 隐藏碰撞刻度/轴指针、聚焦 [0,0,0]、适度拉近视距并关闭自动旋转。
  const normalizeGrid3D = (entry: unknown): unknown => {
    const record = asRecord(entry);
    if (!record) return entry;
    const copy: Record<string, unknown> = { ...record };
    copy.top = 0;
    copy.bottom = 0;
    copy.left = 0;
    copy.right = 0;
    delete copy.width;
    delete copy.height;

    const rawW = typeof copy.boxWidth === "number" && Number.isFinite(copy.boxWidth) ? copy.boxWidth : 100;
    const rawD = typeof copy.boxDepth === "number" && Number.isFinite(copy.boxDepth) ? copy.boxDepth : 100;
    const rawH = typeof copy.boxHeight === "number" && Number.isFinite(copy.boxHeight) ? copy.boxHeight : 100;
    const scale = Math.min(1, 112 / Math.max(rawW, rawD), 76 / rawH);
    if (scale < 1) {
      copy.boxWidth = Math.round(rawW * scale);
      copy.boxDepth = Math.round(rawD * scale);
      copy.boxHeight = Math.round(rawH * scale);
    }

    const vc = asRecord(copy.viewControl) ?? {};
    const rawDist = typeof vc.distance === "number" && Number.isFinite(vc.distance) ? vc.distance : undefined;
    const distance = rawDist === undefined ? 172 : rawDist > 180 ? 172 : rawDist;
    copy.viewControl = {
      ...vc,
      center: [0, 0, 0],
      distance,
      autoRotate: false,
    };
    copy.axisLine = { lineStyle: { color: axisColor, width: 1 } };
    copy.splitLine = { show: true, lineStyle: { color: grid3dSplitColor, width: 0.7 } };
    copy.axisTick = { show: false };
    copy.axisLabel = { show: false };
    copy.axisPointer = { show: false };
    return copy;
  };
  if (Array.isArray(output.grid3D)) output.grid3D = output.grid3D.map(normalizeGrid3D);
  else if (output.grid3D && typeof output.grid3D === "object") output.grid3D = normalizeGrid3D(output.grid3D);

  // 单雷达坐标系居中收紧（多雷达子图保留原有坐标布局），适配全宽 210px 缩略画布
  const normalizeRadar = (entry: unknown): unknown => {
    const record = asRecord(entry);
    if (!record) return entry;
    const existingAxisName = asRecord(record.axisName) ?? asRecord(record.name) ?? {};
    const copy: Record<string, unknown> = {
      ...record,
      center: ["50%", "52%"],
      radius: "62%",
      nameGap: 5,
      axisName: { ...existingAxisName, fontSize: 9, color: textColor },
    };
    delete copy.name;
    return copy;
  };
  if (Array.isArray(output.radar)) {
    if (output.radar.length === 1) output.radar = [normalizeRadar(output.radar[0])];
  } else if (output.radar && typeof output.radar === "object") {
    output.radar = normalizeRadar(output.radar);
  }

  // 日历坐标系（Calendar Heatmap）：收紧边距、隐藏月/日/年文字并同步暗色网格描边
  const normalizeCalendar = (entry: unknown): unknown => {
    const record = asRecord(entry);
    if (!record) return entry;
    const itemStyle = asRecord(record.itemStyle) ?? {};
    return {
      ...record,
      top: 10,
      bottom: 10,
      left: 8,
      right: 8,
      cellSize: ["auto", "auto"],
      yearLabel: { show: false },
      monthLabel: { show: false },
      dayLabel: { show: false },
      itemStyle: {
        ...itemStyle,
        borderColor: isDark ? "#141417" : "#ffffff",
        borderWidth: 0.8,
        color: isDark ? "#1b1b20" : "#ffffff",
      },
      splitLine: { show: true, lineStyle: { color: isDark ? "#27272c" : "#e4e4e7", width: 0.8 } },
    };
  };
  if (Array.isArray(output.calendar)) output.calendar = output.calendar.map(normalizeCalendar);
  else if (output.calendar && typeof output.calendar === "object") output.calendar = normalizeCalendar(output.calendar);

  // 平行坐标系（Parallel）：收紧四周边距、彻底隐藏刻度数字与顶名防裁切，保留完整悬停交互
  if (output.parallel || Array.isArray(output.parallelAxis)) {
    const par = asRecord(output.parallel) ?? {};
    const hiddenLabel = { show: false, formatter: "", fontSize: 0, color: "rgba(0,0,0,0)" };
    output.parallel = {
      ...par,
      left: 10,
      right: 10,
      top: 8,
      bottom: 8,
      parallelAxisDefault: {
        ...(asRecord(par.parallelAxisDefault) ?? {}),
        name: "",
        axisLine: { lineStyle: { color: axisColor, width: 1 } },
        axisTick: { show: false },
        axisLabel: hiddenLabel,
      },
    };
    if (Array.isArray(output.parallelAxis)) {
      output.parallelAxis = output.parallelAxis.map((axis) => {
        const rec = asRecord(axis);
        if (!rec) return axis;
        return {
          ...rec,
          name: "",
          axisLine: { lineStyle: { color: axisColor, width: 1 } },
          axisTick: { show: false },
          axisLabel: hiddenLabel,
        };
      });
    }
  }

  // 全局文字统一主题色，画布上才可读；暗色模式同步将全局统一色板提亮至高可读暗色映射
  if (!output.textStyle) output.textStyle = { color: textColor };
  if (isDark && !density && !hasSeriesType(output, "heatmap")) {
    if (Array.isArray(output.color)) {
      output.color = output.color.map((c) =>
        typeof c === "string" ? (UNIFIED_EC_LIGHT_TO_DARK[c.trim().toLowerCase()] ?? c) : c,
      );
    }
    if (Array.isArray(output.series)) {
      output.series = output.series.map((entry) => {
        const rec = asRecord(entry);
        if (!rec) return entry;
        const forceInsideLabels = rec.type === "treemap" || rec.type === "sunburst";
        const copy = mapUnifiedColorForDark(rec, false, forceInsideLabels) as Record<string, unknown>;
        if (Array.isArray(rec.data)) {
          copy.data = rec.data.map((item) =>
            item && typeof item === "object" && !Array.isArray(item)
              ? mapUnifiedColorForDark(item, false, forceInsideLabels)
              : item,
          );
        }
        return copy;
      });
    }
  }

  // 峰谷大头针（42px）在 131px 高卡片里过大且顶部被裁：缩小并预先把
  // formatter 换成格式化好的静态文本（函数字符串剥离后默认会显示
  // 裸值 148062，"效果粗糙"）。markLine 均值同理。
  // 同时对非 2D-grid 系列（treemap/sunburst/funnel/sankey/单 pie）收紧边距与居中。
  let gridTop = 14;
  if (Array.isArray(output.series)) {
    const pieCount = output.series.filter((item) => asRecord(item)?.type === "pie").length;
    const gaugeCount = output.series.filter((item) => asRecord(item)?.type === "gauge").length;
    for (const item of output.series) {
      if (!item || typeof item !== "object") continue;
      const s = item as Record<string, unknown>;
      const type = typeof s.type === "string" ? s.type : "";

      if (type === "scatter3D" || type === "scatterGL") {
        // 3D/GL 密集散点按比例缩细点径并适度降低不透明度，在 210px 满幅画布上保留清晰三维簇群
        if (typeof s.symbolSize === "number" && Number.isFinite(s.symbolSize)) {
          s.symbolSize = Math.max(2.2, Math.min(3.2, Number((s.symbolSize * 0.55).toFixed(2))));
        } else if (s.symbolSize === undefined) {
          s.symbolSize = 2.6;
        }
        const itemStyle = asRecord(s.itemStyle);
        if (itemStyle && typeof itemStyle.opacity === "number" && itemStyle.opacity > 0.74) {
          s.itemStyle = { ...itemStyle, opacity: 0.74 };
        }
      } else if (type === "scatter" || type === "effectScatter") {
        // 2D 散点按统一微缩比例（0.6x，限制 3–8px），避免大点在缩略图中糊成一团
        const clampScatterSize = (n: number) => Math.max(3, Math.min(8, Number((n * 0.6).toFixed(2))));
        if (typeof s.symbolSize === "number" && Number.isFinite(s.symbolSize)) {
          s.symbolSize = clampScatterSize(s.symbolSize);
        } else if (Array.isArray(s.symbolSize)) {
          s.symbolSize = s.symbolSize.map((v) =>
            typeof v === "number" && Number.isFinite(v) ? clampScatterSize(v) : v,
          );
        } else if (s.symbolSize === undefined) {
          s.symbolSize = 6;
        }
      } else if (type === "line") {
        // 折线图收细节点半径（<=4）与线宽（<=2.0），并隐藏缩略卡内易在顶边裁切的逐点数值标签（如帕累托 100%）
        if (typeof s.symbolSize === "number" && Number.isFinite(s.symbolSize)) {
          s.symbolSize = Math.min(s.symbolSize, 4);
        } else if (s.symbolSize === undefined && s.showSymbol !== false) {
          s.symbolSize = 4;
        }
        const lineStyle = asRecord(s.lineStyle);
        if (lineStyle && typeof lineStyle.width === "number" && lineStyle.width > 2.0) {
          s.lineStyle = { ...lineStyle, width: 2.0 };
        }
        if (s.label && typeof s.label === "object") {
          s.label = { ...(s.label as Record<string, unknown>), show: false };
        }
        if (Array.isArray(s.data)) {
          s.data = s.data.map((entry) => {
            const rec = asRecord(entry);
            if (!rec || !("label" in rec)) return entry;
            const copy = { ...rec };
            delete copy.label;
            return copy;
          });
        }
      } else if (type === "bar" && isHorizontalBarLayout) {
        // 横向条形图右侧长标签（如 "$31.8k (-7.0%)"）在缩略卡内极易超出右边界裁切；
        // 隐藏条形旁注，保留完整悬停读数与全屏标签。
        if (s.label && typeof s.label === "object") {
          s.label = { ...(s.label as Record<string, unknown>), show: false };
        }
        if (Array.isArray(s.data)) {
          s.data = s.data.map((entry) => {
            const rec = asRecord(entry);
            if (!rec || !("label" in rec)) return entry;
            const copy = { ...rec };
            delete copy.label;
            return copy;
          });
        }
      } else if (type === "heatmap") {
        // 1. 抑制热力图悬停阴影外溢（shadowBlur: 0），防止悬停边缘单元格时在矩阵外凸出黑块；
        // 2. 暗色模式下将白色/浅灰单元格描边重映射为 #141417，避免在曜石画布上拉出刺眼白网格。
        const emphasis = asRecord(s.emphasis) ?? {};
        const empItemStyle = asRecord(emphasis.itemStyle) ?? {};
        const nextEmpItemStyle: Record<string, unknown> = {
          ...empItemStyle,
          shadowBlur: 0,
          shadowColor: "transparent",
        };
        if (isDark && isVeryDarkColor(nextEmpItemStyle.borderColor)) {
          nextEmpItemStyle.borderColor = "#e4e4e7";
        }
        s.emphasis = {
          ...emphasis,
          itemStyle: nextEmpItemStyle,
        };
        const itemStyle = asRecord(s.itemStyle);
        if (isDark && itemStyle && isLightBorderColor(itemStyle.borderColor)) {
          s.itemStyle = { ...itemStyle, borderColor: "#141417" };
        }
      } else if (type === "treemap") {
        s.top = 4;
        s.bottom = 4;
        s.left = 4;
        s.right = 4;
        s.roam = false;
        s.breadcrumb = { show: false };
        s.upperLabel = { show: false };
        const label = asRecord(s.label);
        if (label && label.show !== false) {
          // 全宽 210px 缩略画布保留简洁类目名，并通过 labelLayout 自动隐藏窄小碎块文字
          s.label = {
            ...label,
            show: true,
            fontSize: 9,
            overflow: "truncate",
            formatter: "{b}",
          };
          s.labelLayout = (params: { rect?: { width: number; height: number } }) =>
            params.rect && (params.rect.width < 46 || params.rect.height < 22)
              ? { fontSize: 0 }
              : { hideOverlap: true };
        }
        const borderCol = isDark ? "#141417" : "#ffffff";
        const itemStyle = asRecord(s.itemStyle) ?? {};
        s.itemStyle = {
          ...itemStyle,
          borderColor: borderCol,
          borderWidth: 1,
          gapWidth: 1,
        };
        // levels[].itemStyle.borderColor/strokeColor 优先级高于顶层 itemStyle，暗色下必须同步覆写，
        // 避免 treemap 底层残留刺眼的纯白边框盒。
        if (Array.isArray(s.levels)) {
          s.levels = s.levels.map((lvl) => {
            const rec = asRecord(lvl);
            if (!rec) return lvl;
            const lvlStyle = asRecord(rec.itemStyle);
            if (!lvlStyle) return rec;
            const nextStyle: Record<string, unknown> = {
              ...lvlStyle,
              borderColor: borderCol,
            };
            if (typeof lvlStyle.strokeColor === "string") {
              nextStyle.strokeColor = borderCol;
            }
            return { ...rec, itemStyle: nextStyle };
          });
        }
      } else if (type === "funnel") {
        s.top = 8;
        s.bottom = 8;
        s.left = 14;
        s.right = 14;
        const label = asRecord(s.label);
        if (!label || label.show !== false) {
          s.label = { ...(label ?? {}), fontSize: 9, color: textColor };
        }
      } else if (type === "sankey") {
        s.top = 6;
        s.bottom = 6;
        s.left = 8;
        s.right = 8;
        // 缩略卡内隐藏桑基节点文字，避免右侧节点被裁切成单字/数字；悬停与全图仍可读完整标签
        s.label = { ...(asRecord(s.label) ?? {}), show: false, fontSize: 8, color: textColor };
      } else if (type === "gauge") {
        const isMulti = gaugeCount > 1;
        if (isMulti && typeof s.radius === "string" && parseFloat(s.radius) > 36) {
          s.radius = "34%";
        }
        const title = asRecord(s.title) ?? {};
        s.title = {
          ...title,
          fontSize: isMulti ? 8 : 9,
          offsetCenter: isMulti ? [0, "96%"] : [0, "74%"],
          color: textColor,
        };
        const detail = asRecord(s.detail) ?? {};
        const nextDetail: Record<string, unknown> = {
          ...detail,
          fontSize: isMulti ? 10 : 12,
          offsetCenter: isMulti ? [0, "4%"] : [0, "18%"],
        };
        // 多表盘缩略卡内剥离富文本次行副标题（如 "{val|54%}\n{sub|较对照组 +35.2pp}"），
        // 仅保留居中核心 KPI 数字，彻底避免次行文字压在仪表盘底部圆弧上。
        if (isMulti && typeof detail.formatter === "string" && detail.formatter.includes("\n")) {
          nextDetail.formatter = detail.formatter.split("\n")[0];
        }
        s.detail = nextDetail;
        s.axisLabel = { show: false };
        s.axisTick = { show: false };
        s.splitLine = { show: false };
        const axisLine = asRecord(s.axisLine) ?? {};
        const lineStyle = asRecord(axisLine.lineStyle) ?? {};
        s.axisLine = {
          ...axisLine,
          lineStyle: {
            ...lineStyle,
            width: Math.min(typeof lineStyle.width === "number" ? lineStyle.width : 8, isMulti ? 4.5 : 6),
            color: [[1, isDark ? "#27272c" : "#eceef1"]],
          },
        };
        const progress = asRecord(s.progress);
        if (progress) {
          s.progress = {
            ...progress,
            width: Math.min(typeof progress.width === "number" ? progress.width : 8, isMulti ? 4.5 : 6),
          };
        }
      } else if (type === "sunburst") {
        s.center = ["50%", "50%"];
        s.radius = ["12%", "88%"];
        s.label = { ...(asRecord(s.label) ?? {}), show: false };
      } else if (type === "pie" && pieCount === 1) {
        const origCenter = Array.isArray(s.center) ? [...s.center] : undefined;
        s.center = ["50%", "50%"];
        const hasInner =
          Array.isArray(s.radius) &&
          s.radius.length >= 2 &&
          !(typeof s.radius[0] === "number"
            ? s.radius[0] === 0
            : typeof s.radius[0] === "string" && parseFloat(s.radius[0]) === 0);
        s.radius = hasInner ? ["48%", "82%"] : "80%";
        // 环形图若使用居中 KPI 标签则保留紧凑样式；外部引线标签在缩略图中隐藏防截断
        const pieLabel = asRecord(s.label);
        if (hasInner && pieLabel?.position === "center" && pieLabel.show !== false) {
          s.label = { ...pieLabel, fontSize: 11, color: textColor };
        } else {
          s.label = { show: false };
        }
        s.labelLine = { show: false };
        const itemStyle = asRecord(s.itemStyle);
        if (isDark && itemStyle && typeof itemStyle.borderColor === "string" && /^#fff(?:fff)?$/i.test(itemStyle.borderColor.trim())) {
          s.itemStyle = { ...itemStyle, borderColor: "#141417" };
        }
        // 若环形图通过 graphic 在环心绘制 KPI 文本，同步居中到 ["50%", "50%"] 避免偏移
        if (hasInner && output.graphic && origCenter) {
          const recenterGraphic = (entry: unknown): unknown => {
            const rec = asRecord(entry);
            if (!rec) return entry;
            if (rec.left === origCenter[0] || rec.left === "center") {
              return { ...rec, left: "center", top: "middle" };
            }
            return rec;
          };
          output.graphic = Array.isArray(output.graphic)
            ? output.graphic.map(recenterGraphic)
            : recenterGraphic(output.graphic);
        }
      }

      const data = Array.isArray(s.data) ? s.data : [];
      const nums: number[] = [];
      for (const v of data) {
        let rawVal: unknown = v;
        if (v && typeof v === "object" && !Array.isArray(v) && "value" in (v as Record<string, unknown>)) {
          rawVal = (v as Record<string, unknown>).value;
        }
        const n = typeof rawVal === "number" ? rawVal : Array.isArray(rawVal) ? rawVal[rawVal.length - 1] : NaN;
        if (Number.isFinite(n)) nums.push(n as number);
      }

      // 无论数据项是裸数还是对象型（bar/boxplot），缩略卡一律隐藏 markLine 文字，防止在顶边/右边被裁切
      const markLine = s.markLine as Record<string, unknown> | undefined;
      if (markLine && typeof markLine === "object" && Array.isArray(markLine.data)) {
        const avg = nums.length > 0 ? nums.reduce((a, b) => a + b, 0) / nums.length : NaN;
        markLine.label = { ...(asRecord(markLine.label) ?? {}), show: false };
        for (const mlItem of markLine.data) {
          if (mlItem && typeof mlItem === "object") {
            const it = mlItem as Record<string, unknown>;
            if (it.type === "average" && Number.isFinite(avg)) {
              it.label = { ...((it.label as Record<string, unknown> | undefined) ?? {}), show: false, formatter: `均值 ${formatCompact(avg)}` };
            } else if (it.label && typeof it.label === "object") {
              it.label = { ...(it.label as Record<string, unknown>), show: false };
            }
          }
        }
      }

      if (nums.length === 0) continue;
      const markPoint = s.markPoint as Record<string, unknown> | undefined;
      if (markPoint && typeof markPoint === "object") {
        // 仅缩小超大 pin 大头针（<=20），绝不把本就很精致的小圆点/菱形（如 8px）反向撑大成 20px 巨球！
        const mpSym = typeof markPoint.symbol === "string" ? markPoint.symbol : "pin";
        const rawMpSize =
          typeof markPoint.symbolSize === "number" && Number.isFinite(markPoint.symbolSize)
            ? markPoint.symbolSize
            : 20;
        const isCompactMarker = ["circle", "diamond", "rect", "roundRect", "triangle"].includes(mpSym);
        markPoint.symbolSize = isCompactMarker ? Math.min(rawMpSize, 6) : Math.min(rawMpSize, 20);
        if (markPoint.label && typeof markPoint.label === "object") {
          const mpLbl = markPoint.label as Record<string, unknown>;
          markPoint.label = {
            ...mpLbl,
            fontSize: Math.min(typeof mpLbl.fontSize === "number" ? mpLbl.fontSize : 9, 9),
            distance: Math.min(typeof mpLbl.distance === "number" ? mpLbl.distance : 4, 4),
          };
        }
        if (Array.isArray(markPoint.data)) {
          for (const mpItem of markPoint.data) {
            if (!mpItem || typeof mpItem !== "object") continue;
            const it = mpItem as Record<string, unknown>;
            const val = it.type === "max" ? Math.max(...nums) : it.type === "min" ? Math.min(...nums) : undefined;
            if (val !== undefined) {
              it.label = { ...((it.label as Record<string, unknown> | undefined) ?? {}), formatter: formatCompact(val as number) };
            }
          }
        }
        gridTop = Math.max(gridTop, 24);
      }
    }
  }

  // 绘图区占满容器：留少量边距 + 容纳轴标签（顶部多留一点，
  // 避免柱状图/折线图顶部网格线贴边被卡片裁切）。
  // 密度图例外：多 grids 的几何由后端按面板比例给出（series 用 gridIndex
  // 引用），不能被单个 grid 覆盖，只收紧数值型内边距。
  // 非 2D-grid 图表（纯 3D / pie / radar / treemap / sunburst / funnel / sankey）
  // 不注入多余的 2D grid。
  const has2dGrid =
    Boolean(output.xAxis || output.yAxis || output.grid) ||
    (Array.isArray(output.series) &&
      output.series.some((item) => {
        const rec = asRecord(item);
        const t = rec?.type;
        if (rec?.coordinateSystem && rec.coordinateSystem !== "cartesian2d") return false;
        return (
          typeof t === "string" &&
          ["bar", "line", "scatter", "effectScatter", "boxplot", "candlestick", "heatmap", "pictorialBar", "custom"].includes(t)
        );
      }));
  if (density) {
    output.grid = densityGrids(output.grid);
  } else if (has2dGrid) {
    // 横向柱状图（xAxis=value 且 yAxis=category）最右侧大数值刻度（如 100,000）会贴边溢出，
    // 略微放宽右侧边距避免末位数字被裁切。
    const firstX = Array.isArray(output.xAxis) ? asRecord(output.xAxis[0]) : asRecord(output.xAxis);
    const firstY = Array.isArray(output.yAxis) ? asRecord(output.yAxis[0]) : asRecord(output.yAxis);
    const isHorizontalValueX = firstX?.type === "value" && firstY?.type === "category";
    output.grid = { left: 4, right: isHorizontalValueX ? 18 : 10, top: gridTop, bottom: 6, containLabel: true };
  }
  // 柱状图数值标签：预格式化静态文本（在 markPoint 数值提取之后，
  // 不能把数据项提前转成对象）
  bakeBarValueLabels(output);
  return output;
}

// 柱状图顶部数值标签：formatter 是 JS 函数字符串，迷你图里被剥离后
// ECharts 会退回默认显示裸浮点（70012.68000000001）。把每个数值预
// 格式化成静态文本（5.5万 / 7.0万）挂到数据项上，迷你图与全图读数
// 口径一致。
function bakeBarValueLabels(option: Record<string, unknown>): void {
  const series = option.series;
  if (!Array.isArray(series)) return;
  for (const item of series) {
    if (!item || typeof item !== "object") continue;
    const s = item as Record<string, unknown>;
    const label = s.label as Record<string, unknown> | undefined;
    if (!label || label.show === false) continue;
    const data = s.data as unknown[] | undefined;
    if (!Array.isArray(data) || data.length > 60) continue;
    s.data = data.map((v) => {
      if (typeof v !== "number") return v;
      return { value: v, label: { show: true, formatter: formatCompact(v) } };
    });
  }
}

// 检测 option 是否包含 echarts-gl 3D 系列（scatter3D/bar3D/surface/
// lines3D/scatterGL 等）。这类系列需要 echarts-gl 扩展才能渲染。
function hasGlSeries(option: Record<string, unknown>): boolean {
  const series = option.series;
  if (!Array.isArray(series)) return false;
  return series.some((item) => {
    const type = typeof item === "object" && item !== null ? (item as { type?: unknown }).type : undefined;
    return typeof type === "string" && (/3D$/.test(type) || /GL$/.test(type));
  });
}

// 迷你图渲染前精简布局。热力图全量格子数值 label（含 series.label 与每个单元格
// 对象上的 data[i].label）在窄缩略卡里会挤成重叠文字块，彻底剥离只保留颜色编码。
function stripDenseLabels(option: Record<string, unknown>): void {
  const series = option.series;
  if (!Array.isArray(series)) return;
  for (const item of series) {
    if (typeof item !== "object" || item === null) continue;
    const s = item as Record<string, unknown>;
    if (s.type === "heatmap") {
      delete s.label;
      if (Array.isArray(s.data)) {
        s.data = s.data.map((cell) => {
          const rec = asRecord(cell);
          if (!rec || !("label" in rec)) return cell;
          const copy = { ...rec };
          delete copy.label;
          return copy;
        });
      }
    }
  }
}

// 等两帧让容器的 aspect-ratio 布局稳定后再初始化，避免 ECharts
// 按错误尺寸初绘导致坐标轴错位/顶部被裁。rAF 在隐藏/被遮挡标签页里
// 会被 Chromium 冻结（实测 visibility=hidden 时永不触发，缩略图永久
// 空白），必须加超时兜底——宁可按当前布局初始化也不留白。
const nextFrame = () =>
  new Promise<void>((resolve) => {
    let settled = false;
    const finish = () => {
      if (settled) return;
      settled = true;
      resolve();
    };
    requestAnimationFrame(() => requestAnimationFrame(finish));
    setTimeout(finish, 200);
  });

// ECharts 产物卡片的内联迷你图：产物页无需点击即可预览图表内容。
// 渲染策略：fetch 后端 echarts-json → 剥离函数字段 + 精简布局 →
// 懒加载 echarts → SVG 渲染到浅色画布（与 Plotly PNG 缩略图的米白底
// 一致）。失败（无数据文件/损坏）时回退占位。
const EChartThumb = React.memo(function EChartThumb({ previewUrl, alt }: EChartThumbProps) {
  // 容器同时承担可见性观测：进入视口才拉取数据并初始化图表，离开视口
  // dispose 释放实例（重新进入时用缓存的 option 重渲染，不再发请求）。
  const { ref: containerRef, inView } = useInView<HTMLDivElement>("240px");
  const [failed, setFailed] = useState(false);
  // 主题随 data-theme 变化响应：迷你图颜色在渲染时按主题取色，
  // 切换主题后重渲染（容器 CSS 背景即时变化，画布文字需同步）。
  const [theme, setTheme] = useState(() => document.documentElement.dataset.theme === "dark");
  // 已拉取并清洗过的 option 缓存（按 previewUrl 绑定）：主题切换/滚出视口后的
  // 重渲染不再发起网络请求；previewUrl 切换时自动失效并重新拉取。
  const optionRef = useRef<Record<string, unknown> | null>(null);
  const cachedUrlRef = useRef<string | null>(null);
  // 标记 DOM 上是否曾真正初始化过 echarts 实例：inView === false 初始挂载时
  // 绝不提前触发 import("echarts")（避免首屏拉取 1.1 MB 图表库）。
  const initializedRef = useRef(false);
  const instanceRef = useRef<{ dispatchAction?: (payload: { type: string }) => void } | null>(null);

  const clearTip = () => {
    try {
      instanceRef.current?.dispatchAction?.({ type: "hideTip" });
    } catch {
      /* ignore */
    }
  };

  useEffect(() => {
    const observer = new MutationObserver(() => {
      setTheme(document.documentElement.dataset.theme === "dark");
    });
    observer.observe(document.documentElement, { attributes: true, attributeFilter: ["data-theme"] });
    return () => observer.disconnect();
  }, []);

  // 滚动或窗口尺寸变化时立即收起侧翼提示，避免浮窗与原缩略图脱节（与 PlotlyThumb 对齐）
  useEffect(() => {
    const dismiss = () => {
      try {
        instanceRef.current?.dispatchAction?.({ type: "hideTip" });
      } catch {
        /* ignore */
      }
    };
    window.addEventListener("scroll", dismiss, { capture: true, passive: true });
    window.addEventListener("resize", dismiss, { passive: true });
    return () => {
      window.removeEventListener("scroll", dismiss, true);
      window.removeEventListener("resize", dismiss);
    };
  }, []);

  useEffect(() => {
    if (cachedUrlRef.current !== previewUrl) {
      optionRef.current = null;
      cachedUrlRef.current = previewUrl;
      setFailed(false);
    }
    let disposed = false;
    const controller = new AbortController();
    let chart: { resize: () => void; dispose: () => void } | null = null;
    let observer: ResizeObserver | null = null;

    (async () => {
      try {
        // 出视口：仅在曾初始化过实例时释放，把常驻图表数压到"可见数"。
        if (!inView) {
          if (initializedRef.current) {
            initializedRef.current = false;
            void import("echarts").then((echarts) => {
              const el = containerRef.current;
              if (el) echarts.getInstanceByDom(el)?.dispose();
            }).catch(() => {});
          }
          return;
        }
        if (!optionRef.current) {
          const jsonUrl = previewUrl.replace(/\/preview$/, "/echarts-json");
          const cleaned = await fetchJsonWithTimeout<Record<string, unknown>>(jsonUrl, 12_000, {
            signal: controller.signal,
          });
          if (disposed) return;
          if (cleaned) optionRef.current = stripFunctions(cleaned) as Record<string, unknown>;
        }
        const cleaned = optionRef.current;
        if (disposed || !cleaned) return;
        // simplifyForThumb 会原地改写 series 嵌套对象（markPoint 缩放、
        // 柱顶数值标签烘焙成静态文本），从缓存二次渲染前必须深拷贝，
        // 避免对已转换的数据形态重复改写。
        const source = structuredClone(cleaned);
        // 3D 系列（scatter3D 等）需要 echarts-gl 扩展，懒加载后同样
        // 能在卡片内渲染迷你 3D 视图。
        const needsGl = hasGlSeries(source);
        const simplify = simplifyForThumb(
          source,
          theme,
          () => containerRef.current?.getBoundingClientRect(),
        );
        stripDenseLabels(simplify);
        await nextFrame();
        const echarts = await import("echarts");
        if (needsGl) await import("echarts-gl");
        if (disposed || !inView || !containerRef.current) return;
        // 防御性清理：快进快出时上一次的异步 dispose 可能尚未完成，
        // 直接 init 到带实例的 DOM 会抛错
        echarts.getInstanceByDom(containerRef.current)?.dispose();
        const instance = echarts.init(containerRef.current, undefined, {
          renderer: needsGl ? "canvas" : "svg",
        });
        initializedRef.current = true;
        instanceRef.current = instance as unknown as { dispatchAction?: (payload: { type: string }) => void };
        instance.setOption(simplify);
        // 布局稳定后再强重绘一次，修复 init 与最终 CSS 尺寸不一致
        // （rAF + 超时双保险：隐藏标签页里 rAF 冻结，超时保证执行）
        requestAnimationFrame(() => instance.resize());
        setTimeout(() => instance.resize(), 300);
        chart = instance;
        observer = new ResizeObserver(() => instance.resize());
        observer.observe(containerRef.current);
      } catch {
        if (!disposed) setFailed(true);
      }
    })();

    return () => {
      disposed = true;
      controller.abort();
      observer?.disconnect();
      if (chart) {
        chart.dispose();
        initializedRef.current = false;
        instanceRef.current = null;
      }
    };
  }, [previewUrl, theme, inView, containerRef]);

  if (failed) {
    const { Icon } = pickChartIcon(alt);
    return (
      <div className="echart-thumb-fallback">
        <Icon size={26} />
        <small>点击查看交互图</small>
      </div>
    );
  }
  return (
    <div
      ref={containerRef}
      className="echart-thumb"
      role="img"
      aria-label={alt}
      onMouseLeave={clearTip}
      onClickCapture={clearTip}
    />
  );
});

export default EChartThumb;
export { simplifyForThumb, stripDenseLabels, stripFunctions, boostForDark, formatCompact };

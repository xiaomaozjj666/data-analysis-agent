import React, { useCallback, useEffect, useLayoutEffect, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { pickChartIcon } from "../constants";
import { fetchJsonWithTimeout } from "../utils/api";
import useInView from "../hooks/useInView";
import AuthImage from "./AuthImage";
import {
  asRecord,
  isAxisKey,
  pickColorscale,
  readPlotlyColorscales,
  type DensityColorscale,
} from "./densityThumb";
import {
  buildPlotlyThumbTooltip,
  computeSideWingPosition,
  extractAxisLabels,
  resolveHoverAnchorY,
  type PlotlyAxisLabels,
  type PlotlyHoverEvent,
  type PlotlyTooltipContent,
  type WingTooltipPosition,
} from "./plotlyThumbTooltip";

interface PlotlyThumbProps {
  /** 图表 preview_url，用于推导 plotly-json 地址与点击预览回调。 */
  previewUrl: string;
  /** plotly-json 缺失/损坏时回退的静态 PNG 缩略图地址（可为空）。 */
  fallbackSrc?: string | null;
  alt: string;
}

interface FigureShape {
  data?: unknown[];
  layout?: Record<string, unknown>;
}

interface PlotlyThemeColors {
  paper: string;
  font: string;
  grid: string;
  zeroLine: string;
  hoverBg: string;
  hoverFont: string;
}

export function plotlyThemeColors(isDark: boolean): PlotlyThemeColors {
  return isDark
    ? {
        paper: "#141417",
        font: "#d4d4d8",
        grid: "#27272c",
        zeroLine: "#3f3f46",
        hoverBg: "#18181c",
        hoverFont: "#f7f7f8",
      }
    : {
        paper: "#ffffff",
        font: "#3f3f46",
        grid: "#eceef1",
        zeroLine: "#d4d4d8",
        hoverBg: "#18181b",
        hoverFont: "#fafafa",
      };
}

const PLOTLY_CONFIG = {
  displayModeBar: false,
  responsive: true,
  scrollZoom: false,
  displaylogo: false,
  locale: "zh-CN",
};

// 密度视图（≥2 万行散点聚合成的分档热力图）的 trace 精简。
//
// 全尺寸密度图的色标（colorbar）占了右侧近三分之一宽度、刻度文字在
// 209×131 里全部挤成一团；去掉后剩下的就是"一块小热力图"。颜色不再靠
// 色标解释（缩略图本来也读不清图例），而是把档位色标换到 trace.colorscale：
// 浅/暗两套色板随图带过来（见 data_agent/density.py 的 colorscales），
// 同一颜色在两种主题下始终代表同一档记录数。
// z / zmin / zmax / customdata / hovertemplate / hoverongaps 全部保留——
// 悬停仍能读出这一格覆盖的数值区间、记录数与占比。
function densityTraces(data: unknown[], colorscale: DensityColorscale | null): unknown[] {
  // 损坏的产物里 data 可能不是数组：原样交回，让上游的失败回退（静态缩略图）接管
  if (!Array.isArray(data)) return data;
  return data.map((trace) => {
    const record = asRecord(trace);
    if (!record) return trace;
    const copy: Record<string, unknown> = { ...record };
    delete copy.colorbar;
    // 色标由 showscale 控制：每个 trace 都关掉（分面图只有第一个带色标）
    copy.showscale = false;
    if (record.type === "heatmap" && colorscale) copy.colorscale = colorscale;
    return copy;
  });
}

// 密度图的坐标轴：缩略图里刻度文字、轴名与网格线都压在格子上，读图只剩
// "哪里颜色深"。全部去掉（面板标题、峰值标注、均值参考线已在
// layout.annotations / layout.shapes 里整体删除）。
function densityAxis(axis: Record<string, unknown>, fontColor: string): Record<string, unknown> {
  const copy: Record<string, unknown> = { ...axis };
  delete copy.title;
  copy.showticklabels = false;
  copy.ticks = "";
  copy.showgrid = false;
  copy.zeroline = false;
  copy.tickfont = { ...(asRecord(copy.tickfont) ?? {}), size: 8, color: fontColor };
  return copy;
}

// 暗色画布对比度修复：
// 1. 仅对无彩度近黑（chroma < 0.12 且 lum < 0.05，如 #18181b 碳黑折线）提亮为银白 #e4e4e7；
// 2. 对有彩度深色（如 #1E3A5F 机构深蓝，lum < 0.08）保留色相平滑提升 HSL 明度至 ~0.52，
//    避免把深蓝错误漂白成刺眼白块；
// 3. 对深→浅单调渐变数组（如漏斗图单色深蓝梯阶）整体平滑提亮暗端，保持单调递进零反序。
function parseHexUnitRgb(color: string): [number, number, number] | null {
  const m = /^#([0-9a-f]{3}|[0-9a-f]{6})$/i.exec(color.trim());
  if (!m) return null;
  const raw = m[1];
  const hex = raw.length === 3 ? raw.split("").map((c) => c + c).join("") : raw;
  return [
    parseInt(hex.slice(0, 2), 16) / 255,
    parseInt(hex.slice(2, 4), 16) / 255,
    parseInt(hex.slice(4, 6), 16) / 255,
  ];
}

function unitRgbToLuminance(r: number, g: number, b: number): number {
  const lin = (c: number) => (c <= 0.03928 ? c / 12.92 : Math.pow((c + 0.055) / 1.055, 2.4));
  return 0.2126 * lin(r) + 0.7152 * lin(g) + 0.0722 * lin(b);
}

function unitRgbToHsl(r: number, g: number, b: number): [number, number, number] {
  const max = Math.max(r, g, b);
  const min = Math.min(r, g, b);
  const l = (max + min) / 2;
  if (max === min) return [0, 0, l];
  const d = max - min;
  const s = l > 0.5 ? d / (2 - max - min) : d / (max + min);
  let h = 0;
  if (max === r) h = ((g - b) / d + (g < b ? 6 : 0)) / 6;
  else if (max === g) h = ((b - r) / d + 2) / 6;
  else h = ((r - g) / d + 4) / 6;
  return [h, s, l];
}

function hslToHexColor(h: number, s: number, l: number): string {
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

function isAchromaticUltraDarkHex(color: string): boolean {
  const rgb = parseHexUnitRgb(color);
  if (!rgb) return false;
  const [r, g, b] = rgb;
  const chroma = Math.max(r, g, b) - Math.min(r, g, b);
  return chroma < 0.12 && unitRgbToLuminance(r, g, b) < 0.05;
}

// 全局统一色板（与后端 chart_palette.py 严格双射）：暗色画布 #141417 上保持同色相与感知明度。
const UNIFIED_LIGHT_TO_DARK: Record<string, string> = {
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
  "#cbd8e6": "#3b4758",
};

function liftDarkHex(color: string): string {
  const mapped = UNIFIED_LIGHT_TO_DARK[color.trim().toLowerCase()];
  if (mapped) return mapped;
  const rgb = parseHexUnitRgb(color);
  if (!rgb) return color;
  const [r, g, b] = rgb;
  const chroma = Math.max(r, g, b) - Math.min(r, g, b);
  const lum = unitRgbToLuminance(r, g, b);
  if (chroma < 0.12 && lum < 0.05) return "#e4e4e7";
  if (lum < 0.08) {
    const [h, s] = unitRgbToHsl(r, g, b);
    return hslToHexColor(h, Math.min(0.72, s), 0.52);
  }
  return color;
}

function liftDarkColor(value: unknown): unknown {
  if (typeof value === "string") return liftDarkHex(value);
  if (Array.isArray(value)) {
    if (value.length >= 3 && value.every((item) => typeof item === "string")) {
      const parsed = (value as string[]).map((item) => {
        const rgb = parseHexUnitRgb(item);
        if (!rgb) return null;
        const chroma = Math.max(rgb[0], rgb[1], rgb[2]) - Math.min(rgb[0], rgb[1], rgb[2]);
        return { rgb, chroma, hsl: unitRgbToHsl(rgb[0], rgb[1], rgb[2]) };
      });
      if (parsed.every((p) => p !== null)) {
        const list = parsed as Array<{ rgb: [number, number, number]; chroma: number; hsl: [number, number, number] }>;
        const firstL = list[0].hsl[2];
        const lastL = list[list.length - 1].hsl[2];
        const isMonotonicDarkToLight =
          firstL < 0.30 &&
          lastL >= 0.48 &&
          lastL - firstL >= 0.20 &&
          list.some((item) => item.chroma >= 0.12) &&
          list.every((item, idx) => idx === 0 || item.hsl[2] >= list[idx - 1].hsl[2] - 0.05);
        if (isMonotonicDarkToLight) {
          const outMin = 0.38;
          const outMax = Math.max(0.74, lastL);
          const span = Math.max(0.01, lastL - firstL);
          return list.map(({ hsl: [h, s, l] }) => {
            const t = Math.max(0, Math.min(1, (l - firstL) / span));
            return hslToHexColor(h, Math.min(0.72, s), outMin + t * (outMax - outMin));
          });
        }
      }
    }
    return value.map((item) => (typeof item === "string" ? liftDarkHex(item) : item));
  }
  return value;
}

function adaptTracesForDark(data: unknown[]): unknown[] {
  if (!Array.isArray(data)) return data;
  return data.map((trace) => {
    const record = asRecord(trace);
    if (!record) return trace;
    const copy: Record<string, unknown> = { ...record };
    const line = asRecord(record.line);
    if (line && "color" in line) {
      copy.line = { ...line, color: liftDarkColor(line.color) };
    }
    const marker = asRecord(record.marker);
    if (marker) {
      const nextMarker: Record<string, unknown> = { ...marker };
      if ("color" in marker) nextMarker.color = liftDarkColor(marker.color);
      if ("colors" in marker) nextMarker.colors = liftDarkColor(marker.colors);
      const markerLine = asRecord(marker.line);
      if (markerLine && "color" in markerLine) {
        nextMarker.line = { ...markerLine, color: liftDarkColor(markerLine.color) };
      }
      copy.marker = nextMarker;
    }
    const gauge = asRecord(record.gauge);
    if (gauge) {
      const bar = asRecord(gauge.bar);
      if (bar && "color" in bar) {
        copy.gauge = { ...gauge, bar: { ...bar, color: liftDarkColor(bar.color) } };
      }
    }
    for (const wfKey of ["increasing", "decreasing", "totals"] as const) {
      const wf = asRecord(record[wfKey]);
      const wfMarker = asRecord(wf?.marker);
      if (wf && wfMarker && "color" in wfMarker) {
        copy[wfKey] = { ...wf, marker: { ...wfMarker, color: liftDarkColor(wfMarker.color) } };
      }
    }
    const node = asRecord(record.node);
    if (node && "color" in node) {
      copy.node = { ...node, color: liftDarkColor(node.color) };
    }
    if (record.type === "heatmap" && Array.isArray(record.colorscale)) {
      const stops = record.colorscale;
      if (
        stops.length === 2 &&
        Array.isArray(stops[0]) &&
        Array.isArray(stops[1]) &&
        typeof stops[0][1] === "string" &&
        typeof stops[1][1] === "string" &&
        stops[0][1].toLowerCase() === "#ffffff" &&
        isAchromaticUltraDarkHex(stops[1][1])
      ) {
        copy.colorscale = [
          [stops[0][0], "#141417"],
          [stops[1][0], "#e4e4e7"],
        ];
      }
    }
    return copy;
  });
}

// 3D Plotly 系列（surface / scatter3d / mesh3d 等）：在 211×132 缩略图里
// 右侧 colorbar 会挤掉 ~40% 绘图宽度，统一隐藏色标让 3D 主体居中占满卡片。
const PLOTLY_3D_TRACE_TYPES = new Set([
  "surface",
  "scatter3d",
  "mesh3d",
  "cone",
  "streamtube",
  "volume",
  "isosurface",
]);

function countHeatmapCells(z: unknown): number {
  if (!Array.isArray(z)) return 0;
  if (z.length > 0 && Array.isArray(z[0])) {
    let total = 0;
    for (const row of z) {
      if (Array.isArray(row)) total += row.length;
    }
    return total;
  }
  return z.length;
}

function scaleMarkerSize(
  size: unknown,
  factor: number,
  minPx: number,
  maxPx: number,
): unknown {
  const clamp = (n: number) => Math.max(minPx, Math.min(maxPx, Number((n * factor).toFixed(2))));
  if (typeof size === "number" && Number.isFinite(size)) {
    return clamp(size);
  }
  if (Array.isArray(size)) {
    return size.map((item) => (typeof item === "number" && Number.isFinite(item) ? clamp(item) : item));
  }
  return size;
}

function simplifyNonDensityTraces(
  data: unknown[],
  is3d: boolean,
  fontColor: string,
): unknown[] {
  if (!Array.isArray(data)) return data;
  const hasSurface3d =
    is3d &&
    data.some((trace) => {
      const t = asRecord(trace)?.type;
      return t === "surface" || t === "mesh3d";
    });
  return data.map((trace) => {
    const record = asRecord(trace);
    if (!record || typeof record.type !== "string") {
      return trace;
    }
    if (is3d && PLOTLY_3D_TRACE_TYPES.has(record.type)) {
      const copy: Record<string, unknown> = { ...record, showscale: false };
      delete copy.colorbar;
      if (record.type === "surface" && typeof copy.opacity === "number" && copy.opacity < 0.94) {
        copy.opacity = 0.94;
      }
      if (record.type === "scatter3d") {
        // 适配全宽 210px 满幅画布的 3D 散点比例微缩：有曲面衬底时保持清透采样点，
        // 独立 3D 点云保持立体可辨，并收细白边描边避免发糊。
        const marker = asRecord(copy.marker) ?? {};
        const nextMarker: Record<string, unknown> = { ...marker, showscale: false };
        delete nextMarker.colorbar;
        const rawSize = nextMarker.size ?? (hasSurface3d ? 3.0 : 4);
        nextMarker.size = hasSurface3d
          ? scaleMarkerSize(rawSize, 0.42, 1.1, 1.8)
          : scaleMarkerSize(rawSize, 0.52, 1.6, 2.8);
        if (hasSurface3d) {
          const rawOpacity = typeof nextMarker.opacity === "number" ? nextMarker.opacity : 0.72;
          nextMarker.opacity = Math.min(rawOpacity, 0.68);
        }
        const mLine = asRecord(nextMarker.line);
        if (mLine && typeof mLine.width === "number" && mLine.width > 0.5) {
          nextMarker.line = { ...mLine, width: 0.5 };
        }
        copy.marker = nextMarker;
      } else {
        const marker = asRecord(copy.marker);
        if (marker) {
          const nextMarker: Record<string, unknown> = { ...marker, showscale: false };
          delete nextMarker.colorbar;
          copy.marker = nextMarker;
        }
      }
      return copy;
    }
    if (record.type === "heatmap" && countHeatmapCells(record.z) >= 25) {
      const copy: Record<string, unknown> = { ...record, showscale: false };
      delete copy.texttemplate;
      delete copy.text;
      delete copy.colorbar;
      return copy;
    }
    if (record.type === "waterfall") {
      const copy: Record<string, unknown> = { ...record };
      delete copy.text;
      delete copy.texttemplate;
      return copy;
    }
    if (record.type === "funnel") {
      const copy: Record<string, unknown> = { ...record, textinfo: "none" };
      delete copy.text;
      delete copy.texttemplate;
      return copy;
    }
    if (record.type === "scattergeo" || record.type === "choropleth") {
      const copy: Record<string, unknown> = { ...record, showscale: false };
      delete copy.colorbar;
      if (record.hovertext === undefined && record.text !== undefined) {
        copy.hovertext = record.text;
      }
      delete copy.text;
      const marker = asRecord(record.marker);
      if (marker) {
        const nextMarker: Record<string, unknown> = { ...marker, showscale: false };
        delete nextMarker.colorbar;
        if ("size" in marker) {
          if (marker.sizemode === "area" && typeof marker.sizeref === "number" && Number.isFinite(marker.sizeref)) {
            nextMarker.sizeref = marker.sizeref * 4.5;
          } else {
            nextMarker.size = scaleMarkerSize(marker.size, 0.3, 3, 10);
          }
          if (typeof nextMarker.sizemin === "number") {
            nextMarker.sizemin = Math.min(nextMarker.sizemin, 2.5);
          }
        }
        const mLine = asRecord(marker.line);
        if (mLine) {
          nextMarker.line = { ...mLine, width: Math.min(typeof mLine.width === "number" ? mLine.width : 0.5, 0.5) };
        }
        copy.marker = nextMarker;
      }
      return copy;
    }
    if (record.type === "sankey") {
      const node = asRecord(record.node);
      const denseNodes = Boolean(node && Array.isArray(node.label) && node.label.length >= 6);
      const copy: Record<string, unknown> = {
        ...record,
        arrangement: "snap",
        // 保留 node.label 原文以确保悬停仍能读出完整中文节点名；节点较多时将卡片静态文字置透明避免重叠
        textfont: denseNodes
          ? { size: 1, color: "rgba(0,0,0,0)" }
          : { ...(asRecord(record.textfont) ?? {}), size: 7, color: fontColor },
      };
      if (node) {
        copy.node = { ...node, pad: 6 };
      }
      return copy;
    }
    if (record.type === "parcoords") {
      const copy: Record<string, unknown> = {
        ...record,
        labelfont: { ...(asRecord(record.labelfont) ?? {}), size: 7, color: fontColor },
        tickfont: { size: 1, color: "rgba(0,0,0,0)" },
        rangefont: { size: 1, color: "rgba(0,0,0,0)" },
      };
      const line = asRecord(record.line);
      if (line) {
        const nextLine: Record<string, unknown> = { ...line, showscale: false };
        delete nextLine.colorbar;
        copy.line = nextLine;
      }
      return copy;
    }
    if (record.type === "splom") {
      const copy: Record<string, unknown> = { ...record };
      const marker = asRecord(record.marker);
      if (marker) {
        const nextMarker: Record<string, unknown> = {
          ...marker,
          size: Math.min(typeof marker.size === "number" ? marker.size : 4, 3),
          showscale: false,
        };
        delete nextMarker.colorbar;
        copy.marker = nextMarker;
      }
      if (Array.isArray(record.dimensions)) {
        copy.dimensions = record.dimensions.map((dim) => {
          const d = asRecord(dim);
          return d ? { ...d, label: "" } : dim;
        });
      }
      return copy;
    }
    if (record.type === "box" || record.type === "violin") {
      const copy: Record<string, unknown> = { ...record };
      const marker = asRecord(record.marker) ?? {};
      const rawSize = typeof marker.size === "number" && Number.isFinite(marker.size) ? marker.size : 6;
      const nextMarker: Record<string, unknown> = {
        ...marker,
        size: Math.min(rawSize, 3.8),
      };
      const mLine = asRecord(marker.line);
      if (mLine && typeof mLine.width === "number" && mLine.width > 0.7) {
        nextMarker.line = { ...mLine, width: 0.7 };
      }
      copy.marker = nextMarker;
      const line = asRecord(record.line) ?? {};
      const rawLineW = typeof line.width === "number" && Number.isFinite(line.width) ? line.width : 2;
      copy.line = { ...line, width: Math.min(rawLineW, 1.4) };
      return copy;
    }
    if (record.type === "scatter" || record.type === "scattergl") {
      const copy: Record<string, unknown> = { ...record };
      if (typeof record.mode === "string" && record.mode.includes("text")) {
        const parts = record.mode
          .split("+")
          .map((part) => part.trim())
          .filter((part) => part && part !== "text");
        if (parts.length === 0) {
          // 纯文本标注轨迹（如森林图右侧 HR 文本列）：缩略图直接隐藏，绝不退化成红点
          return { ...record, visible: false };
        }
        copy.mode = parts.join("+");
        if (record.hovertext === undefined && record.text !== undefined) {
          copy.hovertext = record.text;
        }
        delete copy.text;
        delete copy.texttemplate;
      }
      const effectiveMode = typeof copy.mode === "string" ? copy.mode : undefined;
      const showsMarkers = effectiveMode === undefined || effectiveMode.includes("markers");
      const marker = asRecord(copy.marker);
      if (showsMarkers || marker) {
        const nextMarker: Record<string, unknown> = { ...(marker ?? {}) };
        if (nextMarker.showscale === true || nextMarker.colorbar !== undefined) {
          nextMarker.showscale = false;
          delete nextMarker.colorbar;
        }
        if (Array.isArray(nextMarker.size)) {
          if (nextMarker.sizemode === "area" && typeof nextMarker.sizeref === "number" && Number.isFinite(nextMarker.sizeref)) {
            nextMarker.sizeref = Number((nextMarker.sizeref * 3.0).toFixed(4));
          } else {
            nextMarker.size = scaleMarkerSize(nextMarker.size, 0.48, 3.5, 12);
          }
          if (typeof nextMarker.sizemin === "number") {
            nextMarker.sizemin = Math.min(nextMarker.sizemin, 2.8);
          }
        } else if (showsMarkers) {
          const rawSize =
            typeof nextMarker.size === "number" && Number.isFinite(nextMarker.size)
              ? nextMarker.size
              : 6;
          nextMarker.size = scaleMarkerSize(rawSize, 0.55, 2.8, 6.5);
        }
        const mLine = asRecord(nextMarker.line);
        if (mLine && typeof mLine.width === "number" && mLine.width > 0.7) {
          nextMarker.line = { ...mLine, width: 0.7 };
        }
        copy.marker = nextMarker;
      }
      const line = asRecord(copy.line);
      if (line && typeof line.width === "number" && line.width > 2.0) {
        copy.line = { ...line, width: 2.0 };
      }
      return copy;
    }
    return trace;
  });
}

// 全尺寸 figure 直接塞进 209×131 迷你卡：标题/图例/轴名挤占绘图区、
// 文字与缩略图卡片尺寸不匹配。精简：去标题/图例/轴名，画布与文字
// 随主题着色（深色主题下与 ECharts 迷你图保持一致），保留全部 trace
// 数据——plotly.js 原地渲染后鼠标悬停即可查看数据点（与 ECharts
// 卡片体验对齐，替代原来无法交互的静态 PNG）。
// 密度图另有一套精简（见下面的 density 分支）：它没有可读的轴，多出来的
// 只有标注、色标与分面轴，全部去掉才留得下热量分布本身。
export function simplifyPlotlyForThumb(
  figure: FigureShape,
  isDark: boolean,
): { data: unknown[]; layout: Record<string, unknown> } {
  const theme = plotlyThemeColors(isDark);
  const srcLayout = (figure.layout ?? {}) as Record<string, unknown>;
  const layout: Record<string, unknown> = { ...srcLayout };
  delete layout.title;
  layout.showlegend = false;
  layout.autosize = true;
  // 迷你卡不缩放：拖拽框选会触发 plotly 缩放（且 scattergl 缩放后
  // gl 画布背景色需重渲染，卡片内没有该修复链）；卡片点击本来就是
  // 打开完整交互图。dragmode=false 禁用拖拽缩放层。
  layout.dragmode = false;
  delete layout.height;
  delete layout.width;
  // 图内按钮（"主体尺度/全量视图"、"显示抽样原始点/只看密度图"）在 209×131 的
  // 迷你图里既占地方又点不动（缩略图本来就不是交互目标，点卡片才是打开完整图），
  // 实测会在卡片上浮出两枚按钮遮住数据。所有缩略图统一去掉。
  delete layout.updatemenus;
  // meta.density_view 是密度视图的标记（后端 density_figure 写入）；存在即
  // 按密度图精简，色标结构损坏也只影响换色，不影响精简本身。
  const densityScales = readPlotlyColorscales(srcLayout);
  const density = densityScales !== null;
  const densityColorscale = densityScales ? pickColorscale(densityScales, isDark) : null;
  const rawData = figure.data ?? [];
  const hasScene = Boolean(asRecord(layout.scene));
  const has3dTrace =
    Array.isArray(rawData) &&
    rawData.some((trace) => {
      const t = asRecord(trace)?.type;
      return typeof t === "string" && PLOTLY_3D_TRACE_TYPES.has(t);
    });
  const is3d = hasScene || has3dTrace;
  const hasGeo = Boolean(asRecord(layout.geo));
  const hasPolar = Boolean(asRecord(layout.polar));
  const hasParcoords =
    Array.isArray(rawData) && rawData.some((trace) => asRecord(trace)?.type === "parcoords");
  const hasSplom =
    Array.isArray(rawData) && rawData.some((trace) => asRecord(trace)?.type === "splom");
  const isTightSpecial =
    Array.isArray(rawData) &&
    rawData.some((trace) => {
      const t = asRecord(trace)?.type;
      return typeof t === "string" && (t === "sankey" || t === "scattergeo" || t === "choropleth");
    });
  // 缩略图统一去掉 layout.annotations（避免峰值/UCL 等标注在 209×131 卡片内重叠或裁切；完整预览保留全部标注）
  delete layout.annotations;
  if (density) {
    // 密度图同时去掉峰值框 / 趋势线 / 均值线（shapes）
    delete layout.shapes;
    // 轴刻度与轴名全部隐掉，留着边距只是浪费 131px 的绘图区
    layout.margin = { l: 2, r: 2, t: 2, b: 2 };
  } else if (hasParcoords) {
    // 平行坐标顶部维度标题与上限值需要留白，防止顶部被裁切
    layout.margin = { l: 10, r: 10, t: 18, b: 8 };
  } else if (hasSplom) {
    // 散点矩阵隐掉密集维度轴文字，收紧四周边距让子图阵列清晰呈现
    layout.margin = { l: 6, r: 6, t: 6, b: 6 };
  } else if (is3d || hasGeo || isTightSpecial) {
    // 3D / 地图 / 桑基自带空间，收紧边距让主体铺满 211×132 缩略卡
    layout.margin = { l: 2, r: 2, t: 2, b: 2 };
  } else if (hasPolar) {
    layout.margin = { l: 24, r: 24, t: 16, b: 16 };
  } else {
    layout.margin = { l: 36, r: 8, t: 14, b: 22 };
  }
  // 隐藏 Plotly Express 顶层共享色标（coloraxis / coloraxis2…），避免挤占缩略卡宽度
  for (const key of Object.keys(layout)) {
    if (/^coloraxis[0-9]*$/.test(key)) {
      const ca = asRecord(layout[key]);
      if (ca) {
        const nextCa: Record<string, unknown> = { ...ca, showscale: false };
        delete nextCa.colorbar;
        layout[key] = nextCa;
      }
    }
  }
  layout.paper_bgcolor = theme.paper;
  layout.plot_bgcolor = theme.paper;
  if (isDark && Array.isArray(layout.colorway)) {
    layout.colorway = liftDarkColor(layout.colorway);
  }
  layout.font = {
    ...(srcLayout.font && typeof srcLayout.font === "object" ? (srcLayout.font as Record<string, unknown>) : {}),
    color: theme.font,
    size: 9,
  };
  layout.hoverlabel = {
    bgcolor: theme.hoverBg,
    bordercolor: theme.grid,
    font: { color: theme.hoverFont, size: 10 },
    namelength: 14,
  };
  // 覆盖全部子图轴（含多子图/SPLOM/K线双联图的 xaxis2/yaxis2…），统一去轴名并换肤。
  const axisKeys = Array.from(new Set([...Object.keys(layout).filter(isAxisKey), "xaxis", "yaxis", "zaxis"]));
  for (const key of axisKeys) {
    const axis = layout[key];
    if (axis && typeof axis === "object") {
      const copy: Record<string, unknown> = { ...(axis as Record<string, unknown>) };
      delete copy.title;
      copy.gridcolor = theme.grid;
      copy.zerolinecolor = theme.zeroLine;
      if (isDark && typeof copy.linecolor === "string") copy.linecolor = theme.grid;
      copy.tickfont = {
        ...(copy.tickfont && typeof copy.tickfont === "object" ? (copy.tickfont as Record<string, unknown>) : {}),
        size: 9,
        color: theme.font,
      };
      if (hasSplom) {
        copy.showticklabels = false;
        copy.ticks = "";
      } else if (!density) {
        copy.automargin = true;
      }
      layout[key] = density ? densityAxis(copy, theme.font) : copy;
    }
  }
  // SPLOM 会按维度数隐式生成 xaxis2..N / yaxis2..N（即便原 layout 未显式声明），
  // 必须显式关闭刻度文字并同步暗色网格线，否则缩略卡左侧会出现密集数字与亮白网格。
  if (hasSplom) {
    let dimCount = 4;
    for (const trace of rawData) {
      const rec = asRecord(trace);
      if (rec?.type === "splom" && Array.isArray(rec.dimensions)) {
        dimCount = Math.max(dimCount, rec.dimensions.length);
      }
    }
    const maxAxes = Math.min(dimCount, 8);
    for (let i = 1; i <= maxAxes; i++) {
      const suffix = i === 1 ? "" : String(i);
      for (const prefix of ["xaxis", "yaxis"] as const) {
        const k = `${prefix}${suffix}`;
        const existing = asRecord(layout[k]) ?? {};
        layout[k] = {
          ...existing,
          title: { text: "" },
          showticklabels: false,
          ticks: "",
          gridcolor: theme.grid,
          zerolinecolor: theme.zeroLine,
          zeroline: false,
        };
      }
    }
  }
  // 3D 场景：铺满 domain、背景与轴墙同步主题色，显式置空轴标题与 3D 标注防止缩略卡拥挤；
  // 适度拉近过远的相机视距（保持视角不变），让 3D 曲面/点云在迷你画布中饱满居中且不裁切。
  const scene = asRecord(layout.scene);
  if (scene) {
    const sceneCopy: Record<string, unknown> = { ...scene };
    delete sceneCopy.annotations;
    sceneCopy.domain = { x: [0, 1], y: [0, 1] };
    sceneCopy.bgcolor = theme.paper;
    const camera = asRecord(sceneCopy.camera);
    const eye = asRecord(camera?.eye);
    if (
      eye &&
      typeof eye.x === "number" &&
      Number.isFinite(eye.x) &&
      typeof eye.y === "number" &&
      Number.isFinite(eye.y) &&
      typeof eye.z === "number" &&
      Number.isFinite(eye.z)
    ) {
      const dist = Math.hypot(eye.x, eye.y, eye.z);
      if (dist > 2.0) {
        const scale = 1.92 / dist;
        sceneCopy.camera = {
          ...camera,
          eye: {
            x: Number((eye.x * scale).toFixed(3)),
            y: Number((eye.y * scale).toFixed(3)),
            z: Number((eye.z * scale).toFixed(3)),
          },
        };
      }
    }
    const sceneGrid = isDark ? theme.grid : "#e4e4e7";
    for (const key of ["xaxis", "yaxis", "zaxis"]) {
      const axis = asRecord(sceneCopy[key]);
      const copy: Record<string, unknown> = axis ? { ...axis } : {};
      copy.title = { text: "" };
      copy.showticklabels = false;
      copy.showspikes = false;
      if (copy.showbackground !== false) {
        copy.backgroundcolor = theme.paper;
      }
      copy.gridcolor = sceneGrid;
      copy.zerolinecolor = theme.zeroLine;
      copy.linecolor = sceneGrid;
      copy.tickfont = {
        ...(asRecord(copy.tickfont) ?? {}),
        size: 7,
        color: theme.font,
      };
      sceneCopy[key] = copy;
    }
    layout.scene = sceneCopy;
  }
  // 地理（geo）与极坐标（polar）子图跟随主题色，消除旧米黄 #fbfaf5 并在暗色下使用曜石底色
  const geo = asRecord(layout.geo);
  if (geo) {
    const rawGeoBg = typeof geo.bgcolor === "string" ? geo.bgcolor.trim().toLowerCase() : undefined;
    const lightGeoBg = !rawGeoBg || rawGeoBg === "#fbfaf5" ? theme.paper : geo.bgcolor;
    const nextGeo: Record<string, unknown> = {
      ...geo,
      domain: { x: [0, 1], y: [0, 1] },
      bgcolor: isDark ? "#111114" : lightGeoBg,
      framecolor: theme.grid,
      lataxis: { ...(asRecord(geo.lataxis) ?? {}), gridcolor: theme.grid },
      lonaxis: { ...(asRecord(geo.lonaxis) ?? {}), gridcolor: theme.grid },
    };
    if (isDark) {
      if (geo.showland || "landcolor" in geo) nextGeo.landcolor = "#222227";
      if (geo.showocean || "oceancolor" in geo) nextGeo.oceancolor = "#141417";
      if (geo.showcoastlines || "coastlinecolor" in geo) nextGeo.coastlinecolor = "#52525b";
      if (geo.showcountries || "countrycolor" in geo) nextGeo.countrycolor = "#3f3f46";
    }
    layout.geo = nextGeo;
  }
  const polar = asRecord(layout.polar);
  if (polar) {
    layout.polar = {
      ...polar,
      bgcolor: theme.paper,
      angularaxis: {
        ...(asRecord(polar.angularaxis) ?? {}),
        gridcolor: theme.grid,
        linecolor: theme.zeroLine,
        tickfont: { size: 6, color: theme.font },
      },
      radialaxis: {
        ...(asRecord(polar.radialaxis) ?? {}),
        gridcolor: theme.grid,
        linecolor: theme.zeroLine,
        showticklabels: false,
      },
    };
  }
  // 密度图要重建 trace（去色标 + 换档位色标），普通图暗色下提亮近黑系列色；
  // 非密度图同时清理 3D colorbar、密集热力图单元格文字/色标以及瀑布图顶部文字标签。
  let data: unknown[];
  if (density) {
    data = densityTraces(rawData, densityColorscale);
  } else {
    const metaRec = asRecord(srcLayout.meta);
    const themeScalesRec = asRecord(metaRec?.theme_colorscales);
    const darkHeatmapScale = isDark && Array.isArray(themeScalesRec?.dark) ? themeScalesRec.dark : null;
    const themed = isDark
      ? adaptTracesForDark(rawData).map((tr) => {
          const rec = asRecord(tr);
          if (rec?.type === "heatmap" && darkHeatmapScale) {
            return { ...rec, colorscale: darkHeatmapScale };
          }
          return tr;
        })
      : rawData;
    data = simplifyNonDensityTraces(themed, is3d, theme.font);
  }
  return { data, layout };
}

interface PlotlyGraphElement extends HTMLDivElement {
  on?: (event: string, listener: (payload: PlotlyHoverEvent) => void) => void;
  removeListener?: (event: string, listener: (payload: PlotlyHoverEvent) => void) => void;
  calcdata?: unknown[];
}

interface ActiveThumbTooltip {
  content: PlotlyTooltipContent;
  anchorY: number;
}

const DEFAULT_TOOLTIP_SIZE = { width: 176, height: 74 };

// Plotly 卡片的内联交互迷你图：卡片的静态 PNG 缩略图（kaleido 渲染）
// 悬停没有任何反应——与 ECharts 卡片体验割裂。此处 fetch 后端
// plotly-json，懒加载 plotly.js（与预览 iframe 同版本）原地
// 渲染迷你图，悬停时抑制 Plotly 原生 SVG .hoverlayer（避免箱线图等
// 爆出 6-7 个旋转黑框盖满卡片），改为与 ECharts 对齐的零遮挡侧翼提示卡；
// 失败（无数据文件/损坏）时回退到原有 PNG 缩略图，保证任何情况下卡片都有内容。
const PlotlyThumb = React.memo(function PlotlyThumb({ previewUrl, fallbackSrc, alt }: PlotlyThumbProps) {
  // 容器同时承担可见性观测：进入视口才拉取数据并初始化图表，离开视口
  // purge 释放实例（重新进入时用已缓存的 figure 重绘，不再发请求）。
  // 产物网格几十张卡时，常驻实例数从"卡片总数"降到"可见数"。
  const { ref: containerRef, inView } = useInView<HTMLDivElement>("240px");
  const [failed, setFailed] = useState(false);
  const [fallbackFailed, setFallbackFailed] = useState(false);
  const [figure, setFigure] = useState<FigureShape | null>(null);
  const loadedUrlRef = useRef<string | null>(null);
  const [theme, setTheme] = useState(() => document.documentElement.dataset.theme === "dark");
  // 已用 newPlot 初始化过；主题切换时改用 react 原地换肤，不重建 DOM
  const renderedRef = useRef<PlotlyGraphElement | null>(null);
  const plotlyRef = useRef<{ Fx?: { unhover?: (el: HTMLElement) => void } } | null>(null);
  const axisLabelsRef = useRef<PlotlyAxisLabels>({});
  const tooltipRef = useRef<HTMLDivElement | null>(null);
  const [tooltip, setTooltip] = useState<ActiveThumbTooltip | null>(null);
  const [tooltipPos, setTooltipPos] = useState<WingTooltipPosition | null>(null);

  axisLabelsRef.current = extractAxisLabels(figure?.layout);

  // 保留缩略图悬停读数交互，但在移出卡片或点击打开完整弹窗时立刻清理侧翼提示与 Plotly hover 状态，
  // 避免关闭预览弹窗或滚动页面后卡片上残留悬停提示框。
  const clearHover = useCallback(() => {
    setTooltip(null);
    setTooltipPos(null);
    const el = renderedRef.current;
    const unhover = plotlyRef.current?.Fx?.unhover;
    if (!el || typeof unhover !== "function") return;
    try {
      unhover(el);
    } catch {
      /* ignore */
    }
  }, []);

  // previewUrl 变更时清掉旧 figure 与失败状态，避免切换产物后继续渲染上一张图；
  // 同一 previewUrl 进出视口时直接复用已缓存的 figure，不重复请求。
  useEffect(() => {
    if (loadedUrlRef.current !== null && loadedUrlRef.current !== previewUrl) {
      loadedUrlRef.current = null;
      renderedRef.current = null;
      setFigure(null);
      setFailed(false);
      setFallbackFailed(false);
      setTooltip(null);
      setTooltipPos(null);
    }
    if (!inView) return;
    if (loadedUrlRef.current === previewUrl) return;
    let disposed = false;
    const controller = new AbortController();
    (async () => {
      try {
        const jsonUrl = previewUrl.replace(/\/preview$/, "/plotly-json");
        const fig = await fetchJsonWithTimeout<FigureShape>(jsonUrl, 12_000, {
          signal: controller.signal,
        });
        if (!disposed) {
          loadedUrlRef.current = previewUrl;
          setFigure(fig);
        }
      } catch {
        if (!disposed) setFailed(true);
      }
    })();
    return () => {
      disposed = true;
      controller.abort();
    };
  }, [previewUrl, inView]);

  useEffect(() => {
    const observer = new MutationObserver(() => {
      setTheme(document.documentElement.dataset.theme === "dark");
    });
    observer.observe(document.documentElement, { attributes: true, attributeFilter: ["data-theme"] });
    return () => observer.disconnect();
  }, []);

  // 滚动或窗口尺寸变化时立即收起侧翼提示，避免浮窗与原缩略图脱节
  useEffect(() => {
    if (!tooltip) return;
    const dismiss = () => {
      setTooltip(null);
      setTooltipPos(null);
    };
    window.addEventListener("scroll", dismiss, { capture: true, passive: true });
    window.addEventListener("resize", dismiss, { passive: true });
    return () => {
      window.removeEventListener("scroll", dismiss, true);
      window.removeEventListener("resize", dismiss);
    };
  }, [tooltip]);

  // 渲染前同步测量实际提示卡宽高与缩略画布位置，停靠到零遮挡侧翼（overlapW = 0）
  useLayoutEffect(() => {
    if (!tooltip) {
      setTooltipPos(null);
      return;
    }
    const host = containerRef.current;
    if (!host) return;
    const hostRect = host.getBoundingClientRect();
    const tipRect = tooltipRef.current?.getBoundingClientRect();
    const tipSize =
      tipRect && tipRect.width > 0 && tipRect.height > 0
        ? { width: tipRect.width, height: tipRect.height }
        : DEFAULT_TOOLTIP_SIZE;
    setTooltipPos(
      computeSideWingPosition({
        hostRect,
        tipSize,
        anchorY: tooltip.anchorY,
        viewport: { width: window.innerWidth, height: window.innerHeight },
      }),
    );
  }, [tooltip, theme, containerRef]);

  // 渲染 / 换肤 / 释放：figure 就绪且在视口内 → newPlot（首次）或
  // react（主题切换，保留悬停状态）；离开视口 → purge 释放实例。
  useEffect(() => {
    if (!figure || failed || !inView) {
      setTooltip(null);
      setTooltipPos(null);
      if (!inView && renderedRef.current) {
        renderedRef.current = null;
        void import("plotly.js-dist-min")
          .then((m) => {
            const el = containerRef.current;
            if (el) m.default.purge(el);
          })
          .catch(() => {});
      }
      return;
    }
    let disposed = false;
    let boundEl: PlotlyGraphElement | null = null;
    const handleHover = (event: PlotlyHoverEvent) => {
      if (disposed || !boundEl) return;
      const content = buildPlotlyThumbTooltip(event, {
        calcdata: boundEl.calcdata,
        axisLabels: axisLabelsRef.current,
      });
      if (!content) {
        setTooltip(null);
        return;
      }
      const hostRect = boundEl.getBoundingClientRect();
      const anchorY = resolveHoverAnchorY(event, hostRect);
      setTooltip({ content, anchorY });
    };
    const handleUnhover = () => {
      if (disposed) return;
      setTooltip(null);
      setTooltipPos(null);
    };

    (async () => {
      try {
        const Plotly = (await import("plotly.js-dist-min")).default;
        plotlyRef.current = Plotly as unknown as { Fx?: { unhover?: (el: HTMLElement) => void } };
        const el = containerRef.current as PlotlyGraphElement | null;
        if (disposed || !el) return;
        const { data, layout } = simplifyPlotlyForThumb(figure, theme);
        if (renderedRef.current) {
          // 主题切换：保留数据与交互状态，仅更新主题色
          await Plotly.react(renderedRef.current, data, layout, PLOTLY_CONFIG);
        } else {
          await Plotly.newPlot(el, data, layout, PLOTLY_CONFIG);
          renderedRef.current = el;
        }
        if (disposed) return;
        const target = renderedRef.current ?? el;
        boundEl = target;
        if (typeof target.on === "function") {
          target.on("plotly_hover", handleHover);
          target.on("plotly_unhover", handleUnhover);
        }
      } catch {
        if (!disposed) setFailed(true);
      }
    })();
    return () => {
      disposed = true;
      if (boundEl && typeof boundEl.removeListener === "function") {
        boundEl.removeListener("plotly_hover", handleHover);
        boundEl.removeListener("plotly_unhover", handleUnhover);
      }
    };
  }, [figure, theme, failed, inView, containerRef]);

  // 容器尺寸变化（卡片网格重排/窗口缩放）时让 plotly 跟随
  useEffect(() => {
    if (!figure || failed) return;
    const el = containerRef.current;
    if (!el) return;
    let lastWidth = 0;
    const observer = new ResizeObserver(() => {
      if (!renderedRef.current) return;
      const width = el.clientWidth;
      if (width < 1 || Math.abs(width - lastWidth) < 1) return;
      lastWidth = width;
      void import("plotly.js-dist-min")
        .then((m) => m.default.Plots.resize(renderedRef.current as HTMLElement))
        .catch(() => {});
    });
    observer.observe(el);
    return () => observer.disconnect();
  }, [figure, failed, containerRef]);

  // 卸载时 purge，避免跨组件复用同一 DOM 产生残留
  useEffect(() => {
    return () => {
      const el = renderedRef.current;
      if (!el) return;
      void import("plotly.js-dist-min")
        .then((m) => m.default.purge(el))
        .catch(() => {});
    };
  }, []);

  if (failed) {
    if (fallbackSrc && !fallbackFailed) {
      return (
        <AuthImage
          src={fallbackSrc}
          alt={alt}
          loading="lazy"
          onError={() => setFallbackFailed(true)}
        />
      );
    }
    const { Icon } = pickChartIcon(alt);
    return (
      <div className="echart-thumb-fallback">
        <Icon size={26} />
        <small>点击查看交互图</small>
      </div>
    );
  }
  const initialHostRect = tooltip ? containerRef.current?.getBoundingClientRect() : undefined;
  const fallbackPosition =
    tooltip && initialHostRect
      ? computeSideWingPosition({
          hostRect: initialHostRect,
          tipSize: DEFAULT_TOOLTIP_SIZE,
          anchorY: tooltip.anchorY,
          viewport: { width: window.innerWidth, height: window.innerHeight },
        })
      : null;
  const activePos = tooltipPos ?? fallbackPosition;

  return (
    <>
      <div
        ref={containerRef}
        className="plotly-thumb"
        role="img"
        aria-label={alt}
        onMouseLeave={clearHover}
        onClickCapture={clearHover}
      />
      {tooltip &&
        activePos &&
        typeof document !== "undefined" &&
        createPortal(
          <div
            ref={tooltipRef}
            className="plotly-thumb-tooltip"
            role="tooltip"
            data-placement={activePos.placement}
            style={{ left: `${Math.round(activePos.left)}px`, top: `${Math.round(activePos.top)}px` }}
          >
            <div className="plotly-thumb-tooltip-head">
              {tooltip.content.color && (
                <span
                  className="plotly-thumb-tooltip-dot"
                  style={{ backgroundColor: tooltip.content.color }}
                  aria-hidden="true"
                />
              )}
              <span className="plotly-thumb-tooltip-title">{tooltip.content.title}</span>
            </div>
            {tooltip.content.subtitle && (
              <div className="plotly-thumb-tooltip-sub">{tooltip.content.subtitle}</div>
            )}
            {tooltip.content.rows.length > 0 && (
              <div className="plotly-thumb-tooltip-rows">
                {tooltip.content.rows.map((row, idx) => (
                  <div className="plotly-thumb-tooltip-row" key={`${row.label}-${idx}`}>
                    {row.label && <span className="plotly-thumb-tooltip-key">{row.label}</span>}
                    <span className="plotly-thumb-tooltip-val">{row.value}</span>
                  </div>
                ))}
              </div>
            )}
          </div>,
          document.body,
        )}
    </>
  );
});

export default PlotlyThumb;

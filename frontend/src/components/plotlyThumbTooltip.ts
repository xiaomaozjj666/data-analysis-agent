import { asRecord } from "./densityThumb";

export interface PlotlyHoverBBox {
  x0?: number;
  x1?: number;
  y0?: number;
  y1?: number;
}

export interface PlotlyHoverPoint {
  curveNumber?: number;
  pointNumber?: number | number[];
  pointIndex?: number | number[];
  hoverOnBox?: boolean;
  x?: unknown;
  y?: unknown;
  z?: unknown;
  r?: unknown;
  theta?: unknown;
  lat?: unknown;
  lon?: unknown;
  location?: unknown;
  label?: unknown;
  parent?: unknown;
  value?: unknown;
  v?: unknown;
  percent?: unknown;
  percentInitial?: unknown;
  percentPrevious?: unknown;
  percentTotal?: unknown;
  percentRoot?: unknown;
  percentParent?: unknown;
  open?: unknown;
  high?: unknown;
  low?: unknown;
  close?: unknown;
  initial?: unknown;
  delta?: unknown;
  final?: unknown;
  measure?: unknown;
  min?: unknown;
  lowerfence?: unknown;
  lf?: unknown;
  q1?: unknown;
  median?: unknown;
  med?: unknown;
  mean?: unknown;
  q3?: unknown;
  upperfence?: unknown;
  uf?: unknown;
  max?: unknown;
  text?: unknown;
  hovertext?: unknown;
  xLabel?: unknown;
  yLabel?: unknown;
  color?: unknown;
  "marker.color"?: unknown;
  customdata?: unknown;
  source?: unknown;
  target?: unknown;
  xPixel?: number;
  yPixel?: number;
  bbox?: PlotlyHoverBBox;
  data?: Record<string, unknown>;
  fullData?: Record<string, unknown>;
  trace?: Record<string, unknown>;
}

export interface PlotlyHoverEvent {
  points?: PlotlyHoverPoint[];
  event?: { clientX?: number; clientY?: number } | null;
}

export interface PlotlyAxisLabels {
  x?: string;
  y?: string;
  z?: string;
}

export interface PlotlyTooltipRow {
  label: string;
  value: string;
}

export interface PlotlyTooltipContent {
  title: string;
  subtitle?: string;
  color?: string;
  rows: PlotlyTooltipRow[];
}

export interface WingRect {
  left: number;
  right: number;
  top: number;
  bottom: number;
  width: number;
  height: number;
}

export type WingPlacement = "right" | "left" | "top" | "bottom" | "fallback";

export interface WingTooltipPosition {
  left: number;
  top: number;
  placement: WingPlacement;
}

interface BoxStats {
  min?: number;
  lowerfence?: number;
  q1?: number;
  median?: number;
  mean?: number;
  q3?: number;
  upperfence?: number;
  max?: number;
}

const DEFAULT_TRACE_NAME_RE = /^trace\s+\d+$/i;
const CSS_COLOR_RE = /^(?:#(?:[0-9a-f]{3}|[0-9a-f]{4}|[0-9a-f]{6}|[0-9a-f]{8})|rgba?\([^)]+\)|hsla?\([^)]+\)|[a-z]{3,20})$/i;
const STAT_TEXT_RE = /\b(min|lower\s*fence|q1|median|mean|q3|upper\s*fence|max)\s*[:：]\s*([+\-\u2212]?\d[\d,]*(?:\.\d+)?(?:[eE][+-]?\d+)?[kKmMbB]?)/gi;

function isFiniteNumber(value: unknown): value is number {
  return typeof value === "number" && Number.isFinite(value);
}

function trimFixed(value: number, digits: number): string {
  return value.toFixed(digits).replace(/\.0+$/, "").replace(/(\.\d*?[1-9])0+$/, "$1");
}

function addThousands(raw: string): string {
  const [intPart, fracPart] = raw.split(".");
  const sign = intPart.startsWith("-") ? "-" : "";
  const digits = sign ? intPart.slice(1) : intPart;
  const grouped = digits.replace(/\B(?=(\d{3})+(?!\d))/g, ",");
  return fracPart !== undefined ? `${sign}${grouped}.${fracPart}` : `${sign}${grouped}`;
}

/** 将有限数值格式化为适合 200px 侧翼提示卡阅读的紧凑数字。 */
export function formatPlotlyNumber(value: unknown): string {
  if (!isFiniteNumber(value)) return "";
  if (Object.is(value, -0) || value === 0) return "0";
  const abs = Math.abs(value);
  if (abs >= 1e8) return `${trimFixed(value / 1e8, 2)}亿`;
  if (abs >= 1e5) return `${trimFixed(value / 1e4, 1)}万`;
  if (abs >= 1000) return addThousands(trimFixed(value, 1));
  if (abs >= 1) return trimFixed(value, 2);
  if (abs >= 0.01) return trimFixed(value, 3);
  return value.toExponential(2);
}

function formatPercent(value: unknown): string {
  if (!isFiniteNumber(value)) return "";
  const pct = Math.abs(value) <= 1.0001 ? value * 100 : value;
  return `${trimFixed(pct, 1)}%`;
}

function stripHtmlTags(raw: string): string {
  return raw
    .replace(/<extra>[\s\S]*?<\/extra>/gi, "")
    .replace(/<br\s*\/?>/gi, "\n")
    .replace(/<[^>]+>/g, "")
    .replace(/&nbsp;/gi, " ")
    .replace(/&amp;/gi, "&")
    .replace(/&lt;/gi, "<")
    .replace(/&gt;/gi, ">")
    .replace(/\r\n?/g, "\n")
    .trim();
}

function truncateText(text: string, maxLen: number): string {
  const cleaned = text.replace(/\s+/g, " ").trim();
  if (cleaned.length <= maxLen) return cleaned;
  return `${cleaned.slice(0, Math.max(1, maxLen - 1)).trimEnd()}…`;
}

function cleanTraceName(raw: unknown): string {
  if (typeof raw !== "string") return "";
  const text = stripHtmlTags(raw).replace(/\s+/g, " ").trim();
  if (!text || DEFAULT_TRACE_NAME_RE.test(text)) return "";
  return truncateText(text, 28);
}

function formatScalar(value: unknown): string {
  if (isFiniteNumber(value)) return formatPlotlyNumber(value);
  if (typeof value === "string") {
    const cleaned = stripHtmlTags(value).replace(/\s+/g, " ").trim();
    return truncateText(cleaned, 28);
  }
  return "";
}

function cleanAxisTitle(axis: unknown): string | undefined {
  const rec = asRecord(axis);
  if (!rec) return undefined;
  const rawTitle = rec.title;
  const text =
    typeof rawTitle === "string"
      ? rawTitle
      : typeof asRecord(rawTitle)?.text === "string"
        ? (asRecord(rawTitle)?.text as string)
        : "";
  if (!text) return undefined;
  const stripped = stripHtmlTags(text).replace(/\s+/g, " ").trim();
  if (!stripped) return undefined;
  // 去掉冗长的括号单位/说明（如 "端到端延迟（ms，对数刻度）" -> "端到端延迟"）
  const base = stripped.split(/[（(]/)[0]?.trim() || stripped;
  return truncateText(base, 10);
}

/** 从原始 figure.layout 提取简短轴名，供缩略图侧翼提示卡复用。 */
export function extractAxisLabels(layout?: Record<string, unknown>): PlotlyAxisLabels {
  if (!layout || typeof layout !== "object") return {};
  const scene = asRecord(layout.scene);
  return {
    x: cleanAxisTitle(scene?.xaxis) ?? cleanAxisTitle(layout.xaxis),
    y: cleanAxisTitle(scene?.yaxis) ?? cleanAxisTitle(layout.yaxis),
    z: cleanAxisTitle(scene?.zaxis) ?? cleanAxisTitle(layout.zaxis),
  };
}

function pickCssColor(candidate: unknown): string | undefined {
  if (typeof candidate !== "string") return undefined;
  const trimmed = candidate.trim();
  if (!trimmed || trimmed === "transparent" || trimmed === "rgba(0,0,0,0)") return undefined;
  return CSS_COLOR_RE.test(trimmed) ? trimmed : undefined;
}

function pickPointIndexedColor(source: unknown, pointNumber: unknown): unknown {
  if (Array.isArray(source) && typeof pointNumber === "number" && Number.isInteger(pointNumber)) {
    return source[pointNumber];
  }
  return source;
}

function extractPointColor(pt: PlotlyHoverPoint): string | undefined {
  const fullData = asRecord(pt.fullData);
  const data = asRecord(pt.data);
  const fullMarker = asRecord(fullData?.marker);
  const fullLine = asRecord(fullData?.line);
  const dataMarker = asRecord(data?.marker);
  const dataLine = asRecord(data?.line);
  const candidates: unknown[] = [
    pt.color,
    pt["marker.color"],
    fullLine?.color,
    pickPointIndexedColor(fullMarker?.color, pt.pointNumber),
    fullData?.fillcolor,
    dataLine?.color,
    pickPointIndexedColor(dataMarker?.color, pt.pointNumber),
    data?.fillcolor,
  ];
  for (const candidate of candidates) {
    const color = pickCssColor(candidate);
    if (color) return color;
  }
  return undefined;
}

function getTraceType(pt: PlotlyHoverPoint): string {
  const raw = pt.data?.type ?? pt.fullData?.type ?? pt.trace?.type;
  return typeof raw === "string" ? raw.toLowerCase() : "";
}

function getTraceName(pt: PlotlyHoverPoint): string {
  return cleanTraceName(pt.data?.name ?? pt.fullData?.name ?? pt.trace?.name);
}

function getOrientation(pt: PlotlyHoverPoint): "h" | "v" {
  const raw = pt.data?.orientation ?? pt.fullData?.orientation;
  return raw === "h" ? "h" : "v";
}

function parseStatNumber(token: string): number | undefined {
  const normalized = token.replace(/−/g, "-").replace(/,/g, "").trim();
  const suffix = normalized.slice(-1).toLowerCase();
  const mult = suffix === "k" ? 1e3 : suffix === "m" ? 1e6 : suffix === "b" ? 1e9 : 1;
  const numPart = mult === 1 ? normalized : normalized.slice(0, -1);
  const parsed = Number(numPart);
  return Number.isFinite(parsed) ? parsed * mult : undefined;
}

function assignStatKey(stats: BoxStats, key: string, value: number): void {
  const k = key.toLowerCase().replace(/\s+/g, "");
  if (k === "min") stats.min = value;
  else if (k === "lowerfence" || k === "lf") stats.lowerfence = value;
  else if (k === "q1") stats.q1 = value;
  else if (k === "median" || k === "med") stats.median = value;
  else if (k === "mean") stats.mean = value;
  else if (k === "q3") stats.q3 = value;
  else if (k === "upperfence" || k === "uf") stats.upperfence = value;
  else if (k === "max") stats.max = value;
}

function extractExplicitBoxStats(points: PlotlyHoverPoint[]): BoxStats {
  const stats: BoxStats = {};
  for (const pt of points) {
    const keyPairs: Array<[keyof BoxStats, unknown]> = [
      ["min", pt.min],
      ["lowerfence", pt.lowerfence ?? pt.lf],
      ["q1", pt.q1],
      ["median", pt.median ?? pt.med],
      ["mean", pt.mean],
      ["q3", pt.q3],
      ["upperfence", pt.upperfence ?? pt.uf],
      ["max", pt.max],
    ];
    for (const [key, raw] of keyPairs) {
      if (isFiniteNumber(raw)) stats[key] = raw;
    }
    for (const textField of [pt.hovertext, pt.text, pt.yLabel, pt.xLabel, pt.label]) {
      if (typeof textField !== "string") continue;
      const cleaned = stripHtmlTags(textField);
      STAT_TEXT_RE.lastIndex = 0;
      let match: RegExpExecArray | null;
      while ((match = STAT_TEXT_RE.exec(cleaned)) !== null) {
        const parsed = parseStatNumber(match[2]);
        if (parsed !== undefined) assignStatKey(stats, match[1], parsed);
      }
    }
  }
  return stats;
}

function hasSummaryStats(stats: BoxStats): boolean {
  return (
    isFiniteNumber(stats.median) ||
    (isFiniteNumber(stats.q1) && isFiniteNumber(stats.q3)) ||
    (isFiniteNumber(stats.min) && isFiniteNumber(stats.max)) ||
    (isFiniteNumber(stats.lowerfence) && isFiniteNumber(stats.upperfence))
  );
}

function readBoxStatsFromCalcdata(
  calcdata: unknown[] | undefined,
  pt: PlotlyHoverPoint,
  valueAxisValues: number[],
): BoxStats | null {
  if (!Array.isArray(calcdata) || typeof pt.curveNumber !== "number") return null;
  const traceCd = calcdata[pt.curveNumber];
  if (!Array.isArray(traceCd) || traceCd.length === 0) return null;

  const idx = typeof pt.pointNumber === "number" ? pt.pointNumber : 0;
  const candidate =
    asRecord(traceCd[idx]) ?? (traceCd.length === 1 ? asRecord(traceCd[0]) : null);
  if (!candidate) return null;

  const stats: BoxStats = {};
  if (isFiniteNumber(candidate.min)) stats.min = candidate.min;
  if (isFiniteNumber(candidate.lf)) stats.lowerfence = candidate.lf;
  if (isFiniteNumber(candidate.q1)) stats.q1 = candidate.q1;
  if (isFiniteNumber(candidate.med)) stats.median = candidate.med;
  if (isFiniteNumber(candidate.mean)) stats.mean = candidate.mean;
  if (isFiniteNumber(candidate.q3)) stats.q3 = candidate.q3;
  if (isFiniteNumber(candidate.uf)) stats.upperfence = candidate.uf;
  if (isFiniteNumber(candidate.max)) stats.max = candidate.max;
  if (!hasSummaryStats(stats)) return null;

  // 若事件点带回了一组数值，校验 calcdata 中位值与事件点一致（防止多分类索引错位）
  if (valueAxisValues.length > 0 && isFiniteNumber(stats.median)) {
    const tol = Math.max(1e-6, Math.abs(stats.median) * 1e-4);
    const matchesAny = valueAxisValues.some((v) => Math.abs(v - stats.median!) <= tol);
    if (!matchesAny && traceCd.length > 1) {
      for (const item of traceCd) {
        const rec = asRecord(item);
        if (rec && isFiniteNumber(rec.med) && valueAxisValues.some((v) => Math.abs(v - (rec.med as number)) <= Math.max(1e-6, Math.abs(rec.med as number) * 1e-4))) {
          return {
            min: isFiniteNumber(rec.min) ? rec.min : undefined,
            lowerfence: isFiniteNumber(rec.lf) ? rec.lf : undefined,
            q1: isFiniteNumber(rec.q1) ? rec.q1 : undefined,
            median: rec.med,
            mean: isFiniteNumber(rec.mean) ? rec.mean : undefined,
            q3: isFiniteNumber(rec.q3) ? rec.q3 : undefined,
            upperfence: isFiniteNumber(rec.uf) ? rec.uf : undefined,
            max: isFiniteNumber(rec.max) ? rec.max : undefined,
          };
        }
      }
      return null;
    }
  }
  return stats;
}

function inferBoxStatsFromValues(values: number[], traceType: string): BoxStats {
  const sorted = [...values].sort((a, b) => a - b);
  const n = sorted.length;
  if (n === 0) return {};
  if (n === 1) return { median: sorted[0] };
  if (n === 2) return { min: sorted[0], max: sorted[1] };

  // Plotly box 标准 7 点序列：[min, lower fence, q1, median, q3, upper fence, max]
  if (traceType === "box" && n === 7) {
    return {
      min: sorted[0],
      lowerfence: sorted[1],
      q1: sorted[2],
      median: sorted[3],
      q3: sorted[4],
      upperfence: sorted[5],
      max: sorted[6],
    };
  }
  // 5 点箱线（无离群点或 min==lf & max==uf 去重后）：[min, q1, median, q3, max]
  if (n === 5) {
    return {
      min: sorted[0],
      q1: sorted[1],
      median: sorted[2],
      q3: sorted[3],
      max: sorted[4],
    };
  }
  // 6 点箱线（例如 min==lf 或含 mean）：取首尾为 min/max，四分位按位置估计
  if (n === 6) {
    return {
      min: sorted[0],
      q1: sorted[1],
      median: sorted[3],
      q3: sorted[4],
      max: sorted[5],
    };
  }
  // 其余多点情况（含 violin 带 KDE 点或带 mean/sd）：按稳健分位提取
  return {
    min: sorted[0],
    q1: sorted[Math.floor((n - 1) * 0.25)],
    median: sorted[Math.floor((n - 1) * 0.5)],
    q3: sorted[Math.floor((n - 1) * 0.75)],
    max: sorted[n - 1],
  };
}

function formatRange(low: number, high: number): string {
  const sep = high < 0 ? " ~ " : " – ";
  return `${formatPlotlyNumber(low)}${sep}${formatPlotlyNumber(high)}`;
}

function buildBoxOrViolinTooltip(
  points: PlotlyHoverPoint[],
  calcdata?: unknown[],
): PlotlyTooltipContent | null {
  const primary = points[0];
  const traceType = getTraceType(primary);
  const isHorizontal = getOrientation(primary) === "h";
  const categoryKey = isHorizontal ? "y" : "x";
  const valueKey = isHorizontal ? "x" : "y";

  const category = formatScalar(primary[categoryKey]);
  const traceName = getTraceName(primary);
  const color = extractPointColor(primary);

  // 同组聚合：仅合并属于同一条 trace + 同一分类的统计点
  const groupPoints = points.filter((pt) => {
    if (pt.curveNumber !== primary.curveNumber) return false;
    const ptCat = formatScalar(pt[categoryKey]);
    return !category || !ptCat || ptCat === category;
  });

  const title = category || traceName || (traceType === "violin" ? "小提琴分布" : "箱线分布");
  const subtitle = traceName && traceName !== title ? traceName : undefined;

  const valueAxisValues = groupPoints
    .map((pt) => pt[valueKey])
    .filter(isFiniteNumber);

  const explicitStats = extractExplicitBoxStats(groupPoints);
  const isSummaryHover =
    groupPoints.length >= 2 ||
    primary.hoverOnBox === true ||
    hasSummaryStats(explicitStats);

  // 单个离群点/样本点悬停（非箱体统计爆发）
  if (!isSummaryHover) {
    const val = primary[valueKey];
    if (!isFiniteNumber(val)) return null;
    const rows: PlotlyTooltipRow[] = [{ label: "样本点", value: formatPlotlyNumber(val) }];
    const extraText = typeof primary.hovertext === "string"
      ? stripHtmlTags(primary.hovertext)
      : typeof primary.text === "string"
        ? stripHtmlTags(primary.text)
        : "";
    if (extraText && extraText !== title && extraText !== subtitle) {
      rows.push({ label: "标签", value: truncateText(extraText, 24) });
    }
    return { title, subtitle, color, rows };
  }

  // 合并箱线/小提琴多统计点为一张紧凑卡片（绝不出现 6-7 个旋转黑框）
  const cdStats = readBoxStatsFromCalcdata(calcdata, primary, valueAxisValues);
  const inferred = inferBoxStatsFromValues(valueAxisValues, traceType);
  const stats: BoxStats = {
    min: explicitStats.min ?? cdStats?.min ?? inferred.min,
    lowerfence: explicitStats.lowerfence ?? cdStats?.lowerfence ?? inferred.lowerfence,
    q1: explicitStats.q1 ?? cdStats?.q1 ?? inferred.q1,
    median: explicitStats.median ?? cdStats?.median ?? inferred.median,
    mean: explicitStats.mean ?? cdStats?.mean,
    q3: explicitStats.q3 ?? cdStats?.q3 ?? inferred.q3,
    upperfence: explicitStats.upperfence ?? cdStats?.upperfence ?? inferred.upperfence,
    max: explicitStats.max ?? cdStats?.max ?? inferred.max,
  };

  const rows: PlotlyTooltipRow[] = [];
  if (isFiniteNumber(stats.median)) {
    rows.push({ label: "中位", value: formatPlotlyNumber(stats.median) });
  }
  if (isFiniteNumber(stats.q1) && isFiniteNumber(stats.q3)) {
    rows.push({
      label: "Q1–Q3",
      value: formatRange(stats.q1, stats.q3),
    });
  }
  const lowBound = isFiniteNumber(stats.min) ? stats.min : stats.lowerfence;
  const highBound = isFiniteNumber(stats.max) ? stats.max : stats.upperfence;
  if (isFiniteNumber(lowBound) && isFiniteNumber(highBound)) {
    rows.push({
      label: "范围",
      value: formatRange(lowBound, highBound),
    });
  }
  if (
    isFiniteNumber(stats.mean) &&
    rows.length < 4 &&
    (traceType === "violin" || isFiniteNumber(explicitStats.mean))
  ) {
    rows.push({ label: "均值", value: formatPlotlyNumber(stats.mean) });
  }
  if (rows.length === 0) return null;
  return { title, subtitle, color, rows };
}

function buildCandlestickTooltip(pt: PlotlyHoverPoint): PlotlyTooltipContent | null {
  const open = formatPlotlyNumber(pt.open);
  const close = formatPlotlyNumber(pt.close);
  const high = formatPlotlyNumber(pt.high);
  const low = formatPlotlyNumber(pt.low);
  if (!open && !close && !high && !low) return null;
  const dateStr = formatScalar(pt.x);
  const traceName = getTraceName(pt);
  const rows: PlotlyTooltipRow[] = [];
  if (open || close) rows.push({ label: "开 / 收", value: `${open || "-"} / ${close || "-"}` });
  if (high || low) rows.push({ label: "高 / 低", value: `${high || "-"} / ${low || "-"}` });
  return {
    title: dateStr || traceName || "K 线",
    subtitle: dateStr && traceName ? traceName : undefined,
    color: extractPointColor(pt),
    rows,
  };
}

function buildSankeyTooltip(pt: PlotlyHoverPoint): PlotlyTooltipContent | null {
  const source = asRecord(pt.source);
  const target = asRecord(pt.target);
  const value = formatPlotlyNumber(pt.value);
  const color = extractPointColor(pt);
  if (source && target) {
    const srcLabel = formatScalar(source.label) || "起点";
    const dstLabel = formatScalar(target.label) || "终点";
    const combined = `${srcLabel} → ${dstLabel}`;
    const rows = value ? [{ label: "流量", value }] : [];
    // 短流向单行呈现；长流向（如带金额后缀的供应链节点）拆分到 title + subtitle，避免 30 字截断。
    if (combined.length <= 24) {
      return { title: combined, color, rows };
    }
    return {
      title: srcLabel,
      subtitle: `→ ${dstLabel}`,
      color,
      rows,
    };
  }
  const label = formatScalar(pt.label) || getTraceName(pt);
  if (!label && !value) return null;
  return {
    title: label || "节点",
    color,
    rows: value ? [{ label: "合计", value }] : [],
  };
}

function buildPieTooltip(pt: PlotlyHoverPoint): PlotlyTooltipContent | null {
  const label = formatScalar(pt.label);
  const traceName = getTraceName(pt);
  const val = formatPlotlyNumber(pt.value ?? pt.v);
  const pct = formatPercent(pt.percent);
  const rows: PlotlyTooltipRow[] = [];
  if (val) rows.push({ label: "数值", value: val });
  if (pct) rows.push({ label: "占比", value: pct });
  if (!label && rows.length === 0) return null;
  return {
    title: label || traceName || "占比",
    subtitle: label && traceName && traceName !== label ? traceName : undefined,
    color: extractPointColor(pt),
    rows,
  };
}

function buildHierarchyTooltip(pt: PlotlyHoverPoint): PlotlyTooltipContent | null {
  const label = formatScalar(pt.label);
  const parent = formatScalar(pt.parent);
  const traceName = getTraceName(pt);
  const val = formatPlotlyNumber(pt.value);
  const pct = formatPercent(pt.percentRoot ?? pt.percentParent);
  const rows: PlotlyTooltipRow[] = [];
  if (val) rows.push({ label: "数值", value: val });
  if (pct) rows.push({ label: "占比", value: pct });
  if (!label && rows.length === 0) return null;
  return {
    title: label || traceName || "层级项",
    subtitle: parent && parent !== label ? parent : undefined,
    color: extractPointColor(pt),
    rows,
  };
}

function buildFunnelTooltip(pt: PlotlyHoverPoint): PlotlyTooltipContent | null {
  const isHorizontal = getOrientation(pt) === "h" || (typeof pt.y === "string" && isFiniteNumber(pt.x));
  const stage = formatScalar(isHorizontal ? pt.y : pt.x);
  const count = formatPlotlyNumber(isHorizontal ? pt.x : pt.y);
  const traceName = getTraceName(pt);
  const rows: PlotlyTooltipRow[] = [];
  if (count) rows.push({ label: "数量", value: count });
  const initPct = formatPercent(pt.percentInitial);
  if (initPct) rows.push({ label: "较首步", value: initPct });
  const prevPct = formatPercent(pt.percentPrevious);
  if (prevPct && prevPct !== initPct) rows.push({ label: "较上步", value: prevPct });
  if (!stage && rows.length === 0) return null;
  return {
    title: stage || traceName || "漏斗阶段",
    subtitle: stage && traceName && traceName !== stage ? traceName : undefined,
    color: extractPointColor(pt),
    rows,
  };
}

function buildWaterfallTooltip(pt: PlotlyHoverPoint): PlotlyTooltipContent | null {
  const isHorizontal = getOrientation(pt) === "h";
  const stage = formatScalar(isHorizontal ? pt.y : pt.x);
  const traceName = getTraceName(pt);
  const rows: PlotlyTooltipRow[] = [];
  const measure = typeof pt.measure === "string" ? pt.measure : "";
  if (isFiniteNumber(pt.delta)) {
    const sign = measure === "relative" && pt.delta > 0 ? "+" : "";
    rows.push({
      label: measure === "relative" ? "变动" : "数值",
      value: `${sign}${formatPlotlyNumber(pt.delta)}`,
    });
  } else {
    const fallbackVal = formatPlotlyNumber(isHorizontal ? pt.x : pt.y);
    if (fallbackVal) rows.push({ label: "数值", value: fallbackVal });
  }
  if (isFiniteNumber(pt.final) && (!isFiniteNumber(pt.delta) || Math.abs(pt.final - pt.delta) > 1e-9)) {
    rows.push({ label: "累计", value: formatPlotlyNumber(pt.final) });
  }
  if (!stage && rows.length === 0) return null;
  return {
    title: stage || traceName || "瀑布项",
    subtitle: stage && traceName && traceName !== stage ? traceName : undefined,
    color: extractPointColor(pt),
    rows,
  };
}

function buildHeatmapTooltip(
  pt: PlotlyHoverPoint,
  axisLabels?: PlotlyAxisLabels,
): PlotlyTooltipContent | null {
  const traceName = getTraceName(pt);
  const color = extractPointColor(pt);
  // 密度视图热力图：customdata = [x0, x1, y0, y1, count, pct]
  const hovertemplate = typeof pt.data?.hovertemplate === "string" ? pt.data.hovertemplate : "";
  if (Array.isArray(pt.customdata) && pt.customdata.length >= 5 && hovertemplate.includes("记录数")) {
    const [x0, x1, y0, y1, count] = pt.customdata;
    const rows: PlotlyTooltipRow[] = [];
    if (isFiniteNumber(count)) rows.push({ label: "记录数", value: formatPlotlyNumber(count) });
    if (isFiniteNumber(x0) && isFiniteNumber(x1)) {
      rows.push({
        label: axisLabels?.x || "X",
        value: `${formatPlotlyNumber(x0)} ~ ${formatPlotlyNumber(x1)}`,
      });
    }
    if (isFiniteNumber(y0) && isFiniteNumber(y1)) {
      rows.push({
        label: axisLabels?.y || "Y",
        value: `${formatPlotlyNumber(y0)} ~ ${formatPlotlyNumber(y1)}`,
      });
    }
    if (rows.length > 0) {
      return { title: traceName || "密度格", color, rows };
    }
  }

  const xStr = formatScalar(pt.x);
  const yStr = formatScalar(pt.y);
  const title = yStr && xStr ? truncateText(`${yStr} · ${xStr}`, 30) : yStr || xStr || traceName || "热力格";
  const textVal = typeof pt.text === "string" ? stripHtmlTags(pt.text).trim() : "";
  const zVal = formatPlotlyNumber(pt.z);
  const valueStr = textVal || zVal;
  if (!valueStr && !xStr && !yStr) return null;
  return {
    title,
    subtitle: traceName && traceName !== title ? traceName : undefined,
    color,
    rows: valueStr ? [{ label: "数值", value: truncateText(valueStr, 22) }] : [],
  };
}

function buildPolarTooltip(pt: PlotlyHoverPoint): PlotlyTooltipContent | null {
  const theta = formatScalar(pt.theta);
  const r = formatPlotlyNumber(pt.r);
  const traceName = getTraceName(pt);
  const rows: PlotlyTooltipRow[] = [];
  if (theta && traceName) rows.push({ label: "方向", value: theta });
  if (r) rows.push({ label: "数值", value: r });
  if (!theta && !r && !traceName) return null;
  return {
    title: traceName || theta || "极坐标",
    color: extractPointColor(pt),
    rows,
  };
}

function buildGeoTooltip(pt: PlotlyHoverPoint): PlotlyTooltipContent | null {
  const rawLabel =
    typeof pt.hovertext === "string" && pt.hovertext.trim()
      ? stripHtmlTags(pt.hovertext)
      : typeof pt.text === "string" && pt.text.trim()
        ? stripHtmlTags(pt.text)
        : formatScalar(pt.location);
  const label = truncateText(rawLabel.split("\n")[0] ?? "", 28);
  const traceName = getTraceName(pt);
  const rows: PlotlyTooltipRow[] = [];
  if (isFiniteNumber(pt.z)) {
    rows.push({ label: "数值", value: formatPlotlyNumber(pt.z) });
  } else if (isFiniteNumber(pt["marker.color"])) {
    rows.push({ label: "指标", value: formatPlotlyNumber(pt["marker.color"]) });
  }
  if (isFiniteNumber(pt.lat) && isFiniteNumber(pt.lon)) {
    rows.push({
      label: "坐标",
      value: `${pt.lat.toFixed(1)}°, ${pt.lon.toFixed(1)}°`,
    });
  }
  if (!label && rows.length === 0) return null;
  return {
    title: label || traceName || "地理点",
    subtitle: label && traceName && traceName !== label ? traceName : undefined,
    color: extractPointColor(pt),
    rows,
  };
}

function build3dTooltip(
  pt: PlotlyHoverPoint,
  axisLabels?: PlotlyAxisLabels,
): PlotlyTooltipContent | null {
  const traceName = getTraceName(pt);
  const x = formatScalar(pt.x);
  const y = formatScalar(pt.y);
  const z = formatScalar(pt.z);
  const rows: PlotlyTooltipRow[] = [];
  if (x) rows.push({ label: axisLabels?.x || "X", value: x });
  if (y) rows.push({ label: axisLabels?.y || "Y", value: y });
  if (z) rows.push({ label: axisLabels?.z || "Z", value: z });
  if (rows.length === 0) return null;
  return {
    title: traceName || "3D 视图",
    color: extractPointColor(pt),
    rows,
  };
}

function buildGenericTooltip(
  points: PlotlyHoverPoint[],
  axisLabels?: PlotlyAxisLabels,
): PlotlyTooltipContent | null {
  const primary = points[0];
  const traceType = getTraceType(primary);
  const isHorizontal = getOrientation(primary) === "h";

  // 多系列共享横轴（例如双折线/堆叠柱状 hovermode="x"）：合并展示前 4 条系列
  if (points.length > 1) {
    const sharedAxisKey = isHorizontal ? "y" : "x";
    const valueAxisKey = isHorizontal ? "x" : "y";
    const sharedLabel = formatScalar(primary[sharedAxisKey]);
    const sameAxis =
      Boolean(sharedLabel) &&
      points.every((pt) => formatScalar(pt[sharedAxisKey]) === sharedLabel);
    const distinctCurves = new Set(points.map((pt) => pt.curveNumber)).size;
    if (sameAxis && distinctCurves >= 2) {
      const rows: PlotlyTooltipRow[] = [];
      for (const pt of points.slice(0, 4)) {
        const val = formatScalar(pt[valueAxisKey]);
        if (!val) continue;
        const name = getTraceName(pt) || `系列 ${(pt.curveNumber ?? 0) + 1}`;
        rows.push({ label: truncateText(name, 14), value: val });
      }
      if (rows.length > 0) {
        return {
          title: sharedLabel,
          color: extractPointColor(primary),
          rows,
        };
      }
    }
  }

  const traceName = getTraceName(primary);
  const color = extractPointColor(primary);
  const rawHoverText =
    typeof primary.hovertext === "string" && primary.hovertext.trim()
      ? stripHtmlTags(primary.hovertext)
      : typeof primary.text === "string" && primary.text.trim()
        ? stripHtmlTags(primary.text)
        : "";
  const textLines = rawHoverText
    .split("\n")
    .map((line) => line.trim())
    .filter(Boolean);
  const shortPointLabel = textLines.length === 1 && textLines[0].length <= 36 ? textLines[0] : "";

  // 水平柱状图：y 为类目，x 为数值
  if (traceType === "bar" && isHorizontal) {
    const cat = formatScalar(primary.y) || shortPointLabel || traceName;
    const val = formatPlotlyNumber(primary.x);
    if (!cat && !val) return null;
    return {
      title: cat || "柱状项",
      color,
      rows: val ? [{ label: traceName || axisLabels?.x || "数值", value: val }] : [],
    };
  }

  // 类目/日期 X + 数值 Y（折线/柱状/面积/直方图等）
  const xIsCategory = typeof primary.x === "string" && primary.x.trim() !== "";
  if (xIsCategory && isFiniteNumber(primary.y)) {
    const xLabel = formatScalar(primary.x);
    const title = shortPointLabel || xLabel;
    const rows: PlotlyTooltipRow[] = [
      { label: traceName || axisLabels?.y || "数值", value: formatPlotlyNumber(primary.y) },
    ];
    if (shortPointLabel && xLabel && xLabel !== shortPointLabel) {
      rows.unshift({ label: axisLabels?.x || "项", value: xLabel });
    }
    return { title, color, rows };
  }

  // 数值 X + 数值 Y（散点/回归/帕累托/气泡/SPLOM）
  if (isFiniteNumber(primary.x) && isFiniteNumber(primary.y)) {
    const title = shortPointLabel || traceName || "数据点";
    const subtitle = shortPointLabel && traceName && traceName !== shortPointLabel ? traceName : undefined;
    const rows: PlotlyTooltipRow[] = [
      { label: axisLabels?.x || "X", value: formatPlotlyNumber(primary.x) },
      { label: axisLabels?.y || "Y", value: formatPlotlyNumber(primary.y) },
    ];
    return { title, subtitle, color, rows };
  }

  // 多行 hovertext 兜底（如自定义文本标注）
  if (textLines.length > 0) {
    const title = truncateText(textLines[0], 28);
    const rows: PlotlyTooltipRow[] = [];
    for (const line of textLines.slice(1, 4)) {
      const sepIdx = line.search(/[:：]/);
      if (sepIdx > 0 && sepIdx < line.length - 1) {
        rows.push({
          label: truncateText(line.slice(0, sepIdx).trim(), 12),
          value: truncateText(line.slice(sepIdx + 1).trim(), 20),
        });
      } else {
        rows.push({ label: "", value: truncateText(line, 28) });
      }
    }
    return { title, subtitle: traceName && traceName !== title ? traceName : undefined, color, rows };
  }

  // 通用单值兜底
  const xVal = formatScalar(primary.x);
  const yVal = formatScalar(primary.y);
  const zVal = formatScalar(primary.z);
  const fallbackVal = formatScalar(primary.value);
  const rows: PlotlyTooltipRow[] = [];
  if (xVal) rows.push({ label: axisLabels?.x || "X", value: xVal });
  if (yVal) rows.push({ label: axisLabels?.y || "Y", value: yVal });
  if (zVal) rows.push({ label: axisLabels?.z || "Z", value: zVal });
  if (rows.length === 0 && fallbackVal) rows.push({ label: "数值", value: fallbackVal });
  if (rows.length === 0 && !traceName) return null;
  return { title: traceName || "数据点", color, rows };
}

const THREE_D_TYPES = new Set([
  "surface",
  "scatter3d",
  "mesh3d",
  "cone",
  "streamtube",
  "volume",
  "isosurface",
]);

/** 将 Plotly `plotly_hover` 事件汇总为一张紧凑、结构化的侧翼提示卡内容。 */
export function buildPlotlyThumbTooltip(
  event: PlotlyHoverEvent | null | undefined,
  options?: { calcdata?: unknown[]; axisLabels?: PlotlyAxisLabels },
): PlotlyTooltipContent | null {
  const points = event?.points;
  if (!Array.isArray(points) || points.length === 0) return null;

  const primary = points[0];
  if (!primary || typeof primary !== "object") return null;

  const type = getTraceType(primary);
  if (type === "box" || type === "violin") {
    return buildBoxOrViolinTooltip(points, options?.calcdata);
  }
  if (type === "candlestick" || type === "ohlc") {
    return buildCandlestickTooltip(primary);
  }
  if (type === "sankey" || (asRecord(primary.source) && asRecord(primary.target))) {
    return buildSankeyTooltip(primary);
  }
  if (type === "pie") {
    return buildPieTooltip(primary);
  }
  if (type === "sunburst" || type === "treemap") {
    return buildHierarchyTooltip(primary);
  }
  if (type === "funnel" || type === "funnelarea") {
    return buildFunnelTooltip(primary);
  }
  if (type === "waterfall") {
    return buildWaterfallTooltip(primary);
  }
  if (type === "heatmap" || type === "contour" || type === "histogram2d") {
    return buildHeatmapTooltip(primary, options?.axisLabels);
  }
  if (type === "barpolar" || type === "scatterpolar" || type === "scatterpolargl") {
    return buildPolarTooltip(primary);
  }
  if (type === "scattergeo" || type === "choropleth" || type === "scattermapbox" || type === "scattermap") {
    return buildGeoTooltip(primary);
  }
  if (THREE_D_TYPES.has(type)) {
    return build3dTooltip(primary, options?.axisLabels);
  }
  return buildGenericTooltip(points, options?.axisLabels);
}

/** 计算悬停点在视口中的垂直锚点（2D 走鼠标/bbox，3D WebGL 走 bbox 兜底）。 */
export function resolveHoverAnchorY(
  event: PlotlyHoverEvent | null | undefined,
  hostRect: WingRect,
): number {
  const clientY = event?.event?.clientY;
  if (isFiniteNumber(clientY)) return clientY;

  const first = event?.points?.[0];
  const bbox = first?.bbox;
  if (bbox && isFiniteNumber(bbox.y0) && isFiniteNumber(bbox.y1)) {
    return (bbox.y0 + bbox.y1) / 2;
  }
  if (first && isFiniteNumber(first.yPixel)) {
    return hostRect.top + first.yPixel;
  }
  return hostRect.top + hostRect.height / 2;
}

/**
 * 与 ECharts 缩略图对齐的零遮挡、零抖动侧翼定位算法：
 * 1. 基于静态容器位置 hostRect 与固定最坏翼宽预算（max(tipW, 200)）锁定停靠侧，
 *    避免鼠标左右横扫不同柱条/数据点时因 tooltip 宽度变化在左右两侧剧烈翻边；
 * 2. 纵坐标稳定居中于画布（并受视口边界约束），不追随鼠标 Y 上下跳动；
 * 3. 窄屏两侧均不足以停靠时优先零遮挡置于画布上方或下方（同样采用固定纵预算防翻边）。
 */
const FIXED_WING_WIDTH = 200;
const FIXED_VERTICAL_BUDGET = 140;

export function computeSideWingPosition(params: {
  hostRect: WingRect;
  tipSize: { width: number; height: number };
  anchorY: number;
  viewport: { width: number; height: number };
  gap?: number;
  margin?: number;
}): WingTooltipPosition {
  const { hostRect, tipSize, viewport, gap = 10, margin = 8 } = params;
  const tipW = Math.max(0, tipSize.width);
  const tipH = Math.max(0, tipSize.height);

  const clampY = (y: number): number => {
    const minY = margin;
    const maxY = Math.max(minY, viewport.height - tipH - margin);
    return Math.max(minY, Math.min(y, maxY));
  };

  // 稳定垂直居中于缩略画布，彻底消除随指针上下抖动，同时绝不超出视口上下边
  const wingTop = (): number => {
    const centered = Math.round(hostRect.top + (hostRect.height - tipH) / 2);
    if (tipH <= hostRect.height) {
      const clampedToHost = Math.max(hostRect.top, Math.min(centered, hostRect.bottom - tipH));
      return clampY(clampedToHost);
    }
    return clampY(centered);
  };

  const wingBudget = Math.max(tipW, FIXED_WING_WIDTH) + gap + margin;
  const spaceRight = viewport.width - hostRect.right;
  const spaceLeft = hostRect.left;

  if (spaceRight >= wingBudget) {
    return { left: hostRect.right + gap, top: wingTop(), placement: "right" };
  }

  if (spaceLeft >= wingBudget) {
    return { left: hostRect.left - gap - tipW, top: wingTop(), placement: "left" };
  }

  const centeredLeft = Math.max(
    margin,
    Math.min(
      Math.round(hostRect.left + (hostRect.width - tipW) / 2),
      Math.max(margin, viewport.width - tipW - margin),
    ),
  );
  const spaceTop = hostRect.top;
  const spaceBottom = viewport.height - hostRect.bottom;
  const minVerticalNeeded = tipH + gap + margin;
  const verticalBudget = Math.max(minVerticalNeeded, FIXED_VERTICAL_BUDGET);

  if (spaceTop >= verticalBudget) {
    return { left: centeredLeft, top: hostRect.top - gap - tipH, placement: "top" };
  }
  if (spaceBottom >= verticalBudget) {
    return { left: centeredLeft, top: hostRect.bottom + gap, placement: "bottom" };
  }
  if (spaceTop >= minVerticalNeeded) {
    return { left: centeredLeft, top: hostRect.top - gap - tipH, placement: "top" };
  }
  if (spaceBottom >= minVerticalNeeded) {
    return { left: centeredLeft, top: hostRect.bottom + gap, placement: "bottom" };
  }

  return {
    left: centeredLeft,
    top: wingTop(),
    placement: "fallback",
  };
}

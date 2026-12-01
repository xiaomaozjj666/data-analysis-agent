import React from "react";
import { Database, Sparkles } from "lucide-react";
import CountUp from "./rb/CountUp";
import { useI18n } from "../i18n";
import type { DatasetProfile, ColumnInfo, ColumnTopValue } from "../types";

interface DatasetOverviewProps {
  profile?: DatasetProfile | null;
  onAskColumn?: (columnName: string) => void;
  hideHeader?: boolean;
}

// 仅读取后端实际提供的可选统计字段（兼容旧会话或缺省字段）：
// 有则展示，无则优雅省略，不臆造字段。
function readNumber(col: ColumnInfo, key: string): number | null {
  const v = col[key];
  return typeof v === "number" && Number.isFinite(v) ? v : null;
}

function readHistogram(col: ColumnInfo): number[] | null {
  const v = col.histogram;
  if (!Array.isArray(v) || v.length === 0) return null;
  const parsed: number[] = [];
  for (const item of v) {
    if (typeof item !== "number" || !Number.isFinite(item) || item < 0) return null;
    parsed.push(item);
  }
  return parsed.some((n) => n > 0) ? parsed : null;
}

function readTopValues(col: ColumnInfo): ColumnTopValue[] | null {
  const v: unknown = col["top_values"];
  if (!Array.isArray(v) || v.length === 0) return null;
  const parsed: ColumnTopValue[] = [];
  for (const item of v) {
    if (item && typeof item === "object") {
      const rec = item as Record<string, unknown>;
      const value = rec["value"];
      const count = rec["count"];
      parsed.push({ value: String(value ?? ""), count: typeof count === "number" ? count : 0 });
    }
  }
  return parsed.length ? parsed : null;
}

// 数值类型判断：依据 dtype 关键字（pandas int/float/decimal 等）。
const isNumericDtype = (dtype: string) => /int|float|number|decimal|double/i.test(dtype);

type QualityLevel = "good" | "warn" | "bad";
// 缺失率分级：<5% 绿，5-30% 琥珀，>30% 红。
const levelFromRate = (rate: number): QualityLevel =>
  rate < 0.05 ? "good" : rate <= 0.3 ? "warn" : "bad";

const fmtNum = (n: number) =>
  Number.isInteger(n) ? n.toLocaleString("en-US") : Number(n.toFixed(2)).toLocaleString("en-US");

interface MiniHistogramProps {
  bins: number[];
  label: string;
}

// 零依赖纯内联 SVG 迷你直方图（56×20px），主题自适应 CSS 变量。
const MiniHistogram = React.memo(function MiniHistogram({ bins, label }: MiniHistogramProps) {
  const maxBin = Math.max(...bins, 1);
  const width = 56;
  const height = 20;
  const gap = 1;
  const barWidth = Math.max(2, (width - gap * (bins.length - 1)) / bins.length);
  return (
    <svg
      className="quality-mini-hist"
      width={width}
      height={height}
      viewBox={`0 0 ${width} ${height}`}
      role="img"
      aria-label={label}
    >
      {bins.map((count, idx) => {
        const barHeight = count > 0 ? Math.max(2, Math.round((count / maxBin) * (height - 2))) : 1;
        const x = Number((idx * (barWidth + gap)).toFixed(2));
        const y = height - barHeight;
        return (
          <rect
            key={idx}
            x={x}
            y={y}
            width={Number(barWidth.toFixed(2))}
            height={barHeight}
            rx={1}
            className={count > 0 ? "quality-mini-hist-bar" : "quality-mini-hist-bar is-empty"}
          />
        );
      })}
    </svg>
  );
});

interface MiniTopBarsProps {
  items: ColumnTopValue[];
}

// 分类列前 3 高频值比例条（零外部库，纯 CSS 宽度比例）。
const MiniTopBars = React.memo(function MiniTopBars({ items }: MiniTopBarsProps) {
  const maxCount = Math.max(...items.map((item) => item.count), 1);
  return (
    <span className="quality-top-bars">
      {items.map((t, i) => {
        const pct = Math.max(6, Math.round((t.count / maxCount) * 100));
        return (
          <span
            key={`${t.value}-${i}`}
            className="quality-top-value"
            title={`${t.value} · ${fmtNum(t.count)}`}
          >
            <span className="quality-top-bar-track" aria-hidden="true">
              <span className="quality-top-bar-fill" style={{ width: `${pct}%` }} />
            </span>
            <span className="quality-top-label">{t.value}</span>
            <i>{fmtNum(t.count)}</i>
          </span>
        );
      })}
    </span>
  );
});

const DatasetOverview = React.memo(function DatasetOverview({
  profile,
  onAskColumn,
  hideHeader = false,
}: DatasetOverviewProps) {
  const { t } = useI18n();
  const columns = profile?.column_info ?? [];
  const rowTotal = profile?.row_count ?? profile?.rows ?? 0;
  const colSpan = onAskColumn ? 8 : 7;

  // 整体完整度 = 各列非空率均值。
  const completeness = columns.length
    ? columns.reduce((sum, c) => {
        const missing = c.missing ?? Math.max(0, rowTotal - (c.non_null ?? rowTotal));
        return sum + (rowTotal > 0 ? 1 - missing / rowTotal : 1);
      }, 0) / columns.length
    : 0;
  const scorePct = Math.round(completeness * 100);

  return (
    <section className={hideHeader ? "dataset-overview is-embedded" : "dataset-overview"}>
      {!hideHeader && (
        <div className="overview-title">
          <span className="section-kicker">{t("profiler.kicker")}</span>
          <h2>{t("profiler.title")}</h2>
        </div>
      )}

      <div className="quality-summary">
        <div className="quality-summary-head">
          <span className="quality-summary-label">{t("profiler.completeness")}</span>
          <span className="quality-summary-score"><CountUp end={scorePct} duration={1200} suffix="%" /></span>
        </div>
        <div
          className="quality-summary-bar"
          role="progressbar"
          aria-valuenow={scorePct}
          aria-valuemin={0}
          aria-valuemax={100}
          aria-label={t("profiler.completenessAria")}
        >
          <div className="quality-summary-bar-fill" style={{ width: `${scorePct}%` }} />
        </div>
      </div>

      <div className="quality-table-wrap">
        <table className="quality-table">
          <thead>
            <tr>
              <th>{t("profiler.colField")}</th>
              <th>{t("profiler.colType")}</th>
              <th>{t("profiler.colMissing")}</th>
              <th>{t("profiler.colMissingRate")}</th>
              <th>{t("profiler.colUnique")}</th>
              <th>{t("profiler.colQuality")}</th>
              <th>{t("profiler.colStats")}</th>
              {onAskColumn && <th>{t("profiler.colAction")}</th>}
            </tr>
          </thead>
          <tbody>
            {columns.length === 0 ? (
              <tr><td colSpan={colSpan} className="quality-empty">{t("profiler.empty")}</td></tr>
            ) : (
              <>
                {columns.map((column) => {
                  const missing = column.missing ?? Math.max(0, rowTotal - (column.non_null ?? rowTotal));
                  const rate = rowTotal > 0 ? missing / rowTotal : 0;
                  const ratePct = Math.round(rate * 100);
                  const level = levelFromRate(rate);
                  const numeric = isNumericDtype(column.dtype);
                  const min = readNumber(column, "min");
                  const max = readNumber(column, "max");
                  const mean = readNumber(column, "mean");
                  const skew = readNumber(column, "skew");
                  const outlierPct = readNumber(column, "outlier_pct");
                  const histogram = readHistogram(column);
                  const topValues = readTopValues(column);
                  const role = typeof column.role === "string" ? column.role : undefined;
                  const hasNumericStats = numeric && (min != null || max != null || mean != null || histogram != null);
                  const isHighSkew = skew != null && Math.abs(skew) > 1.5;
                  const hasOutliers = outlierPct != null && outlierPct > 0;
                  const isConstant = role === "constant";
                  const isIdLike = role === "id";
                  const hasBadges = isHighSkew || hasOutliers || isConstant || isIdLike;

                  return (
                    <tr key={column.name}>
                      <td>
                        <div className="quality-field-cell">
                          <span className="quality-field"><Database size={13} />{column.name}</span>
                          {hasBadges && (
                            <span className="quality-badges">
                              {isIdLike && (
                                <span className="quality-badge is-id">{t("profiler.badgeId")}</span>
                              )}
                              {isConstant && (
                                <span className="quality-badge is-constant">{t("profiler.badgeConstant")}</span>
                              )}
                              {isHighSkew && skew != null && (
                                <span
                                  className="quality-badge is-skew"
                                  title={t("profiler.badgeSkewTitle", { value: fmtNum(skew) })}
                                >
                                  {t("profiler.badgeSkew")}
                                </span>
                              )}
                              {hasOutliers && outlierPct != null && (
                                <span className="quality-badge is-outlier">
                                  {t("profiler.badgeOutlier", { pct: fmtNum(outlierPct) })}
                                </span>
                              )}
                            </span>
                          )}
                        </div>
                      </td>
                      <td className="quality-dtype">{column.dtype}</td>
                      <td className="quality-num">{fmtNum(missing)}</td>
                      <td className="quality-num">{ratePct}%</td>
                      <td className="quality-num">{fmtNum(column.unique)}</td>
                      <td className="quality-dot-cell">
                        <span className={`quality-dot is-${level}`} title={`${t("profiler.colMissingRate")} ${ratePct}%`} />
                      </td>
                      <td className="quality-stats">
                        {hasNumericStats ? (
                          <div className="quality-stats-numeric">
                            {histogram && (
                              <MiniHistogram
                                bins={histogram}
                                label={t("profiler.histAria", { column: column.name })}
                              />
                            )}
                            <span className="quality-stats-line">
                              {min != null && <span>min {fmtNum(min)}</span>}
                              {max != null && <span>max {fmtNum(max)}</span>}
                              {mean != null && <span>{t("profiler.mean")} {fmtNum(mean)}</span>}
                            </span>
                          </div>
                        ) : topValues && topValues.length > 0 ? (
                          <MiniTopBars items={topValues.slice(0, 3)} />
                        ) : (
                          <span className="quality-stats-muted">—</span>
                        )}
                      </td>
                      {onAskColumn && (
                        <td className="quality-action-cell">
                          <button
                            type="button"
                            className="quality-ask-btn"
                            title={t("profiler.askColumnTitle", { column: column.name })}
                            onClick={() => onAskColumn(column.name)}
                          >
                            <Sparkles size={11} aria-hidden="true" />
                            {t("profiler.askColumn")}
                          </button>
                        </td>
                      )}
                    </tr>
                  );
                })}
              </>
            )}
          </tbody>
        </table>
      </div>
    </section>
  );
});

export default DatasetOverview;

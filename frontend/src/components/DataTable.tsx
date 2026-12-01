import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { Search, Table2, X } from "lucide-react";
import EmptyState from "./EmptyState";
import { useI18n } from "../i18n";
import type { ColumnInfo } from "../types";

type Row = Record<string, unknown>;
type ColType = "number" | "date" | "text";
type SortDir = "asc" | "desc";
interface SortKey { col: string; dir: SortDir; }

interface DataTableProps {
  rows?: Row[] | null;
  columnInfo?: ColumnInfo[] | null;
}

const fmtStatNum = (n: number) =>
  Number.isInteger(n) ? n.toLocaleString("en-US") : Number(n.toFixed(2)).toLocaleString("en-US");

function completenessFromInfo(info: ColumnInfo): number {
  if (typeof info.missing_pct === "number" && Number.isFinite(info.missing_pct)) {
    return Math.max(0, Math.min(100, Math.round(100 - info.missing_pct)));
  }
  const missing = info.missing ?? 0;
  const nonNull = info.non_null;
  if (typeof nonNull === "number" && nonNull + missing > 0) {
    return Math.max(0, Math.min(100, Math.round((nonNull / (nonNull + missing)) * 100)));
  }
  return 100;
}

function completenessLevel(pct: number): "good" | "warn" | "bad" {
  if (pct >= 95) return "good";
  if (pct >= 70) return "warn";
  return "bad";
}

// 虚拟滚动参数：
// - ROW_HEIGHT: 每行固定高度（px），用于计算可视区域可容纳的行数和撑起总高度
// - OVERSCAN: 可视区域上下额外渲染的缓冲行数，避免快速滚动时出现白屏
// - HEADER_HEIGHT / FOOTER_HEIGHT: 表头与表尾高度，计入滚动总高防止末尾行被裁切
const ROW_HEIGHT = 36;
const OVERSCAN = 8;
const HEADER_HEIGHT = 40;
const FOOTER_HEIGHT = 36;

// React.memo：rows 仅在 session 切换时变化，但 App 每次输入 task 或
// 刷新历史都会重渲染。memo 让 DataTable 跳过这些场景，避免重新生成 DOM。
const DataTable = React.memo(function DataTable({ rows, columnInfo }: DataTableProps) {
  const { t } = useI18n();
  const [search, setSearch] = useState("");
  // 多列排序：数组按优先级从高到低。普通点击重置为单列，Shift+点击追加次级键。
  const [sortKeys, setSortKeys] = useState<SortKey[]>([]);
  // 虚拟滚动状态：scrollTop 驱动渲染窗口计算
  const [scrollTop, setScrollTop] = useState(0);
  const [viewportHeight, setViewportHeight] = useState(600);
  // 列宽（内存态，会话内保留）：Record<列名, 宽度px>。
  const [colWidths, setColWidths] = useState<Record<string, number>>({});
  const columns = useMemo(() => Object.keys(rows?.[0] || {}), [rows]);
  const colInfoMap = useMemo(() => {
    const map = new Map<string, ColumnInfo>();
    for (const info of columnInfo || []) {
      map.set(info.name, info);
    }
    return map;
  }, [columnInfo]);

  // 列类型推断：取第一个非空值判断 number / date / text。
  const colTypes = useMemo<Record<string, ColType>>(() => {
    const types: Record<string, ColType> = {};
    for (const col of columns) {
      const sample = (rows || []).find((r) => r[col] != null)?.[col];
      if (typeof sample === "number") types[col] = "number";
      else if (typeof sample === "string" && /[-/:]/.test(sample) && !isNaN(Date.parse(sample))) types[col] = "date";
      else types[col] = "text";
    }
    return types;
  }, [rows, columns]);

  // 客户端搜索过滤：在全量数据范围内按任意列包含关键词匹配。
  const filtered = useMemo<Row[]>(() => {
    if (!rows?.length) return [];
    if (!search.trim()) return rows;
    const q = search.toLowerCase();
    return rows.filter((row) =>
      columns.some((col) => String(row[col] ?? "").toLowerCase().includes(q))
    );
  }, [rows, search, columns]);

  // 多列排序：按优先级顺序逐键比较，null 统一沉底。
  const sorted = useMemo<Row[]>(() => {
    if (sortKeys.length === 0) return filtered;
    return [...filtered].sort((a, b) => {
      for (const key of sortKeys) {
        const av = a[key.col], bv = b[key.col];
        let cmp: number;
        if (av == null && bv == null) cmp = 0;
        else if (av == null) cmp = 1;
        else if (bv == null) cmp = -1;
        else if (typeof av === "number" && typeof bv === "number") cmp = av - bv;
        else cmp = String(av).localeCompare(String(bv));
        if (cmp !== 0) return key.dir === "asc" ? cmp : -cmp;
      }
      return 0;
    });
  }, [filtered, sortKeys]);

  // 搜索或数据切换时回到顶部，避免停留在已不存在的偏移上。
  // 同步重置 DOM 滚动位置，否则浏览器保持原 scrollTop 导致虚拟窗口错位。
  useEffect(() => {
    setScrollTop(0);
    if (wrapRef.current) wrapRef.current.scrollTop = 0;
  }, [search, rows]);

  // 数据切换时清空搜索条件，避免旧关键词残留过滤新数据。
  useEffect(() => {
    setSearch("");
  }, [rows]);

  // 列结构变化时清理无效的排序键和列宽，避免旧列名残留导致排序 no-op
  // 或 tableLayout 切到 fixed 但新列无宽度配置导致列过窄。
  useEffect(() => {
    setSortKeys((prev) => prev.filter((k) => columns.includes(k.col)));
    setColWidths((prev) => {
      const next: Record<string, number> = {};
      for (const c of columns) if (c in prev) next[c] = prev[c];
      return next;
    });
  }, [columns]);

  const total = sorted.length;

  // 虚拟滚动核心：根据 scrollTop 和 viewportHeight 计算当前应渲染的行范围。
  // 只渲染 [startIndex, endIndex) 区间内的行 + OVERSCAN 缓冲，
  // 无论数据有多少行，DOM 中始终只有几十个 <tr>，保证流畅滚动。
  const { startIndex, endIndex, totalHeight, offsetY } = useMemo(() => {
    const startIndex = Math.max(0, Math.floor(scrollTop / ROW_HEIGHT) - OVERSCAN);
    const visibleCount = Math.ceil(viewportHeight / ROW_HEIGHT) + OVERSCAN * 2;
    const endIndex = Math.min(total, startIndex + visibleCount);
    return {
      startIndex,
      endIndex,
      totalHeight: Math.max(total, 1) * ROW_HEIGHT + HEADER_HEIGHT + FOOTER_HEIGHT,
      offsetY: startIndex * ROW_HEIGHT,
    };
  }, [scrollTop, viewportHeight, total]);

  const visibleRows = useMemo(
    () => sorted.slice(startIndex, endIndex),
    [sorted, startIndex, endIndex]
  );

  const wrapRef = useRef<HTMLDivElement>(null);

  // 监听滚动容器尺寸变化，更新 viewportHeight 用于虚拟窗口计算。
  useEffect(() => {
    const wrap = wrapRef.current;
    if (!wrap) return;
    const updateHeight = () => setViewportHeight(wrap.clientHeight - HEADER_HEIGHT);
    updateHeight();
    const observer = new ResizeObserver(updateHeight);
    observer.observe(wrap);
    return () => observer.disconnect();
  }, []);

  // 滚动事件：用 rAF 节流避免频繁 setState 导致卡顿。
  const rafRef = useRef<number>(0);
  const onScroll = useCallback((e: React.UIEvent<HTMLDivElement>) => {
    // 必须先把 currentTarget 存成局部变量：React 合成事件的 currentTarget
    // 在 handler 返回后会被置 null，rAF 回调执行时再读会抛
    // "Cannot read properties of null (reading 'scrollTop')"。
    const el = e.currentTarget;
    if (rafRef.current) cancelAnimationFrame(rafRef.current);
    rafRef.current = requestAnimationFrame(() => {
      setScrollTop(el.scrollTop);
    });
  }, []);

  useEffect(() => () => { if (rafRef.current) cancelAnimationFrame(rafRef.current); }, []);

  const handleHeaderClick = (col: string, shift: boolean) => {
    setSortKeys((prev) => {
      if (!shift) {
        if (prev.length === 1 && prev[0].col === col) {
          return [{ col, dir: prev[0].dir === "asc" ? "desc" : "asc" }];
        }
        return [{ col, dir: "asc" }];
      }
      const existing = prev.find((k) => k.col === col);
      if (existing) {
        return prev.map((k) => (k.col === col ? { ...k, dir: k.dir === "asc" ? "desc" : "asc" } : k));
      }
      return [...prev, { col, dir: "asc" }];
    });
  };

  // 列宽拖拽：pointerdown 记录起点，pointermove 直接改 th 宽度，
  // pointerup 提交到 state。最小宽度 60px。
  const dragRef = useRef<{ col: string; startX: number; startWidth: number; th: HTMLTableCellElement } | null>(null);

  const onHandlePointerDown = (e: React.PointerEvent, col: string) => {
    e.stopPropagation();
    const th = (e.currentTarget as HTMLElement).parentElement as HTMLTableCellElement | null;
    if (!th) return;
    dragRef.current = { col, startX: e.clientX, startWidth: th.offsetWidth, th };
    (e.currentTarget as HTMLElement).setPointerCapture(e.pointerId);
  };
  const onHandlePointerMove = (e: React.PointerEvent) => {
    const d = dragRef.current;
    if (!d) return;
    const newW = Math.max(60, d.startWidth + (e.clientX - d.startX));
    d.th.style.width = `${newW}px`;
  };
  const onHandlePointerUp = (e: React.PointerEvent) => {
    const d = dragRef.current;
    if (!d) return;
    const newW = Math.max(60, d.startWidth + (e.clientX - d.startX));
    setColWidths((prev) => ({ ...prev, [d.col]: newW }));
    dragRef.current = null;
    try {
      (e.currentTarget as HTMLElement).releasePointerCapture(e.pointerId);
    } catch {
      /* 忽略已释放的情况 */
    }
  };

  const typeLabel = (t: ColType | undefined) => (t === "number" ? "#" : t === "date" ? "📅" : "A");

  // 单元格展示格式化：pandas 导出的纯日期常带 "T00:00:00" 尾巴（如
  // "2024-01-15T00:00:00"），对用户是噪音。仅当时间部分全为 0 时折叠为日期，
  // 真实带时刻的值（如 "2024-01-15T14:30:00"）保持原样，不丢信息。
  const formatCell = (column: string, value: unknown) => {
    const s = String(value ?? "");
    if (colTypes[column] === "date") {
      return s.replace(/^(\d{4}-\d{2}-\d{2})T00:00:00(?:\.\d+)?$/, "$1");
    }
    return s;
  };

  if (!rows?.length) {
    return (
      <EmptyState
        compact
        icon={Table2}
        title="没有可预览的数据"
        hint="会话还没有上传数据，或当前主体被行级权限过滤后没有可见行。"
      />
    );
  }

  const hasCustomWidths = Object.keys(colWidths).length > 0;

  return (
    <div>
      <div className="data-table-toolbar">
        <div className="data-table-search-wrap">
          <Search size={14} className="data-table-search-icon" aria-hidden="true" />
          <input
            className="data-table-search"
            type="text"
            placeholder="搜索行内容…"
            value={search}
            onChange={(e) => setSearch(e.target.value)}
            aria-label="过滤数据预览行"
          />
          {search && (
            <button
              type="button"
              className="data-table-search-clear"
              onClick={() => setSearch("")}
              title="清空搜索"
              aria-label="清空搜索"
            >
              <X size={13} aria-hidden="true" />
            </button>
          )}
        </div>
        <span className="data-table-count">
          共 {total.toLocaleString()} 行
        </span>
      </div>
      <div className="table-wrap" ref={wrapRef} onScroll={onScroll}>
        {/* 虚拟滚动布局：外层 div 撑起总高度（含表头、数据行与表尾），
            内层 tbody 用顶部占位行偏移到当前渲染窗口的起始位置。 */}
        <div style={{ height: totalHeight, position: "relative" }}>
          <table
            className="data-table"
            style={{
              tableLayout: hasCustomWidths ? "fixed" : "auto",
              position: "absolute",
              top: 0,
              left: 0,
              width: "100%",
            }}
          >
            <thead>
              <tr>
                <th className="row-number" style={{ position: "sticky", top: 0, zIndex: 2 }}>#</th>
                {columns.map((column) => {
                  const sortIndex = sortKeys.findIndex((k) => k.col === column);
                  const sortKey = sortIndex >= 0 ? sortKeys[sortIndex] : null;
                  const info = colInfoMap.get(column);
                  const pct = info ? completenessFromInfo(info) : null;
                  const statParts: string[] = [];
                  if (info && pct !== null) {
                    statParts.push(
                      t("profiler.tableTooltipCompleteness", {
                        pct,
                        unique: fmtStatNum(info.unique),
                      }),
                    );
                    if (typeof info.min === "number" && typeof info.max === "number") {
                      const meanPart =
                        typeof info.mean === "number"
                          ? ` · ${t("profiler.mean")} ${fmtStatNum(info.mean)}`
                          : "";
                      statParts.push(
                        `[${fmtStatNum(info.min)} ~ ${fmtStatNum(info.max)}${meanPart}]`,
                      );
                    } else if (Array.isArray(info.top_values) && info.top_values.length > 0) {
                      const top = info.top_values[0];
                      statParts.push(`Top: ${top.value} (${fmtStatNum(top.count)})`);
                    }
                  }
                  const headerTitle = statParts.length
                    ? `${statParts.join(" · ")}\n点击或按 Enter/Space 切换升序 / 降序 · Shift+操作追加排序键`
                    : "点击或按 Enter/Space 切换升序 / 降序 · Shift+操作追加排序键";
                  return (
                    <th
                      key={column}
                      tabIndex={0}
                      aria-sort={sortKey ? (sortKey.dir === "asc" ? "ascending" : "descending") : "none"}
                      style={{
                        width: colWidths[column] || undefined,
                        position: "sticky",
                        top: 0,
                        zIndex: 2,
                      }}
                      className={`${sortKey ? `is-sorted is-${sortKey.dir}` : ""} ${
                        colTypes[column] === "number" ? "is-number" : ""
                      }`}
                      onClick={(e) => handleHeaderClick(column, e.shiftKey)}
                      onKeyDown={(e) => {
                        if (e.key === "Enter" || e.key === " ") {
                          e.preventDefault();
                          handleHeaderClick(column, e.shiftKey);
                        }
                      }}
                      title={headerTitle}
                    >
                      {column}
                      <span className="data-table-type-badge">{typeLabel(colTypes[column])}</span>
                      {sortKey && (
                        <span className="data-table-sort-badge">{sortIndex + 1}</span>
                      )}
                      {/* 箭头常驻渲染：未排序时淡显（hover 显现），排序后 ▲/▼ 强调 */}
                      <span className={`data-table-arrow${sortKey ? " is-active" : ""}`}>
                        {sortKey ? (sortKey.dir === "asc" ? "▲" : "▼") : "↕"}
                      </span>
                      {pct !== null && (
                        <span className="data-table-completeness" aria-hidden="true">
                          <span
                            className={`data-table-completeness-fill is-${completenessLevel(pct)}`}
                            style={{ width: `${pct}%` }}
                          />
                        </span>
                      )}
                      <span
                        className="col-resize-handle"
                        role="separator"
                        aria-orientation="vertical"
                        aria-label={`调整 ${column} 列宽`}
                        onPointerDown={(e) => onHandlePointerDown(e, column)}
                        onPointerMove={onHandlePointerMove}
                        onPointerUp={onHandlePointerUp}
                        onClick={(e) => e.stopPropagation()}
                      />
                    </th>
                  );
                })}
              </tr>
            </thead>
            <tbody>
              {total === 0 ? (
                <tr><td className="row-number">—</td><td colSpan={columns.length} style={{ textAlign: "center", color: "var(--fg-muted)" }}>没有匹配的行</td></tr>
              ) : (
                <>
                  {/* 顶部占位：用空行撑起未渲染区域的高度 */}
                  {offsetY > 0 && (
                    <tr style={{ height: offsetY }} aria-hidden="true">
                      <td colSpan={columns.length + 1} style={{ padding: 0, border: "none" }} />
                    </tr>
                  )}
                  {visibleRows.map((row, i) => {
                    const rowIndex = startIndex + i;
                    return (
                      <tr key={rowIndex} style={{ height: ROW_HEIGHT }}>
                        <td className="row-number">{rowIndex + 1}</td>
                        {columns.map((column) => {
                          const cellValue = row[column];
                          const isEmpty = cellValue == null || cellValue === "" || (typeof cellValue === "number" && isNaN(cellValue));
                          const typeClass = colTypes[column] === "number" ? "is-number" : colTypes[column] === "date" ? "is-date" : "";
                          return (
                            <td key={column} className={`${isEmpty ? "cell-empty " : ""}${typeClass}`}>
                              {isEmpty ? "—" : formatCell(column, cellValue)}
                            </td>
                          );
                        })}
                      </tr>
                    );
                  })}
                </>
              )}
            </tbody>
            <tfoot>
              <tr className="data-table-footer-row">
                <td className="row-number" />
                <td colSpan={columns.length} className="data-table-footer">
                  {`显示 ${startIndex + 1}-${Math.min(endIndex, total)} / ${total.toLocaleString()} 行`}
                </td>
              </tr>
            </tfoot>
          </table>
        </div>
      </div>
    </div>
  );
});

export default DataTable;

import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  AlertTriangle,
  Database,
  Download,
  LoaderCircle,
  Play,
  ShieldCheck,
  Sparkles,
  Table2,
} from "lucide-react";
import DataTable from "./DataTable";
import { useI18n } from "../i18n";
import { api } from "../utils/api";
import type { ColumnInfo } from "../types";

export interface SqlSchemaColumn {
  name: string;
  type: string;
  not_null?: boolean;
  primary_key?: boolean;
}

export interface SqlSchemaTable {
  table: string;
  row_count: number;
  columns: SqlSchemaColumn[];
}

export interface SqlSchemaResponse {
  source: string;
  source_kind: string;
  table_count: number;
  tables: SqlSchemaTable[];
  rls_active?: boolean;
  pii_columns?: string[];
}

export interface SqlQueryResponse {
  columns: string[];
  rows: Record<string, unknown>[];
  row_count: number;
  truncated: boolean;
  elapsed_ms: number;
  source: string;
  table_names: string[];
}

interface SqlExplorerProps {
  sessionId: string;
  columnInfo?: ColumnInfo[] | null;
  onAskAiWithSql?: (sql: string) => void;
}

interface SqlTemplate {
  id: string;
  label: string;
  sql: string;
}

const SIMPLE_IDENT_RE = /^[A-Za-z_][A-Za-z0-9_]*$/;

function quoteIdent(name: string): string {
  if (SIMPLE_IDENT_RE.test(name)) return name;
  return `"${name.replace(/"/g, '""')}"`;
}

function isNumericCol(col: { dtype?: string; type?: string; role?: string }): boolean {
  if (col.role === "numeric") return true;
  if (col.role === "id" || col.role === "constant" || col.role === "datetime") return false;
  return /int|float|real|num|dec|double/i.test(col.dtype || col.type || "");
}

function escapeCsvCell(value: unknown): string {
  if (value === null || value === undefined) return "";
  const text = String(value);
  if (/[",\r\n]/.test(text)) {
    return `"${text.replace(/"/g, '""')}"`;
  }
  return text;
}

export function buildCsvBlob(columns: string[], rows: Record<string, unknown>[]): Blob {
  const header = columns.map(escapeCsvCell).join(",");
  const lines = rows.map((row) => columns.map((col) => escapeCsvCell(row[col])).join(","));
  // UTF-8 BOM 让 Excel 在 Windows 上直接识别中文不乱码
  return new Blob(["\uFEFF" + [header, ...lines].join("\r\n")], {
    type: "text/csv;charset=utf-8",
  });
}

const LIMIT_OPTIONS = [100, 200, 500, 1000] as const;

const SqlExplorer = React.memo(function SqlExplorer({
  sessionId,
  columnInfo,
  onAskAiWithSql,
}: SqlExplorerProps) {
  const { t } = useI18n();
  const [schema, setSchema] = useState<SqlSchemaResponse | null>(null);
  const [schemaLoading, setSchemaLoading] = useState(false);
  const [schemaError, setSchemaError] = useState("");
  const [selectedTable, setSelectedTable] = useState<string>("data");
  const [sql, setSql] = useState<string>("SELECT * FROM data LIMIT 100");
  const [limit, setLimit] = useState<number>(200);
  const [running, setRunning] = useState(false);
  const [queryError, setQueryError] = useState("");
  const [result, setResult] = useState<SqlQueryResponse | null>(null);
  const textareaRef = useRef<HTMLTextAreaElement>(null);

  useEffect(() => {
    let cancelled = false;
    setSchemaLoading(true);
    setSchemaError("");
    setResult(null);
    setQueryError("");
    api<SqlSchemaResponse>(`/api/sessions/${sessionId}/sql/schema`)
      .then((data) => {
        if (cancelled) return;
        setSchema(data);
        const firstTable = data.tables?.[0]?.table || "data";
        setSelectedTable(firstTable);
        setSql(`SELECT * FROM ${quoteIdent(firstTable)} LIMIT 100`);
      })
      .catch((err) => {
        if (cancelled) return;
        const message = err instanceof Error ? err.message : String(err);
        setSchemaError(t("sql.schemaError", { message }));
      })
      .finally(() => {
        if (!cancelled) setSchemaLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [sessionId, t]);

  const activeTableObj = useMemo(() => {
    if (!schema?.tables?.length) return null;
    return schema.tables.find((item) => item.table === selectedTable) || schema.tables[0];
  }, [schema, selectedTable]);

  // 基于当前表结构与 profile.column_info 自动推导 4 个零成本快捷模板
  const templates = useMemo<SqlTemplate[]>(() => {
    const tableName = activeTableObj?.table || "data";
    const quotedTable = quoteIdent(tableName);
    const schemaCols = activeTableObj?.columns || [];
    const profileCols = tableName === "data" && columnInfo?.length ? columnInfo : [];

    const numCol =
      profileCols.find((c) => c.role === "numeric") ||
      profileCols.find((c) => isNumericCol(c)) ||
      schemaCols.find((c) => isNumericCol(c));
    const catCol =
      profileCols.find((c) => c.role === "categorical" && c.unique > 1 && c.unique <= 50) ||
      profileCols.find((c) => c.role === "categorical") ||
      schemaCols.find((c) => !isNumericCol(c));
    const missingCol =
      [...profileCols].sort((a, b) => (b.missing ?? 0) - (a.missing ?? 0))[0] ||
      schemaCols[0];
    const firstCol = profileCols[0] || schemaCols[0];

    const list: SqlTemplate[] = [
      {
        id: "head",
        label: t("sql.tplHead"),
        sql: `SELECT * FROM ${quotedTable} LIMIT 100`,
      },
    ];

    if (catCol && numCol && catCol.name !== numCol.name) {
      const qCat = quoteIdent(catCol.name);
      const qNum = quoteIdent(numCol.name);
      list.push({
        id: "group",
        label: t("sql.tplGroup", { cat: catCol.name, num: numCol.name }),
        sql: `SELECT ${qCat}, COUNT(*) AS row_count, SUM(${qNum}) AS ${quoteIdent(`total_${numCol.name}`)}, ROUND(AVG(${qNum}), 2) AS avg_val\nFROM ${quotedTable}\nGROUP BY ${qCat}\nORDER BY 3 DESC\nLIMIT 50`,
      });
    } else if (firstCol) {
      const qCol = quoteIdent(firstCol.name);
      list.push({
        id: "count",
        label: t("sql.tplCount", { col: firstCol.name }),
        sql: `SELECT ${qCol}, COUNT(*) AS row_count\nFROM ${quotedTable}\nGROUP BY ${qCol}\nORDER BY row_count DESC\nLIMIT 50`,
      });
    }

    if (missingCol) {
      const qMiss = quoteIdent(missingCol.name);
      list.push({
        id: "missing",
        label: t("sql.tplMissing"),
        sql: `SELECT * FROM ${quotedTable}\nWHERE ${qMiss} IS NULL\nLIMIT 100`,
      });
    }

    const rankCol = numCol || firstCol;
    if (rankCol) {
      const qRank = quoteIdent(rankCol.name);
      list.push({
        id: "top20",
        label: t("sql.tplTop20"),
        sql: `SELECT * FROM ${quotedTable}\nORDER BY ${qRank} DESC\nLIMIT 20`,
      });
    }

    return list;
  }, [activeTableObj, columnInfo, t]);

  const insertIdentifier = useCallback((identifier: string) => {
    const token = quoteIdent(identifier);
    const el = textareaRef.current;
    if (!el) {
      setSql((prev) => (prev ? `${prev} ${token}` : token));
      return;
    }
    const start = el.selectionStart ?? el.value.length;
    const end = el.selectionEnd ?? el.value.length;
    setSql((prev) => {
      const next = prev.slice(0, start) + token + prev.slice(end);
      window.setTimeout(() => {
        el.focus();
        const pos = start + token.length;
        el.setSelectionRange(pos, pos);
      }, 0);
      return next;
    });
  }, []);

  const executeQuery = useCallback(async () => {
    const trimmed = sql.trim();
    if (!trimmed || running) return;
    setRunning(true);
    setQueryError("");
    try {
      const data = await api<SqlQueryResponse>(`/api/sessions/${sessionId}/sql/query`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ sql: trimmed, limit }),
      });
      setResult(data);
    } catch (err) {
      setQueryError(err instanceof Error ? err.message : String(err));
    } finally {
      setRunning(false);
    }
  }, [sql, running, sessionId, limit]);

  const exportCsv = useCallback(() => {
    if (!result || !result.columns.length) return;
    const blob = buildCsvBlob(result.columns, result.rows);
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = `sql_result_${selectedTable || "data"}.csv`;
    document.body.appendChild(a);
    a.click();
    a.remove();
    URL.revokeObjectURL(url);
  }, [result, selectedTable]);

  const handleKeyDown = (event: React.KeyboardEvent<HTMLTextAreaElement>) => {
    if (event.nativeEvent.isComposing || event.keyCode === 229) return;
    if ((event.metaKey || event.ctrlKey) && event.key === "Enter") {
      event.preventDefault();
      void executeQuery();
    }
  };

  return (
    <div className="sql-explorer">
      <div className="sql-schema-bar">
        <div className="sql-schema-head">
          <span className="sql-schema-title">
            <Database size={13} aria-hidden="true" />
            {t("sql.schemaLabel")}
          </span>
          <div className="sql-policy-badges">
            {schema?.rls_active && (
              <span className="sql-policy-badge">
                <ShieldCheck size={11} aria-hidden="true" />
                {t("sql.rlsBadge")}
              </span>
            )}
            {schema?.pii_columns && schema.pii_columns.length > 0 && (
              <span className="sql-policy-badge">
                <ShieldCheck size={11} aria-hidden="true" />
                {t("sql.piiBadge")}
              </span>
            )}
          </div>
        </div>
        {schemaLoading ? (
          <div className="sql-schema-status">{t("sql.schemaLoading")}</div>
        ) : schemaError ? (
          <div className="sql-schema-error" role="alert">
            <AlertTriangle size={13} aria-hidden="true" />
            {schemaError}
          </div>
        ) : (
          <>
            {schema?.tables && schema.tables.length > 0 && (
              <div className="sql-table-chips">
                {schema.tables.map((tbl) => (
                  <button
                    key={tbl.table}
                    type="button"
                    className={`sql-table-chip ${tbl.table === activeTableObj?.table ? "is-active" : ""}`}
                    onClick={() => {
                      setSelectedTable(tbl.table);
                      insertIdentifier(tbl.table);
                    }}
                  >
                    <Table2 size={11} aria-hidden="true" />
                    <span>{tbl.table}</span>
                    {tbl.row_count >= 0 && (
                      <small>{t("sql.rowsUnit", { count: tbl.row_count.toLocaleString() })}</small>
                    )}
                  </button>
                ))}
              </div>
            )}
            {activeTableObj && activeTableObj.columns.length > 0 && (
              <div className="sql-column-chips">
                {activeTableObj.columns.map((col) => (
                  <button
                    key={col.name}
                    type="button"
                    className="sql-col-chip"
                    onClick={() => insertIdentifier(col.name)}
                    title={`${col.name} (${col.type || "TEXT"})`}
                  >
                    <span>{col.name}</span>
                    {col.type && <small>{col.type}</small>}
                  </button>
                ))}
              </div>
            )}
          </>
        )}
      </div>

      <div className="sql-templates">
        <span className="sql-templates-label">{t("sql.templatesLabel")}</span>
        <div className="sql-template-chips">
          {templates.map((tpl) => (
            <button
              key={tpl.id}
              type="button"
              className="sql-template-chip"
              onClick={() => {
                setSql(tpl.sql);
                window.setTimeout(() => textareaRef.current?.focus(), 0);
              }}
            >
              {tpl.label}
            </button>
          ))}
        </div>
      </div>

      <div className="sql-editor-box">
        <textarea
          ref={textareaRef}
          className="sql-editor-input"
          value={sql}
          onChange={(e) => setSql(e.target.value)}
          onKeyDown={handleKeyDown}
          aria-label={t("sql.editorAria")}
          placeholder={t("sql.editorPlaceholder")}
          rows={4}
          spellCheck={false}
        />
        <div className="sql-editor-toolbar">
          <small className="sql-shortcut-hint">{t("sql.shortcutHint")}</small>
          <div className="sql-editor-actions">
            <label className="sql-limit-select">
              <span>{t("sql.limitLabel")}</span>
              <select
                value={limit}
                onChange={(e) => setLimit(Number(e.target.value))}
                aria-label={t("sql.limitLabel")}
              >
                {LIMIT_OPTIONS.map((opt) => (
                  <option key={opt} value={opt}>
                    {opt}
                  </option>
                ))}
              </select>
            </label>
            {onAskAiWithSql && (
              <button
                type="button"
                className="sql-secondary-btn"
                disabled={!sql.trim()}
                onClick={() => onAskAiWithSql(sql.trim())}
              >
                <Sparkles size={13} aria-hidden="true" />
                {t("sql.askAi")}
              </button>
            )}
            <button
              type="button"
              className="run-button sql-run-btn"
              disabled={running || !sql.trim()}
              onClick={() => void executeQuery()}
            >
              {running ? (
                <LoaderCircle size={13} className="spin" aria-hidden="true" />
              ) : (
                <Play size={13} fill="currentColor" aria-hidden="true" />
              )}
              {running ? t("sql.running") : t("sql.run")}
            </button>
          </div>
        </div>
      </div>

      {queryError && (
        <div className="sql-query-error" role="alert">
          <AlertTriangle size={14} aria-hidden="true" />
          <span>{queryError}</span>
        </div>
      )}

      {result && (
        <div className="sql-result-wrap">
          <div className="sql-result-meta">
            <span className="sql-meta-pill">
              {t("sql.metaStats", { ms: result.elapsed_ms, rows: result.row_count })}
              {result.truncated ? t("sql.metaTruncated") : ""}
            </span>
            {result.columns.length > 0 && (
              <button type="button" className="sql-secondary-btn" onClick={exportCsv}>
                <Download size={13} aria-hidden="true" />
                {t("sql.exportCsv")}
              </button>
            )}
          </div>
          {result.rows.length > 0 ? (
            <DataTable rows={result.rows} />
          ) : (
            <p className="sql-empty-result">{t("sql.emptyResult")}</p>
          )}
        </div>
      )}
    </div>
  );
});

export default SqlExplorer;

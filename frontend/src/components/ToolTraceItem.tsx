import React, { useState } from "react";
import { Check, ChevronRight, Copy, LoaderCircle } from "lucide-react";
import { TOOL_LABELS } from "../constants";
import { useI18n } from "../i18n";
import { tryFormatJson } from "../utils/format";
import { copyText } from "./clipboard";
import type { ToolTraceItem as ToolTraceItemType } from "../types";

export interface ExtractedCodeSnippet {
  lang: "python" | "sql";
  code: string;
}

function unescapeStringLiteral(raw: string, quote: string): string {
  let out = "";
  for (let i = 0; i < raw.length; i += 1) {
    const ch = raw[i];
    if (ch === "\\" && i + 1 < raw.length) {
      const next = raw[i + 1];
      if (next === "n") {
        out += "\n";
        i += 1;
        continue;
      }
      if (next === "t") {
        out += "\t";
        i += 1;
        continue;
      }
      if (next === "r") {
        i += 1;
        continue;
      }
      if (next === "\\" || next === "'" || next === '"') {
        out += next;
        i += 1;
        continue;
      }
    }
    if (ch === quote) break;
    out += ch;
  }
  return out;
}

// 从 run_python_code / query_database 的 input_preview 中提取可读的多行代码，
// 兼容合法 JSON、Python dict repr 以及截断后的 200 字预览串。
export function extractToolCodeSnippet(
  toolName: string,
  inputPreview?: string,
): ExtractedCodeSnippet | null {
  if (!inputPreview) return null;
  let field: "code" | "sql" | null = null;
  let lang: "python" | "sql" | null = null;
  if (toolName === "run_python_code") {
    field = "code";
    lang = "python";
  } else if (toolName === "query_database" || toolName === "sql_query") {
    field = "sql";
    lang = "sql";
  }
  if (!field || !lang) return null;

  const trimmed = inputPreview.trim();
  if (trimmed.startsWith("{")) {
    try {
      const parsed = JSON.parse(trimmed) as Record<string, unknown>;
      const rawVal = parsed[field];
      if (typeof rawVal === "string" && rawVal.trim()) {
        return { lang, code: rawVal };
      }
    } catch {
      // 可能是 Python dict repr 或已被截断的 JSON，继续走宽容解析
    }
  }
  const keyRe = new RegExp(`["']${field}["']\\s*:\\s*(["'])([\\s\\S]*)`);
  const match = keyRe.exec(trimmed);
  if (!match) return null;
  const extracted = unescapeStringLiteral(match[2], match[1]).trim();
  return extracted ? { lang, code: extracted } : null;
}

interface ToolCodeViewerProps {
  snippet: ExtractedCodeSnippet;
}

function ToolCodeViewer({ snippet }: ToolCodeViewerProps) {
  const { t } = useI18n();
  const [copied, setCopied] = useState(false);

  const handleCopy = (e: React.MouseEvent) => {
    e.stopPropagation();
    void copyText(snippet.code)
      .then(() => {
        setCopied(true);
        window.setTimeout(() => setCopied(false), 1600);
      })
      .catch(() => {});
  };

  return (
    <div className="tool-code-viewer">
      <div className="tool-code-header">
        <span className="tool-code-lang">{snippet.lang === "python" ? "Python" : "SQL"}</span>
        <button
          type="button"
          className="tool-code-copy"
          onClick={handleCopy}
          aria-label={t("trace.copyCode")}
          title={t("trace.copyCode")}
        >
          {copied ? <Check size={11} aria-hidden="true" /> : <Copy size={11} aria-hidden="true" />}
          {copied ? t("trace.copied") : t("trace.copyCode")}
        </button>
      </div>
      <pre className="tool-code-block">{snippet.code}</pre>
    </div>
  );
}

interface ToolTraceItemProps {
  tool: ToolTraceItemType;
  defaultExpanded?: boolean;
  maxDurationMs?: number;
  recovered?: boolean;
}

// 工具调用展开/折叠项：支持错误态/重试恢复徽标、耗时瀑布条、Python/SQL 格式化查看与一键复制。
const ToolTraceItem = React.memo(function ToolTraceItem({
  tool,
  defaultExpanded = false,
  maxDurationMs,
  recovered = false,
}: ToolTraceItemProps) {
  const { t } = useI18n();
  const [expanded, setExpanded] = useState(defaultExpanded);
  const hasDetail = !!(tool.input_preview || tool.output_preview);
  const statusClass =
    tool.status === "running" ? "is-running" : tool.status === "error" ? "is-error" : "is-done";
  const snippet = extractToolCodeSnippet(tool.name, tool.input_preview);
  const barWidthPct =
    maxDurationMs && maxDurationMs > 0 && tool.duration_ms && tool.duration_ms > 0
      ? Math.max(4, Math.min(100, Math.round((tool.duration_ms / maxDurationMs) * 100)))
      : 0;

  return (
    <li className={`tool-trace-item ${statusClass} ${expanded ? "is-expanded" : ""}`}>
      <div
        className="tool-trace-row"
        onClick={() => hasDetail && setExpanded((v) => !v)}
        onKeyDown={(e) => {
          if (hasDetail && (e.key === "Enter" || e.key === " ")) {
            e.preventDefault();
            setExpanded((v) => !v);
          }
        }}
        role={hasDetail ? "button" : undefined}
        tabIndex={hasDetail ? 0 : undefined}
        aria-expanded={hasDetail ? expanded : undefined}
      >
        {hasDetail ? <ChevronRight size={11} className="tool-chevron" /> : <span style={{ width: 11 }} />}
        <span className="tool-dot" aria-hidden="true" />
        <span className="tool-name">{TOOL_LABELS[tool.name] || tool.name}</span>
        {tool.status === "error" && (
          <span className="tool-status-badge is-error">{t("trace.failed")}</span>
        )}
        {tool.status === "done" && recovered && (
          <span className="tool-status-badge is-recovered">{t("trace.recovered")}</span>
        )}
        {barWidthPct > 0 && (
          <span className="tool-waterfall-track" aria-hidden="true">
            <span className={`tool-waterfall-bar ${statusClass}`} style={{ width: `${barWidthPct}%` }} />
          </span>
        )}
        {tool.status === "running" ? (
          <LoaderCircle size={10} className="spin" />
        ) : (
          <span className="tool-duration">{tool.duration_ms ? `${tool.duration_ms}ms` : ""}</span>
        )}
      </div>
      {expanded && hasDetail && (
        <div className="tool-trace-detail">
          {tool.input_preview && (
            <div className="tool-trace-detail-section">
              <span className="tool-trace-detail-label">{t("trace.input")}</span>
              {snippet ? (
                <ToolCodeViewer snippet={snippet} />
              ) : (
                <pre>{tryFormatJson(tool.input_preview)}</pre>
              )}
            </div>
          )}
          {tool.output_preview && (
            <div className="tool-trace-detail-section">
              <span className="tool-trace-detail-label">{t("trace.output")}</span>
              <pre>{tryFormatJson(tool.output_preview)}</pre>
            </div>
          )}
        </div>
      )}
    </li>
  );
});

interface ChatToolChipProps {
  tool: ToolTraceItemType;
  recovered?: boolean;
}

// 对话气泡内的工具 chip：支持点击展开查看 input/output preview、失败/恢复徽标与格式化代码
const ChatToolChip = React.memo(function ChatToolChip({ tool, recovered = false }: ChatToolChipProps) {
  const { t } = useI18n();
  const [expanded, setExpanded] = useState(false);
  const hasDetail = !!(tool.input_preview || tool.output_preview);
  const statusClass =
    tool.status === "running" ? "is-running" : tool.status === "error" ? "is-error" : "is-done";
  const snippet = extractToolCodeSnippet(tool.name, tool.input_preview);

  return (
    <span
      className={`chat-tool-chip ${statusClass}`}
      onClick={() => hasDetail && setExpanded((v) => !v)}
      onKeyDown={(e) => {
        if (hasDetail && (e.key === "Enter" || e.key === " ")) {
          e.preventDefault();
          setExpanded((v) => !v);
        }
      }}
      role={hasDetail ? "button" : undefined}
      tabIndex={hasDetail ? 0 : undefined}
      aria-expanded={hasDetail ? expanded : undefined}
    >
      <span className="tool-dot" aria-hidden="true" />
      {TOOL_LABELS[tool.name] || tool.name}
      {tool.status === "error" && (
        <span className="tool-status-badge is-error">{t("trace.failed")}</span>
      )}
      {tool.status === "done" && recovered && (
        <span className="tool-status-badge is-recovered">{t("trace.recovered")}</span>
      )}
      {tool.status === "running" ? (
        <LoaderCircle size={9} className="spin" />
      ) : (
        <em>{tool.duration_ms ? `${tool.duration_ms}ms` : ""}</em>
      )}
      {expanded && hasDetail && (
        <div className="chat-tool-detail" onClick={(e) => e.stopPropagation()}>
          {tool.input_preview && (
            <div>
              <strong>{t("trace.input")}</strong>
              {snippet ? (
                <ToolCodeViewer snippet={snippet} />
              ) : (
                <pre>{tryFormatJson(tool.input_preview)}</pre>
              )}
            </div>
          )}
          {tool.output_preview && (
            <div>
              <strong>{t("trace.output")}</strong>
              <pre>{tryFormatJson(tool.output_preview)}</pre>
            </div>
          )}
        </div>
      )}
    </span>
  );
});

export { ToolTraceItem, ChatToolChip };

import React, { useEffect, useState } from "react";
import {
  Brain,
  ChevronRight,
  Clock,
  ExternalLink,
} from "lucide-react";
import ReactMarkdown from "react-markdown";
import type { Components } from "react-markdown";
import remarkGfm from "remark-gfm";
import AuthImage from "./AuthImage";
import CodeBlock from "./CodeBlock";
import { pickChartIcon } from "../constants";
import { useI18n } from "../i18n";
import { formatTokens } from "../utils/format";
import type { Artifact, TokenUsage } from "../types";

export interface EstimatedCost {
  usd: number;
  formatted: string;
  modelLabel: string;
}

// 公开参考单价（USD / 1M tokens）；仅针对常见已知模型做轻量估算，
// 自定义/本地模型（Ollama / 私有部署等）返回 null 干净省略。
export function estimateTokenCost(
  usage: TokenUsage | null | undefined,
  model?: string,
): EstimatedCost | null {
  if (!usage || !model) return null;
  const normalized = model.trim().toLowerCase();
  if (!normalized) return null;

  let inPer1M: number | null = null;
  let outPer1M: number | null = null;
  if (normalized.startsWith("deepseek")) {
    inPer1M = 0.28;
    outPer1M = 0.42;
  } else if (normalized.startsWith("gpt-4.1-mini")) {
    inPer1M = 0.4;
    outPer1M = 1.6;
  } else if (normalized.startsWith("gpt-4.1-nano")) {
    inPer1M = 0.1;
    outPer1M = 0.4;
  } else if (normalized === "gpt-4.1" || normalized.startsWith("gpt-4.1-20")) {
    inPer1M = 2.0;
    outPer1M = 8.0;
  } else if (normalized.startsWith("gpt-4o-mini")) {
    inPer1M = 0.15;
    outPer1M = 0.6;
  }
  if (inPer1M === null || outPer1M === null) return null;

  const promptTokens = Math.max(0, usage.prompt_tokens || 0);
  const completionTokens = Math.max(0, usage.completion_tokens || 0);
  if (promptTokens === 0 && completionTokens === 0) return null;

  const usd = (promptTokens * inPer1M + completionTokens * outPer1M) / 1_000_000;
  const formatted =
    usd < 0.0001 ? "<$0.0001" : usd < 0.01 ? `$${usd.toFixed(4)}` : `$${usd.toFixed(3)}`;
  return { usd, formatted, modelLabel: model.trim() };
}

// 模块级常量：稳定引用避免 ReactMarkdown 每次重渲染重建 AST，且只随懒加载的
// 报告 / 对话组件按需打入 chunk，不进入首屏 modulepreload。
const REMARK_PLUGINS = [remarkGfm];

interface ReasoningBlockProps {
  content?: string;
  streaming?: boolean;
  expanded?: boolean;
}

// 思考过程展示：可折叠的推理区域，把 DeepSeek 的 reasoning_content 实时
// 流式展示。默认折叠，避免推理内容过长挤占正文；流式时显示光标。
const ReasoningBlock = React.memo(function ReasoningBlock({ content, streaming }: ReasoningBlockProps) {
  const [expanded, setExpanded] = useState(false);
  // 流式期间自动展开，让用户看到模型在想什么；结束后自动收起
  useEffect(() => {
    if (streaming) setExpanded(true);
  }, [streaming]);
  if (!content && !streaming) return null;
  return (
    <div className={`reasoning-block ${expanded ? "is-expanded" : ""}`}>
      <button
        type="button"
        className="reasoning-toggle"
        onClick={() => setExpanded((v) => !v)}
        aria-expanded={expanded}
      >
        <ChevronRight size={11} className="reasoning-chevron" />
        <Brain size={11} />
        <span>{streaming ? "正在思考…" : "思考过程"}</span>
        {content && <em style={{ marginLeft: "auto", color: "var(--fg-subtle)", fontWeight: 400 }}>{content.length} 字</em>}
      </button>
      {expanded && (
        <div className={`reasoning-body ${streaming ? "is-streaming" : ""}`}>
          {/* 用 ReactMarkdown 渲染思考内容：模型常会输出 **加粗**、`代码`、
              - 列表 等 markdown 语法，纯文本会显示原始字符，影响可读性。
              复用 REMARK_PLUGINS（与 ReportView 一致）以支持 GFM 表格/删除线等。 */}
          {content ? (
            <ReactMarkdown remarkPlugins={REMARK_PLUGINS}>{content}</ReactMarkdown>
          ) : streaming ? "…" : ""}
          {streaming && <span className="reasoning-cursor" aria-hidden="true" />}
        </div>
      )}
    </div>
  );
});

interface UsageChipProps {
  usage?: TokenUsage | null;
  model?: string;
}

// Token 用量 chip：报告头部展示整次分析的累计用量，追问气泡展示单次追问用量。
// 主流 Agent（ChatGPT/Claude）都展示这个指标，让用户感知模型消耗；
// 对已知公开定价档位（DeepSeek / GPT-4.1-mini 等）额外附带估算费用提示。
const UsageChip = React.memo(function UsageChip({ usage, model }: UsageChipProps) {
  const { t } = useI18n();
  if (!usage || (!usage.prompt_tokens && !usage.completion_tokens && !usage.total_tokens)) return null;
  const total = usage.total_tokens || ((usage.prompt_tokens || 0) + (usage.completion_tokens || 0));
  const cost = estimateTokenCost(usage, model);
  const tooltip = cost
    ? t("usage.tooltipWithCost", { cost: cost.formatted, model: cost.modelLabel })
    : t("usage.tooltipBase");
  return (
    <span className="usage-chip" title={tooltip}>
      <Clock size={11} />
      {usage.prompt_tokens > 0 && <>
        <span>输入 <strong>{formatTokens(usage.prompt_tokens)}</strong></span>
        <span className="usage-sep">·</span>
      </>}
      {usage.completion_tokens > 0 && <>
        <span>输出 <strong>{formatTokens(usage.completion_tokens)}</strong></span>
        <span className="usage-sep">·</span>
      </>}
      <span>共 <strong>{formatTokens(total)}</strong></span>
      {cost && (
        <>
          <span className="usage-sep">·</span>
          <span className="usage-cost">{t("usage.estimatedTag", { cost: cost.formatted })}</span>
        </>
      )}
    </span>
  );
});

type ArtifactPreviewHandler = (artifact: Artifact) => void;

function extractCodeText(children: React.ReactNode): string {
  if (typeof children === "string") return children;
  if (typeof children === "number") return String(children);
  if (Array.isArray(children)) return children.map(extractCodeText).join("");
  if (React.isValidElement(children)) {
    return extractCodeText((children.props as { children?: React.ReactNode }).children);
  }
  return "";
}

// ReactMarkdown 自定义 components：识别 ![描述](artifact:图表文件名) 语法，
// 把图表占位符渲染为可点击的内嵌图表卡片，点击在模态框打开交互版。
// react-markdown@10 已移除 code 的 inline prop：围栏/缩进代码块统一通过 pre 包装
// code 元素进入，此处由 pre 识别并渲染 <CodeBlock>；其余独立 <code> 一律按行内代码渲染。
function markdownComponents(
  artifacts: Artifact[] | null | undefined,
  onPreview: ArtifactPreviewHandler | undefined,
  theme: "light" | "dark" | undefined,
): Components {
  const CodeComponent = (({
    inline,
    className,
    children,
    node: _node,
    ...props
  }: {
    inline?: boolean;
    className?: string;
    children?: React.ReactNode;
    node?: unknown;
  } & Record<string, unknown>) => {
    const match = /language-([\w-]+)/.exec(className || "");
    const raw = extractCodeText(children);
    const isBlock = inline === false || (!inline && (Boolean(match) || raw.includes("\n")));
    if (!isBlock) {
      return <code className="inline-code" {...props}>{children}</code>;
    }
    const language = match ? match[1] : "";
    const value = raw.replace(/\n$/, "");
    return <CodeBlock language={language} value={value} theme={theme} />;
  }) as Components["code"];

  return {
    img: ({ src, alt }) => {
      if (typeof src === "string" && src.startsWith("artifact:")) {
        const name = src.slice("artifact:".length);
        const artifact = artifacts?.find((a) => a.name === name);
        if (artifact) {
          const { Icon, label } = pickChartIcon(artifact.name);
          // 优先展示缩略图（仅 Plotly 图表提供 thumbnail_url），让报告读者
          // 一眼看到图表概貌；ECharts 或缩略图加载失败时回退到类型图标。
          return (
            <button type="button" className="embedded-chart" onClick={() => onPreview?.(artifact)}>
              {artifact.thumbnail_url ? (
                <AuthImage
                  className="embedded-chart-thumb"
                  src={artifact.thumbnail_url}
                  alt={alt || label || artifact.description || artifact.name}
                  loading="lazy"
                />
              ) : (
                <Icon size={18} />
              )}
              <span>{alt || label || artifact.description || artifact.name}</span>
              <ExternalLink size={12} />
            </button>
          );
        }
        return <em className="embedded-chart-missing">图表 {name} 已丢失</em>;
      }
      return <img src={src} alt={alt} />;
    },
    table: ({ children, node: _node, ...props }) => (
      <div className="report-table-wrap">
        <table {...props}>{children}</table>
      </div>
    ),
    code: CodeComponent,
    pre: ({ children }) => {
      const childList = React.Children.toArray(children);
      const first = childList.length === 1 ? childList[0] : null;
      if (React.isValidElement(first)) {
        const childProps = first.props as {
          className?: string;
          children?: React.ReactNode;
          node?: { tagName?: string };
        };
        const isCodeElement =
          first.type === "code" ||
          first.type === CodeComponent ||
          childProps?.node?.tagName === "code";
        if (isCodeElement) {
          const match = /language-([\w-]+)/.exec(childProps.className || "");
          const language = match ? match[1] : "";
          const value = extractCodeText(childProps.children).replace(/\n$/, "");
          return <CodeBlock language={language} value={value} theme={theme} />;
        }
      }
      return <>{children}</>;
    },
  };
}

export { REMARK_PLUGINS, markdownComponents, ReasoningBlock, UsageChip };

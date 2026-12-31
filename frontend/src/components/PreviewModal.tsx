import { useEffect, useRef, useState } from "react";
import { AlertTriangle, Columns2, Download, ExternalLink, FileImage, Maximize2, Minimize2, MessageSquarePlus, Palette, RefreshCw, X } from "lucide-react";
import { API_URL } from "../constants";
import { useI18n } from "../i18n";
import { useAppStore } from "../store/useAppStore";
import type { UseArtifactPreviewResult } from "../hooks/useArtifactPreview";
import type { Artifact } from "../types";

interface SelectedChartPoint {
  series: string;
  name: string;
  value: string;
}

function sanitizeBridgeText(raw: unknown): string {
  if (raw === null || raw === undefined) return "";
  return String(raw)
    .replace(/[\u0000-\u001f\u007f]+/g, " ")
    .trim()
    .slice(0, 120);
}

function formatSelectedPoint(point: SelectedChartPoint): string {
  const head = [point.series, point.name].filter(Boolean).join(" · ");
  if (head && point.value) return `${head} = ${point.value}`;
  return head || point.value;
}

interface PreviewModalProps {
  // useArtifactPreview 的完整返回值：模态的开关/对比/全屏/编辑/PNG 状态与回调
  preview: UseArtifactPreviewResult;
  theme: "light" | "dark";
  // 同步 React 主题：图表 iframe 内切换亮/暗时回传，父页面据此更新顶栏主题（#1）
  setTheme: (theme: "light" | "dark") => void;
  onDownload: (item: Artifact) => Promise<void>;
  onAskAboutChart?: (prompt: string) => void;
}

// 产物预览模态：提取自 App.tsx 的 preview-backdrop JSX（图表预览 / 对比 /
// 全屏 / PNG 导出 / 内联编辑）。状态仍由 useArtifactPreview + Zustand store
// 驱动，仅做展示层拆分，行为与原实现一致。previewItem 为空时不渲染。
function PreviewModal({ preview, theme, setTheme, onDownload, onAskAboutChart }: PreviewModalProps) {
  const { t } = useI18n();
  const {
    session, previewItem, previewHtml, previewLoading, previewError,
    setPreviewLoading, setPreviewError,
  } = useAppStore();
  const {
    openArtifactPreview, closeArtifactPreview, loadCompareChart, downloadPng, editChart,
    onPreviewIframeLoaded,
    chartEditOpen, setChartEditOpen, chartEditTitle, setChartEditTitle,
    chartEditColor, setChartEditColor, setChartEditColorTouched, chartEditSaving,
    previewFullscreen, setPreviewFullscreen, compareMode, setCompareMode,
    compareItem, compareHtml, compareLoading, pngDownloading,
  } = preview;

  const [selectedPoint, setSelectedPoint] = useState<SelectedChartPoint | null>(null);

  useEffect(() => {
    setSelectedPoint(null);
  }, [previewItem?.name]);

  // 焦点管理：打开时记录触发元素并聚焦面板，关闭时把焦点还回触发元素；
  // Tab 在面板内循环（焦点陷阱），Esc 处于全屏态时先退出全屏再关闭模态。
  const panelRef = useRef<HTMLElement>(null);
  const restoreFocusRef = useRef<HTMLElement | null>(null);
  const fullscreenRef = useRef(previewFullscreen);
  fullscreenRef.current = previewFullscreen;
  // 慢加载兜底：若 9 秒仍停留在 loading，给出重试与新标签页打开入口，避免永久转圈。
  const [slowLoad, setSlowLoad] = useState(false);

  useEffect(() => {
    if (!previewLoading || previewError || !previewItem) {
      setSlowLoad(false);
      return;
    }
    const timer = window.setTimeout(() => setSlowLoad(true), 9000);
    return () => window.clearTimeout(timer);
  }, [previewLoading, previewError, previewItem]);

  useEffect(() => {
    if (!previewItem) return;
    restoreFocusRef.current = document.activeElement as HTMLElement | null;
    panelRef.current?.focus();
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === "Escape" && fullscreenRef.current) {
        e.preventDefault();
        e.stopPropagation();
        setPreviewFullscreen(false);
        return;
      }
      if (e.key !== "Tab" || !panelRef.current) return;
      const focusables = panelRef.current.querySelectorAll<HTMLElement>(
        'button, [href], input, select, textarea, [tabindex]:not([tabindex="-1"])',
      );
      if (!focusables.length) return;
      const first = focusables[0];
      const last = focusables[focusables.length - 1];
      if (e.shiftKey && document.activeElement === first) {
        e.preventDefault();
        last.focus();
      } else if (!e.shiftKey && document.activeElement === last) {
        e.preventDefault();
        first.focus();
      }
    };
    document.addEventListener("keydown", onKeyDown);
    return () => {
      document.removeEventListener("keydown", onKeyDown);
      restoreFocusRef.current?.focus?.();
    };
  }, [previewItem, setPreviewFullscreen]);

  // 主题联动（#1）父 → 子：React 主题变化或图表加载完成时，向所有预览 iframe
  // postMessage 当前主题；iframe 内桥接脚本改写 data-theme，触发图表重新着色。
  // 沙箱 iframe（allow-scripts、无 allow-same-origin）只能靠 postMessage 通信。
  useEffect(() => {
    const frames = document.querySelectorAll<HTMLIFrameElement>(".preview-frame iframe");
    frames.forEach((f) => {
      try { f.contentWindow?.postMessage({ type: "set-theme", theme }, "*"); } catch { /* noop */ }
    });
  }, [theme, previewHtml, compareHtml]);

  // 主题联动（#1）+ 图表点击追问（Rank #3）子 → 父消息通道：
  // 仅接受来自 sandboxed iframe（origin === "null"）或同源消息，并对点击点字段消毒。
  useEffect(() => {
    const handler = (e: MessageEvent) => {
      if (e.origin !== "null" && e.origin !== window.location.origin) return;
      if (e.data?.type === "chart-theme-changed" && (e.data.theme === "dark" || e.data.theme === "light")) {
        setTheme(e.data.theme);
        return;
      }
      if (e.data?.type === "chart-point-click") {
        const series = sanitizeBridgeText(e.data.series);
        const name = sanitizeBridgeText(e.data.name);
        const value = sanitizeBridgeText(e.data.value);
        if (name || value) {
          setSelectedPoint({ series, name, value });
        }
      }
    };
    window.addEventListener("message", handler);
    return () => window.removeEventListener("message", handler);
  }, [setTheme]);

  if (!previewItem) return null;

  const directPreviewHref = previewItem.preview_url
    ? `${API_URL}${previewItem.preview_url}`
    : null;

  return (
    <div
      className="preview-backdrop"
      role="presentation"
      onClick={(event) => {
        // 用 onClick 而非 onMouseDown，同时覆盖鼠标点击和触摸结束，
        // 避免纯触屏设备上 mousedown 被 preventDefault 或延迟 300ms。
        if (event.target === event.currentTarget) closeArtifactPreview();
      }}
    >
      <section ref={panelRef} tabIndex={-1} className={`preview-panel ${previewFullscreen ? "is-fullscreen" : ""}`} role="dialog" aria-modal="true" aria-label={`预览 ${previewItem.description || previewItem.name}`}>
        <header>
          <div>
            <span className="section-kicker">交互图表</span>
            <h2 title={previewItem.description || previewItem.name}>{previewItem.description || previewItem.name}</h2>
          </div>
          <div className="preview-actions">
            {onAskAboutChart && (
              <button
                type="button"
                className="preview-ask-btn"
                title={t("chart.askChartTitle")}
                aria-label={
                  t("chart.askChartTitle").includes(t("chart.askChart"))
                    ? t("chart.askChartTitle")
                    : `${t("chart.askChart")}：${t("chart.askChartTitle")}`
                }
                onClick={() =>
                  onAskAboutChart(
                    t("chart.askChartPrompt", {
                      title: previewItem.description || previewItem.name,
                    }),
                  )
                }
              >
                <MessageSquarePlus size={15} />
                {t("chart.askChart")}
              </button>
            )}
            <button type="button" title="下载图表 HTML" aria-label="下载图表 HTML" onClick={() => onDownload(previewItem)}><Download size={15} />下载</button>
            {/* PNG 导出（#23）：通过 postMessage 让 iframe 内图表渲染为 PNG 后回传 dataURL */}
            <button type="button" title="下载为 PNG 图片" aria-label="下载为 PNG 图片" onClick={downloadPng} disabled={pngDownloading}>
              <FileImage size={15} />
              {pngDownloading ? "导出中…" : "PNG"}
            </button>
            {/* 图表对比（#22）：仅当存在其他可视化产物时可点击，并排展示两张图 */}
            {session?.artifacts?.filter(a => a.kind === "visualization" && a.name !== previewItem?.name).length ? (
              <button type="button" className="preview-compare-btn" title="对比其他图表" aria-label="对比其他图表" onClick={() => setCompareMode(v => !v)}>
                <Columns2 size={15} />
                对比
              </button>
            ) : null}
            {/* 图表编辑：仅 Plotly 图表支持（后端 /edit 基于 .plotly.json 重新生成），
                ECharts 图表点了会 404，直接隐藏入口 */}
            {previewItem?.engine === "plotly" && (
              <button type="button" onClick={() => setChartEditOpen(!chartEditOpen)} title="编辑图表" aria-label="编辑图表标题或主色">
                <Palette size={15} />
                编辑
              </button>
            )}
            {/* 全屏切换（#17）：撑满视口，配合响应式 resize 自适应图表尺寸 */}
            <button type="button" title={previewFullscreen ? "退出全屏 (Esc)" : "全屏预览"} aria-label={previewFullscreen ? "退出全屏" : "全屏预览"} onClick={() => setPreviewFullscreen(v => !v)}>
              {previewFullscreen ? <Minimize2 size={15} /> : <Maximize2 size={15} />}
            </button>
            <button type="button" className="icon-button" title="关闭预览 (Esc)" aria-label="关闭预览" onClick={closeArtifactPreview}><X size={17} /></button>
          </div>
        </header>
        {selectedPoint && (
          <div className="chart-selection-bar" role="status">
            <span className="chart-selection-text">
              {t("chart.selectedPrefix")}
              <strong>{formatSelectedPoint(selectedPoint)}</strong>
            </span>
            <div className="chart-selection-actions">
              {onAskAboutChart && (
                <button
                  type="button"
                  className="chart-selection-ask"
                  onClick={() =>
                    onAskAboutChart(
                      t("chart.askPointPrompt", {
                        title: previewItem.description || previewItem.name,
                        point: formatSelectedPoint(selectedPoint),
                      }),
                    )
                  }
                >
                  <MessageSquarePlus size={13} aria-hidden="true" />
                  {t("chart.askPoint")}
                </button>
              )}
              <button
                type="button"
                className="chart-selection-clear"
                aria-label={t("chart.clearSelection")}
                title={t("chart.clearSelection")}
                onClick={() => setSelectedPoint(null)}
              >
                <X size={13} aria-hidden="true" />
              </button>
            </div>
          </div>
        )}
        {chartEditOpen && (
          <div className="chart-edit-panel">
            <label>
              <span>标题</span>
              <input
                type="text"
                value={chartEditTitle}
                onChange={(e) => setChartEditTitle(e.target.value)}
                onKeyDown={(e) => {
                  if (e.nativeEvent.isComposing || e.keyCode === 229) return;
                  if (e.key === "Enter" && !chartEditSaving) {
                    e.preventDefault();
                    void editChart();
                  }
                }}
                placeholder="图表标题"
              />
            </label>
            <label>
              <span>主色</span>
              <input type="color" value={chartEditColor} onChange={(e) => { setChartEditColor(e.target.value); setChartEditColorTouched(true); }} aria-label="图表主色" />
            </label>
            <button type="button" onClick={editChart} disabled={chartEditSaving}>
              {chartEditSaving ? "保存中…" : "应用修改"}
            </button>
          </div>
        )}
        {/* 对比图表选择器：列出当前会话中除主图外的可视化产物 */}
        {compareMode && (
          <div className="compare-selector">
            <span>选择对比图表：</span>
            {session?.artifacts?.filter(a => a.kind === "visualization" && a.name !== previewItem?.name).map(a => (
              <button
                key={a.name}
                type="button"
                className={compareItem?.name === a.name ? "active" : ""}
                onClick={() => loadCompareChart(a)}
              >
                {a.description || a.name}
              </button>
            ))}
          </div>
        )}
        <div className={`preview-stage ${compareMode && compareItem ? "is-comparing" : ""}`}>
          {previewError && (
            <div className="preview-loading preview-error" role="alert">
              <AlertTriangle size={18} />
              <span>{previewError}</span>
              <div className="preview-fallback-actions">
                <button type="button" className="retry-button" onClick={() => openArtifactPreview(previewItem)}>
                  <RefreshCw size={13} />重试
                </button>
                {directPreviewHref && (
                  <a
                    className="preview-open-tab"
                    href={directPreviewHref}
                    target="_blank"
                    rel="noopener noreferrer"
                  >
                    <ExternalLink size={13} />在新标签页打开
                  </a>
                )}
                <button type="button" className="preview-open-tab" onClick={() => onDownload(previewItem)}>
                  <Download size={13} />下载 HTML
                </button>
              </div>
            </div>
          )}
          {/* 主图表 */}
          <div className="preview-frame">
            {/* 加载骨架屏（#26）：替代旋转 spinner，视觉上预告柱状图布局 */}
            {previewLoading && !previewError && (
              <div className="preview-skeleton" role="status">
                <div className="skeleton-chart">
                  <div className="skeleton-bar" style={{ width: "60%", height: "40%" }} />
                  <div className="skeleton-bar" style={{ width: "80%", height: "60%" }} />
                  <div className="skeleton-bar" style={{ width: "45%", height: "30%" }} />
                </div>
                <small>{slowLoad ? "图表加载时间较长，您可以重试或在新标签页打开…" : "正在准备交互图表…"}</small>
                {slowLoad && (
                  <div className="preview-fallback-actions">
                    <button type="button" className="retry-button" onClick={() => openArtifactPreview(previewItem)}>
                      <RefreshCw size={13} />重试
                    </button>
                    {directPreviewHref && (
                      <a
                        className="preview-open-tab"
                        href={directPreviewHref}
                        target="_blank"
                        rel="noopener noreferrer"
                      >
                        <ExternalLink size={13} />在新标签页打开
                      </a>
                    )}
                  </div>
                )}
              </div>
            )}
            {previewHtml && !previewError && (
              <iframe
                title={previewItem.description || previewItem.name}
                sandbox="allow-scripts"
                referrerPolicy="no-referrer"
                srcDoc={previewHtml}
                onLoad={(e) => {
                  // 清掉 openArtifactPreview 启动的兜底超时定时器并关闭 loading。
                  onPreviewIframeLoaded();
                  // 沙箱 iframe 无 allow-same-origin，不能直接写 contentDocument；
                  // 改用 postMessage 让 iframe 内桥接脚本同步 data-theme（#1）。
                  try {
                    const iframe = e.target as HTMLIFrameElement;
                    iframe.contentWindow?.postMessage({ type: "set-theme", theme }, "*");
                  } catch { /* noop，图表脚本回退到 prefers-color-scheme */ }
                }}
                onError={() => {
                  setPreviewLoading(false);
                  setPreviewError("图表加载失败，请检查网络或重新生成产物。");
                }}
              />
            )}
          </div>
          {/* 对比图表：并排在右侧展示，复用主预览的 LRU 缓存 */}
          {compareMode && compareItem && (
            <div className="preview-frame">
              {compareLoading && (
                <div className="preview-skeleton">
                  <div className="skeleton-chart">
                    <div className="skeleton-bar" style={{ width: "60%", height: "40%" }} />
                    <div className="skeleton-bar" style={{ width: "80%", height: "60%" }} />
                    <div className="skeleton-bar" style={{ width: "45%", height: "30%" }} />
                  </div>
                  <small>正在准备对比图表…</small>
                </div>
              )}
              {compareHtml && (
                <iframe
                  title={compareItem.name}
                  sandbox="allow-scripts"
                  referrerPolicy="no-referrer"
                  srcDoc={compareHtml}
                  onLoad={(e) => {
                    // 对比图同样通过 postMessage 跟随当前主题（#1）
                    try {
                      const iframe = e.target as HTMLIFrameElement;
                      iframe.contentWindow?.postMessage({ type: "set-theme", theme }, "*");
                    } catch { /* noop */ }
                  }}
                />
              )}
            </div>
          )}
        </div>
      </section>
    </div>
  );
}

export default PreviewModal;

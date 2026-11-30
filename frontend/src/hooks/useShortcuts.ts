import { useEffect } from "react";
import type { Artifact } from "../types";

// 与 store 的 Tab 类型保持一致（useSessionStore 中 activeTab 的字面量联合）。
type TabId = "analysis" | "data" | "artifacts" | "audit" | "comments";

// 与 store 的 Updater<T> 一致：setter 既接受直接值也接受 functional updater。
type SetState<T> = (v: T | ((prev: T) => T)) => void;

interface UseShortcutsDeps {
  // 设置弹窗打开时，由原生 dialog 处理按键。
  previewItem: Artifact | null;
  keyOpen: boolean;
  closeArtifactPreview: () => void;
  // 弹层状态（用于抑制 1-5/T 单键快捷键，并在懒加载占位阶段也能响应 Esc 取消）
  commandOpen?: boolean;
  helpOpen?: boolean;
  schedulesOpen?: boolean;
  previewFullscreen?: boolean;
  setPreviewFullscreen?: SetState<boolean>;
  setSchedulesOpen?: SetState<boolean>;
  setCommandQuery?: (v: string) => void;
  // 全局快捷键：Cmd+K / Cmd+B / Cmd+. / ? / T / 1-5
  running: boolean;
  chatRunning: boolean;
  stopAnalysis: () => void;
  stopFollowUp: () => void;
  toggleTheme: () => void;
  setCommandOpen: SetState<boolean>;
  setHistoryExpanded: SetState<boolean>;
  setHelpOpen: SetState<boolean>;
  setActiveTab: (v: TabId) => void;
}

// 键盘快捷键 hook：合并原 App.tsx 中两处 keydown useEffect——
//   1. Esc 退出预览全屏或关闭预览/懒加载弹层
//   2. 全局快捷键 Cmd+K/Cmd+B/Cmd+./?/T/1-5（任一弹层打开时抑制单字符 1-5/T）
function useShortcuts(deps: UseShortcutsDeps): void {
  const {
    previewItem, keyOpen, closeArtifactPreview,
    commandOpen = false, helpOpen = false, schedulesOpen = false,
    previewFullscreen = false, setPreviewFullscreen, setSchedulesOpen, setCommandQuery,
    running, chatRunning, stopAnalysis, stopFollowUp, toggleTheme,
    setCommandOpen, setHistoryExpanded, setHelpOpen, setActiveTab,
  } = deps;

  const hasDismissableOverlay = Boolean(previewItem || commandOpen || helpOpen || schedulesOpen);

  useEffect(() => {
    if (!hasDismissableOverlay || keyOpen) return;
    const onKey = (event: KeyboardEvent) => {
      if (event.key !== "Escape" || document.fullscreenElement) return;
      if (previewItem) {
        if (previewFullscreen && setPreviewFullscreen) {
          setPreviewFullscreen(false);
        } else {
          closeArtifactPreview();
        }
        return;
      }
      if (commandOpen) {
        setCommandOpen(false);
        setCommandQuery?.("");
        return;
      }
      if (helpOpen) {
        setHelpOpen(false);
        return;
      }
      if (schedulesOpen) {
        setSchedulesOpen?.(false);
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [
    hasDismissableOverlay,
    previewItem,
    previewFullscreen,
    commandOpen,
    helpOpen,
    schedulesOpen,
    keyOpen,
    closeArtifactPreview,
    setPreviewFullscreen,
    setCommandOpen,
    setCommandQuery,
    setHelpOpen,
    setSchedulesOpen,
  ]);

  // 全局键盘快捷键：Cmd+K 命令面板、Cmd+B 折叠侧栏、Cmd+. 停止分析、
  // ? 帮助、T 主题、1/2/3/4/5 切换 Tab。在 input/textarea/contenteditable 或
  // 任意弹层（帮助/定时任务/命令面板/设置/预览）打开时跳过单字符快捷键，避免误触发；
  // Cmd 组合键不受输入态限制。
  useEffect(() => {
    if (keyOpen) return;
    const onKey = (event: KeyboardEvent) => {
      if (document.fullscreenElement) return;
      const target = event.target as HTMLElement | null;
      const isTyping = !!target && (target.tagName === "INPUT" || target.tagName === "TEXTAREA" || target.isContentEditable);
      const meta = event.metaKey || event.ctrlKey;

      // Cmd+K：打开命令面板（任何焦点下都生效）
      if (meta && event.key.toLowerCase() === "k") {
        event.preventDefault();
        setCommandOpen((v) => !v);
        return;
      }
      // Cmd+B：折叠/展开历史侧栏
      if (meta && event.key.toLowerCase() === "b") {
        event.preventDefault();
        setHistoryExpanded((v) => !v);
        return;
      }
      // Cmd+.：停止正在运行的分析
      if (meta && event.key === ".") {
        if (running) { event.preventDefault(); stopAnalysis(); }
        else if (chatRunning) { event.preventDefault(); stopFollowUp(); }
        return;
      }
      // 单字符快捷键：只在非输入态且无弹层覆盖时生效
      if (isTyping || hasDismissableOverlay) return;
      // ?：打开快捷键帮助面板（Shift+/）
      if (event.key === "?" && !meta) {
        event.preventDefault();
        setHelpOpen((v) => !v);
        return;
      }
      // T：切换主题
      if (event.key.toLowerCase() === "t" && !meta && !event.altKey) {
        event.preventDefault();
        toggleTheme();
        return;
      }
      // 1/2/3/4/5：切换分析/数据/产物/简报核验/评论 Tab
      if (event.key === "1" && !meta) { event.preventDefault(); setActiveTab("analysis"); return; }
      if (event.key === "2" && !meta) { event.preventDefault(); setActiveTab("data"); return; }
      if (event.key === "3" && !meta) { event.preventDefault(); setActiveTab("artifacts"); return; }
      if (event.key === "4" && !meta) { event.preventDefault(); setActiveTab("audit"); return; }
      if (event.key === "5" && !meta) { event.preventDefault(); setActiveTab("comments"); return; }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
    // stopAnalysis/stopFollowUp 刻意省略，避免监听每帧重绑定。
  }, [running, chatRunning, toggleTheme, keyOpen, hasDismissableOverlay]);
}

export default useShortcuts;

import { useCallback, useEffect, useRef, useState } from "react";
import { THEME_KEY } from "../constants";

type Theme = "light" | "dark";

interface UseThemeResult {
  theme: Theme;
  toggle: () => void;
  setTheme: (theme: Theme) => void;
}

// 主题 hook：管理 light/dark 切换，首次进入时读取 localStorage，若无则跟随系统。
// 通过 document.documentElement.dataset.theme 设置 CSS 变量覆盖范围。
// 跟随系统模式下（localStorage 无值），监听 prefers-color-scheme 变化实时切换，
// 让 macOS 自动深色模式等场景能即时响应。用户手动切换后写入 localStorage，
// 不再跟随系统。
function readSavedTheme(): Theme | null {
  try {
    const saved = window.localStorage.getItem(THEME_KEY);
    if (saved === "light" || saved === "dark") return saved;
  } catch {
    // 隐私模式/存储禁用时忽略
  }
  return null;
}

function writeSavedTheme(value: Theme): void {
  try {
    window.localStorage.setItem(THEME_KEY, value);
  } catch {
    // 存储不可用时仅当前会话生效
  }
}

function useTheme(): UseThemeResult {
  const [theme, setThemeState] = useState<Theme>(() => {
    const saved = readSavedTheme();
    if (saved) return saved;
    return window.matchMedia?.("(prefers-color-scheme: dark)").matches ? "dark" : "light";
  });
  const isFirstMountRef = useRef(true);
  useEffect(() => {
    const root = document.documentElement;
    if (isFirstMountRef.current) {
      isFirstMountRef.current = false;
      root.dataset.theme = theme;
      return;
    }
    root.classList.add("theme-switching");
    root.dataset.theme = theme;
    // 强制同步样式重算，保证按钮、指标卡、标签与画布在单帧内原子换肤，无对比度闪白/闪黑。
    void window.getComputedStyle(root).color;
    let frameId = 0;
    if (typeof window.requestAnimationFrame === "function") {
      frameId = window.requestAnimationFrame(() => {
        root.classList.remove("theme-switching");
      });
    } else {
      root.classList.remove("theme-switching");
    }
    return () => {
      if (frameId && typeof window.cancelAnimationFrame === "function") {
        window.cancelAnimationFrame(frameId);
      }
      root.classList.remove("theme-switching");
    };
  }, [theme]);
  // 跟随系统模式：仅在用户尚未显式手动选择（localStorage 无值）时跟随系统主题变化。
  // 首次挂载不再向 localStorage 写入默认值，确保系统切换深浅色时能实时响应。
  useEffect(() => {
    const mediaQuery = window.matchMedia?.("(prefers-color-scheme: dark)");
    if (!mediaQuery) return;
    const handler = (e: MediaQueryListEvent) => {
      if (!readSavedTheme()) {
        setThemeState(e.matches ? "dark" : "light");
      }
    };
    mediaQuery.addEventListener?.("change", handler);
    return () => mediaQuery.removeEventListener?.("change", handler);
  }, []);
  const setTheme = useCallback((next: Theme) => {
    writeSavedTheme(next);
    setThemeState(next);
  }, []);
  const toggle = useCallback(() => {
    setThemeState((t) => {
      const next: Theme = t === "dark" ? "light" : "dark";
      writeSavedTheme(next);
      return next;
    });
  }, []);
  return { theme, toggle, setTheme };
}

export default useTheme;

import { act, renderHook } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { THEME_KEY } from "../../constants";
import useTheme from "../useTheme";

type ChangeListener = (e: MediaQueryListEvent) => void;

function mockMatchMedia(initialDark: boolean) {
  let matches = initialDark;
  const listeners = new Set<ChangeListener>();
  const mql = {
    get matches() {
      return matches;
    },
    media: "(prefers-color-scheme: dark)",
    addEventListener: vi.fn((_event: string, fn: ChangeListener) => {
      listeners.add(fn);
    }),
    removeEventListener: vi.fn((_event: string, fn: ChangeListener) => {
      listeners.delete(fn);
    }),
  };
  vi.stubGlobal("matchMedia", vi.fn(() => mql));
  return {
    emit(nextDark: boolean) {
      matches = nextDark;
      for (const fn of listeners) {
        fn({ matches: nextDark } as MediaQueryListEvent);
      }
    },
  };
}

beforeEach(() => {
  window.localStorage.clear();
  delete document.documentElement.dataset.theme;
});

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("useTheme", () => {
  it("首次挂载跟随系统主题且不写入 localStorage，允许实时响应系统切换", () => {
    const media = mockMatchMedia(false);
    const { result } = renderHook(() => useTheme());

    expect(result.current.theme).toBe("light");
    expect(document.documentElement.dataset.theme).toBe("light");
    expect(window.localStorage.getItem(THEME_KEY)).toBeNull();

    act(() => {
      media.emit(true);
    });
    expect(result.current.theme).toBe("dark");
    expect(document.documentElement.dataset.theme).toBe("dark");
    expect(window.localStorage.getItem(THEME_KEY)).toBeNull();
  });

  it("用户显式 toggle 后持久化到 localStorage，不再跟随系统切换", () => {
    const media = mockMatchMedia(false);
    const { result } = renderHook(() => useTheme());

    act(() => {
      result.current.toggle();
    });
    expect(result.current.theme).toBe("dark");
    expect(window.localStorage.getItem(THEME_KEY)).toBe("dark");

    act(() => {
      media.emit(false);
    });
    // 已手动选择暗色：系统切回亮色不应覆盖用户选择
    expect(result.current.theme).toBe("dark");
  });

  it("显式 setTheme 持久化并更新 DOM data-theme", () => {
    mockMatchMedia(true);
    const { result } = renderHook(() => useTheme());
    expect(result.current.theme).toBe("dark");

    act(() => {
      result.current.setTheme("light");
    });
    expect(result.current.theme).toBe("light");
    expect(document.documentElement.dataset.theme).toBe("light");
    expect(window.localStorage.getItem(THEME_KEY)).toBe("light");
  });

  it("切换主题时在单帧内添加并移除 theme-switching 类，首次挂载不触发", () => {
    mockMatchMedia(false);
    const frames: FrameRequestCallback[] = [];
    vi.stubGlobal("requestAnimationFrame", vi.fn((cb: FrameRequestCallback) => {
      frames.push(cb);
      return frames.length;
    }));
    vi.stubGlobal("cancelAnimationFrame", vi.fn());

    const { result } = renderHook(() => useTheme());
    expect(document.documentElement.classList.contains("theme-switching")).toBe(false);
    expect(frames).toHaveLength(0);

    act(() => {
      result.current.toggle();
    });
    expect(document.documentElement.dataset.theme).toBe("dark");
    expect(document.documentElement.classList.contains("theme-switching")).toBe(true);
    expect(frames).toHaveLength(1);

    act(() => {
      frames[0](16);
    });
    expect(document.documentElement.classList.contains("theme-switching")).toBe(false);
  });
});

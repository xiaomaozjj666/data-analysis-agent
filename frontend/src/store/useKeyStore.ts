import { create } from "zustand";
import type { Updater } from "./types";
import { useUIStore } from "./useUIStore";

// === Key UI slice ===
interface KeyState {
  showKey: boolean;
  keyOpen: boolean;
  setShowKey: (updater: Updater<boolean>) => void;
  setKeyOpen: (updater: Updater<boolean>) => void;
}

export const useKeyStore = create<KeyState>((set) => ({
  showKey: false,
  keyOpen: false,
  setShowKey: (updater) =>
    set((state) => ({
      showKey: typeof updater === "function" ? updater(state.showKey) : updater,
    })),
  setKeyOpen: (updater) =>
    set((state) => {
      const next = typeof updater === "function" ? updater(state.keyOpen) : updater;
      // 与命令面板 / 快捷键帮助 / 定时任务弹层严格互斥，防止叠层覆盖。
      if (next) {
        useUIStore.setState({
          commandOpen: false,
          commandQuery: "",
          helpOpen: false,
          schedulesOpen: false,
        });
      }
      return { keyOpen: next };
    }),
}));

// 单向订阅 useUIStore：打开其它全局弹层时同步关闭设置弹窗（无循环依赖）。
useUIStore.subscribe((state, prev) => {
  const openedOther =
    (state.commandOpen && !prev.commandOpen) ||
    (state.helpOpen && !prev.helpOpen) ||
    (state.schedulesOpen && !prev.schedulesOpen);
  if (openedOther && useKeyStore.getState().keyOpen) {
    useKeyStore.setState({ keyOpen: false });
  }
});

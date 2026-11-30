import { beforeEach, describe, expect, it } from "vitest";
import { useKeyStore } from "../useKeyStore";
import { useUIStore } from "../useUIStore";

describe("全局弹层互斥（CommandPalette / HelpPanel / SchedulePanel / SettingsPanel）", () => {
  beforeEach(() => {
    useUIStore.setState({
      commandOpen: false,
      commandQuery: "",
      helpOpen: false,
      schedulesOpen: false,
    });
    useKeyStore.setState({ keyOpen: false });
  });

  it("打开任意弹层时自动关闭其他已打开的弹层", () => {
    useUIStore.getState().setCommandOpen(true);
    useUIStore.getState().setCommandQuery("筛选");
    expect(useUIStore.getState().commandOpen).toBe(true);

    useUIStore.getState().setHelpOpen(true);
    expect(useUIStore.getState()).toMatchObject({
      commandOpen: false,
      commandQuery: "",
      helpOpen: true,
      schedulesOpen: false,
    });

    useUIStore.getState().setSchedulesOpen(true);
    expect(useUIStore.getState()).toMatchObject({
      commandOpen: false,
      helpOpen: false,
      schedulesOpen: true,
    });

    useKeyStore.getState().setKeyOpen(true);
    expect(useKeyStore.getState().keyOpen).toBe(true);
    expect(useUIStore.getState()).toMatchObject({
      commandOpen: false,
      helpOpen: false,
      schedulesOpen: false,
    });

    // 再打开命令面板时同步关闭设置弹窗
    useUIStore.getState().setCommandOpen(true);
    expect(useUIStore.getState().commandOpen).toBe(true);
    expect(useKeyStore.getState().keyOpen).toBe(false);
  });
});

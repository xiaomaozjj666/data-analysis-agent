/// <reference types="vitest/globals" />
import "@testing-library/jest-dom/vitest";
import { act, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import PreviewModal from "../PreviewModal";
import { useSessionStore, useUIStore } from "../../store/useAppStore";
import type { UseArtifactPreviewResult } from "../../hooks/useArtifactPreview";
import type { Artifact } from "../../types";

const SAMPLE_ARTIFACT: Artifact = {
  name: "趋势图_1.html",
  kind: "visualization",
  path: "/runs/s1/artifacts/趋势图_1.html",
  description: "预分析 · 收入趋势",
  engine: "plotly",
  preview_url: "/api/sessions/s1/artifacts/%E8%B6%8B%E5%8A%BF%E5%9B%BE_1.html/preview",
};

function makePreviewHandle(
  overrides: Partial<UseArtifactPreviewResult> = {},
): UseArtifactPreviewResult {
  return {
    openArtifactPreview: vi.fn(async () => {}),
    closeArtifactPreview: vi.fn(),
    loadCompareChart: vi.fn(async () => {}),
    downloadPng: vi.fn(),
    editChart: vi.fn(async () => {}),
    onPreviewIframeLoaded: vi.fn(),
    chartEditOpen: false,
    setChartEditOpen: vi.fn(),
    chartEditTitle: "",
    setChartEditTitle: vi.fn(),
    chartEditColor: "#18181b",
    setChartEditColor: vi.fn(),
    setChartEditColorTouched: vi.fn(),
    chartEditSaving: false,
    previewFullscreen: false,
    setPreviewFullscreen: vi.fn(),
    compareMode: false,
    setCompareMode: vi.fn(),
    compareItem: null,
    compareHtml: "",
    compareLoading: false,
    pngDownloading: false,
    ...overrides,
  };
}

beforeEach(() => {
  useSessionStore.setState({ session: null });
  useUIStore.setState({
    previewItem: SAMPLE_ARTIFACT,
    previewHtml: "",
    previewLoading: false,
    previewError: "",
  });
});

afterEach(() => {
  vi.useRealTimers();
  vi.restoreAllMocks();
});

describe("PreviewModal", () => {
  it("加载失败时提供重试、在新标签页打开与下载 HTML 兜底操作", () => {
    useUIStore.setState({
      previewError: "图表加载超时，请重试。",
      previewLoading: false,
    });
    const preview = makePreviewHandle();
    const onDownload = vi.fn(async () => {});
    render(
      <PreviewModal preview={preview} theme="dark" setTheme={vi.fn()} onDownload={onDownload} />,
    );

    expect(screen.getByRole("alert")).toHaveTextContent("图表加载超时");
    fireEvent.click(screen.getByRole("button", { name: /重试/ }));
    expect(preview.openArtifactPreview).toHaveBeenCalledWith(SAMPLE_ARTIFACT);

    const openTab = screen.getByRole("link", { name: /在新标签页打开/ });
    expect(openTab).toHaveAttribute("target", "_blank");
    expect(openTab.getAttribute("href")).toContain(SAMPLE_ARTIFACT.preview_url!);

    fireEvent.click(screen.getByRole("button", { name: /下载 HTML/ }));
    expect(onDownload).toHaveBeenCalledWith(SAMPLE_ARTIFACT);
  });

  it("持续加载超过 9 秒时展示慢加载重试与新标签页打开入口，不永久死转圈", () => {
    vi.useFakeTimers();
    useUIStore.setState({ previewLoading: true, previewError: "" });
    const preview = makePreviewHandle();
    render(
      <PreviewModal preview={preview} theme="light" setTheme={vi.fn()} onDownload={vi.fn()} />,
    );

    expect(screen.getByText("正在准备交互图表…")).toBeInTheDocument();
    expect(screen.queryByRole("link", { name: /在新标签页打开/ })).toBeNull();

    act(() => {
      vi.advanceTimersByTime(9000);
    });
    expect(screen.getByText(/加载时间较长/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /重试/ })).toBeInTheDocument();
    expect(screen.getByRole("link", { name: /在新标签页打开/ })).toBeInTheDocument();
  });

  it("全屏态按 Esc 优先退出全屏并阻止冒泡，不直接关闭模态", () => {
    const preview = makePreviewHandle({ previewFullscreen: true });
    const parentEsc = vi.fn();
    document.addEventListener("keydown", parentEsc);
    try {
      render(
        <PreviewModal preview={preview} theme="light" setTheme={vi.fn()} onDownload={vi.fn()} />,
      );
      fireEvent.keyDown(document, { key: "Escape" });
      expect(preview.setPreviewFullscreen).toHaveBeenCalledWith(false);
      expect(preview.closeArtifactPreview).not.toHaveBeenCalled();
    } finally {
      document.removeEventListener("keydown", parentEsc);
    }
  });

  it("图表编辑标题框支持 Enter 提交并防 IME 误触发", () => {
    const preview = makePreviewHandle({ chartEditOpen: true, chartEditTitle: "新标题" });
    render(
      <PreviewModal preview={preview} theme="light" setTheme={vi.fn()} onDownload={vi.fn()} />,
    );
    const titleInput = screen.getByPlaceholderText("图表标题");
    fireEvent.keyDown(titleInput, { key: "Enter", keyCode: 229 });
    expect(preview.editChart).not.toHaveBeenCalled();

    fireEvent.keyDown(titleInput, { key: "Enter" });
    expect(preview.editChart).toHaveBeenCalledTimes(1);
  });
});

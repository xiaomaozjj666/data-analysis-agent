import { describe, expect, it } from "vitest";
import { readFileSync } from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const stylesDir = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const baseCss = readFileSync(path.join(stylesDir, "base.css"), "utf8");
const artifactsCss = readFileSync(path.join(stylesDir, "artifacts.css"), "utf8");
const dataTableCss = readFileSync(path.join(stylesDir, "data-table.css"), "utf8");
const schedulesCss = readFileSync(path.join(stylesDir, "schedules.css"), "utf8");
const layoutCss = readFileSync(path.join(stylesDir, "layout.css"), "utf8");
const workspaceCss = readFileSync(path.join(stylesDir, "workspace.css"), "utf8");
const responsiveCss = readFileSync(path.join(stylesDir, "responsive.css"), "utf8");

describe("移动端响应式与布局防回归契约", () => {
  it("dataset-header 标题容器允许收缩换行，防止替换数据按钮在 390px 右侧裁切", () => {
    expect(workspaceCss).toMatch(/\.dataset-header\s*>\s*div\s*\{[^}]*min-width:\s*0;[^}]*flex:\s*1\s+1\s+auto;/);
    expect(responsiveCss).toMatch(/\.dataset-header\s+h1\s*\{[^}]*overflow-wrap:\s*anywhere;/);
    expect(responsiveCss).toMatch(/\.change-file\s*\{[^}]*flex-shrink:\s*0;/);
  });

  it("移动端顶栏保持单行不换行，并在 <=640px 隐藏健康态胶囊避免孤立灰点", () => {
    expect(responsiveCss).not.toMatch(/\.topbar\s*\{[^}]*flex-wrap:\s*wrap/);
    expect(responsiveCss).not.toMatch(/\.api-status\s*\{[^}]*font-size:\s*0/);
    expect(responsiveCss).toMatch(/@media\s*\(max-width:\s*640px\)[\s\S]*?\.api-status\.is-online\s*\{\s*display:\s*none;\s*\}/);
    expect(responsiveCss).toMatch(/\.topbar\s*\{[^}]*flex-wrap:\s*nowrap;/);
  });

  it("桌面断点（>=1025px）无残留抽屉位移且隐藏遮罩，防止实时 resize 偏移", () => {
    expect(layoutCss).toMatch(/\.sidebar-overlay\s*\{\s*display:\s*none;\s*\}/);
    expect(responsiveCss).toMatch(/@media\s*\(min-width:\s*1025px\)[\s\S]*?\.sidebar\s*\{[^}]*transform:\s*none;[^}]*transition:\s*none;/);
    expect(responsiveCss).toMatch(/@media\s*\(min-width:\s*1025px\)[\s\S]*?\.sidebar-overlay\s*\{[^}]*display:\s*none/);
  });

  it("数据 Tab 模式切换栏在 390px 移动端允许换行并受父容器宽度约束，零横向溢出", () => {
    expect(dataTableCss).toMatch(/\.section-title\s*\{[^}]*flex-wrap:\s*wrap;/);
    expect(dataTableCss).toMatch(/\.data-mode-switch\s*\{[^}]*flex-wrap:\s*wrap;[^}]*max-width:\s*100%;/);
  });

  it("原生 select 继承字体并统一自定义居中下拉样式，防止 Windows Chromium 文字上浮", () => {
    expect(baseCss).toMatch(/button,\s*input,\s*textarea,\s*select\s*\{\s*font:\s*inherit;\s*letter-spacing:\s*inherit;\s*\}/);
    expect(artifactsCss).toMatch(/\.artifact-controls\s+select\s*\{[^}]*appearance:\s*none;[^}]*height:\s*28px;[^}]*line-height:\s*26px;/);
    expect(artifactsCss).toMatch(/\[data-theme="dark"\]\s+\.artifact-controls\s+select\s*\{[^}]*background-image:\s*url\(/);
    expect(dataTableCss).toMatch(/\.sql-limit-select\s+select\s*\{[^}]*appearance:\s*none;[^}]*height:\s*28px;[^}]*line-height:\s*26px;/);
    expect(dataTableCss).toMatch(/\[data-theme="dark"\]\s+\.sql-limit-select\s+select\s*\{[^}]*background-image:\s*url\(/);
    expect(schedulesCss).toMatch(/\.language-select\s*\{[^}]*appearance:\s*none;[^}]*height:\s*36px;[^}]*line-height:\s*34px;/);
    expect(schedulesCss).toMatch(/\[data-theme="dark"\]\s+\.language-select\s*\{[^}]*background-image:\s*url\(/);
  });

  it("ECharts 缩略图容器裁切圆角并同时约束 SVG 与 WebGL canvas", () => {
    expect(artifactsCss).toMatch(/\.echart-thumb\s*\{[^}]*overflow:\s*hidden;/);
    expect(artifactsCss).toMatch(/\.echart-thumb\s+canvas\s*\{[^}]*border-radius:\s*4px;/);
  });
});

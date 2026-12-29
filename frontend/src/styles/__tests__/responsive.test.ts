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
const reportCss = readFileSync(path.join(stylesDir, "report.css"), "utf8");
const modalsCss = readFileSync(path.join(stylesDir, "modals.css"), "utf8");
const a11yCss = readFileSync(path.join(stylesDir, "a11y.css"), "utf8");
const historyCss = readFileSync(path.join(stylesDir, "history.css"), "utf8");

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

  it("原生 select 继承字体并统一自定义居中下拉样式，防止 Windows Chromium 文字上浮与重复箭头", () => {
    expect(baseCss).toMatch(/button,\s*input,\s*textarea,\s*select\s*\{\s*font:\s*inherit;\s*letter-spacing:\s*inherit;\s*\}/);
    expect(artifactsCss).toMatch(/\.artifact-controls\s+select\s*\{[^}]*appearance:\s*none;[^}]*height:\s*28px;[^}]*line-height:\s*26px;/);
    expect(artifactsCss).toMatch(/\[data-theme="dark"\]\s+\.artifact-controls\s+select\s*\{[^}]*background-image:\s*url\(/);
    expect(artifactsCss).toMatch(/^\.artifact-controls\s+select::picker-icon\s*\{\s*display:\s*none;\s*\}/m);
    expect(dataTableCss).toMatch(/\.sql-limit-select\s+select\s*\{[^}]*appearance:\s*none;[^}]*height:\s*28px;[^}]*line-height:\s*26px;/);
    expect(dataTableCss).toMatch(/\[data-theme="dark"\]\s+\.sql-limit-select\s+select\s*\{[^}]*background-image:\s*url\(/);
    expect(dataTableCss).toMatch(/^\.sql-limit-select\s+select::picker-icon\s*\{\s*display:\s*none;\s*\}/m);
    expect(schedulesCss).toMatch(/\.language-select\s*\{[^}]*appearance:\s*none;[^}]*height:\s*36px;[^}]*line-height:\s*34px;/);
    expect(schedulesCss).toMatch(/\[data-theme="dark"\]\s+\.language-select\s*\{[^}]*background-image:\s*url\(/);
    expect(schedulesCss).toMatch(/^\.language-select::picker-icon\s*\{\s*display:\s*none;\s*\}/m);
  });

  it("ECharts 缩略图容器裁切圆角并同时约束 SVG 与 WebGL canvas，Plotly 缩略图同时抑制 2D .hoverlayer 与 3D .hovertext", () => {
    expect(artifactsCss).toMatch(/\.echart-thumb\s*\{[^}]*width:\s*100%;[^}]*height:\s*100%;[^}]*overflow:\s*hidden;/);
    expect(artifactsCss).toMatch(/\.plotly-thumb\s*\{[^}]*width:\s*100%;[^}]*height:\s*100%;[^}]*overflow:\s*hidden;/);
    expect(artifactsCss).toMatch(/\.chart-thumbnail\s*\{[^}]*height:\s*210px;[^}]*background:\s*#ffffff;/);
    expect(artifactsCss).toMatch(/\[data-theme="dark"\]\s+\.chart-thumbnail\s*\{\s*background:\s*#141417;\s*\}/);
    expect(artifactsCss).not.toMatch(/#fbfaf5|#1c2433/i);
    expect(artifactsCss).toMatch(/\.chart-card\s*\{[^}]*animation:\s*chart-card-in\s+0\.35s\s+var\(--ease-out\)\s+backwards;/);
    expect(artifactsCss).toMatch(/\.chart-card-head\s*\{[^}]*display:\s*flex;/);
    expect(artifactsCss).not.toMatch(/\.engine-badge\s*\{[^}]*position:\s*absolute;/);
    expect(artifactsCss).not.toMatch(/\.chart-card-checkbox\s*\{[^}]*position:\s*absolute;/);
    expect(artifactsCss).toMatch(/\.echart-thumb\s+canvas\s*\{[^}]*border-radius:\s*4px;/);
    expect(artifactsCss).toMatch(/\.plotly-thumb\s+\.hovertext\s*\{[^}]*visibility:\s*hidden\s*!important;/);
  });

  it("移动端追问输入区保留文档流、预览头按钮防溢出且隐藏超窄屏对比按钮", () => {
    expect(modalsCss).toMatch(/\.preview-panel\s*\{[^}]*grid-template-columns:\s*minmax\(0,\s*1fr\);/);
    expect(responsiveCss).not.toMatch(/\.follow-up-composer\s*\{[^}]*position:\s*fixed;/);
    expect(responsiveCss).toMatch(/\.follow-up-composer\s*\{\s*position:\s*static;\s*\}/);
    expect(responsiveCss).toMatch(/\.preview-actions\s*>\s*button\.preview-compare-btn\s*\{\s*display:\s*none;\s*\}/);
    expect(responsiveCss).toMatch(/\.preview-actions\s*>\s*button\.icon-button\s*\{[^}]*width:\s*32px;[^}]*min-width:\s*32px;/);
  });

  it("主题切换无过渡闪烁、报告表格横向滚动、帮助面板仅 focus-visible 与定时任务高 z-index", () => {
    expect(baseCss).toMatch(/html\.theme-switching[\s\S]*?transition:\s*none\s*!important;/);
    expect(reportCss).toMatch(/\.report-table-wrap\s*\{[^}]*overflow-x:\s*auto;/);
    expect(a11yCss).not.toMatch(/\.help-panel:focus,/);
    expect(a11yCss).toMatch(/\.help-panel:focus-visible\s*\{/);
    expect(modalsCss).toMatch(/\.help-panel\s*\{[^}]*max-height:\s*min\(88vh,\s*760px\);/);
    expect(schedulesCss).toMatch(/\.schedule-panel-backdrop\s*\{[^}]*height:\s*100dvh;[^}]*z-index:\s*260;/);
    expect(historyCss).toMatch(/@media\s*\(hover:\s*hover\)\s*\{[\s\S]*?padding-right:\s*10px;/);
  });

  it("手机抽屉（<=1024px）历史区取消 flex:1 挤压并由抽屉滚动 + 列表独立限高，防止矮屏列表被压成 0", () => {
    expect(responsiveCss).toMatch(
      /@media\s*\(max-width:\s*1024px\)\s*\{[\s\S]*?\.sidebar\s*\{\s*overflow-y:\s*auto;\s*\}[\s\S]*?\.history-section\.is-expanded\s*\{[^}]*flex:\s*0\s+0\s+auto;[^}]*min-height:\s*0;[^}]*overflow:\s*visible;[^}]*\}[\s\S]*?\.history-scroll\s*\{[^}]*max-height:\s*40vh;[^}]*max-height:\s*40dvh;[^}]*\}/,
    );
  });
});

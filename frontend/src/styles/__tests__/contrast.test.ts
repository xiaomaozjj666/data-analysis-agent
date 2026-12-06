import { describe, expect, it } from "vitest";
import { readFileSync } from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

/**
 * 严格设计令牌对比度门禁（WCAG 2.x AA + 未分类令牌拦截 + rgba() Alpha 合成）。
 *
 * 契约：
 * 1. tokens.css 中 :root 与 [data-theme="dark"] 里的**每一个**颜色自定义属性
 *    （#hex / rgb() / rgba()）都必须在 TOKEN_ROLES 中显式分类为：
 *      - "text"       : 文字色（WCAG AA ≥ 4.5:1）
 *      - "non-text"   : 非文本 UI 控件/图形色（WCAG 1.4.11 ≥ 3.0:1）
 *      - "background" : 背景/表面/实心填充色
 *      - "decorative" : 纯装饰色（1px 发丝线、外晕光环等）
 *    任何新增但未登记到 TOKEN_ROLES 的颜色令牌都会立即让测试失败。
 * 2. 半透明 rgba(r, g, b, a) / #rrggbbaa 令牌在计算 WCAG 2.x 对比度前，必须先按
 *    Porter-Duff source-over 公式 alpha 合成到真实表面底色上。
 * 3. 三级正文色在页面底上保持 ≥ 1.2× 的可辨层级阶梯。
 */

type Rgb = [number, number, number];
type Rgba = [number, number, number, number];
type TokenRole = "text" | "non-text" | "background" | "decorative";

interface TokenRoleSpec {
  role: TokenRole;
  /** text / non-text 令牌需要通过对比度校验的表面列表（默认 TEXT_SURFACES）。 */
  surfaces?: readonly string[];
  /** background 令牌上承载的固定前景色校验（如实心按钮白字 #ffffff）。 */
  requiredFg?: string;
}

const stylesDir = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const css = readFileSync(path.join(stylesDir, "tokens.css"), "utf8");

function stripComments(source: string): string {
  return source.replace(/\/\*[\s\S]*?\*\//g, "");
}

function parseBlock(source: string, selector: string): Record<string, string> {
  const clean = stripComments(source);
  const start = clean.indexOf(selector);
  if (start < 0) throw new Error(`tokens.css 里找不到 ${selector}`);
  const openBrace = clean.indexOf("{", start);
  const closeBrace = clean.indexOf("}", openBrace);
  const body = clean.slice(openBrace + 1, closeBrace);
  const out: Record<string, string> = {};
  for (const match of body.matchAll(/(--[\w-]+):\s*([^;]+);/g)) {
    out[match[1]] = match[2].trim();
  }
  return out;
}

const COLOR_VALUE_RE =
  /^(?:#(?:[0-9a-f]{3}|[0-9a-f]{4}|[0-9a-f]{6}|[0-9a-f]{8})|rgba?\([^)]+\))$/i;

function isColorTokenValue(value: string): boolean {
  return COLOR_VALUE_RE.test(value.trim());
}

function parseColor(value: string): Rgba {
  const trimmed = value.trim();
  if (trimmed.startsWith("#")) {
    const hex = trimmed.slice(1);
    if (hex.length === 3 || hex.length === 4) {
      const r = parseInt(hex[0] + hex[0], 16);
      const g = parseInt(hex[1] + hex[1], 16);
      const b = parseInt(hex[2] + hex[2], 16);
      const a = hex.length === 4 ? parseInt(hex[3] + hex[3], 16) / 255 : 1;
      return [r, g, b, a];
    }
    if (hex.length === 6 || hex.length === 8) {
      const r = parseInt(hex.slice(0, 2), 16);
      const g = parseInt(hex.slice(2, 4), 16);
      const b = parseInt(hex.slice(4, 6), 16);
      const a = hex.length === 8 ? parseInt(hex.slice(6, 8), 16) / 255 : 1;
      return [r, g, b, a];
    }
    throw new Error(`无法解析十六进制颜色：${value}`);
  }

  // 支持逗号语法 rgba(9, 9, 11, 0.12) 与 CSS Color 4 空格斜杠语法 rgb(9 9 11 / 0.12)
  const match = trimmed.match(
    /^rgba?\(\s*([\d.]+)\s*[,\s]\s*([\d.]+)\s*[,\s]\s*([\d.]+)(?:\s*[,/]\s*([\d.]+%?))?\s*\)$/i,
  );
  if (!match) {
    throw new Error(`无法解析颜色值：${value}`);
  }
  const r = Number(match[1]);
  const g = Number(match[2]);
  const b = Number(match[3]);
  let a = 1;
  if (match[4] !== undefined) {
    a = match[4].endsWith("%") ? Number(match[4].slice(0, -1)) / 100 : Number(match[4]);
  }
  return [r, g, b, Math.min(1, Math.max(0, a))];
}

/** Porter-Duff source-over：将半透明前景色按 alpha 合成到不透明底色上。 */
function compositeOver(fg: Rgba, bg: Rgb): Rgb {
  const alpha = fg[3];
  if (alpha >= 1) return [fg[0], fg[1], fg[2]];
  return [
    fg[0] * alpha + bg[0] * (1 - alpha),
    fg[1] * alpha + bg[1] * (1 - alpha),
    fg[2] * alpha + bg[2] * (1 - alpha),
  ];
}

function relativeLuminance([r, g, b]: Rgb): number {
  const channel = (v: number) => {
    const s = v / 255;
    return s <= 0.03928 ? s / 12.92 : Math.pow((s + 0.055) / 1.055, 2.4);
  };
  return 0.2126 * channel(r) + 0.7152 * channel(g) + 0.0722 * channel(b);
}

/**
 * 计算 WCAG 2.x 对比度，支持半透明前景与半透明表面。
 * 当 bg 本身为半透明 rgba() 时，先合成为 baseSurface 上的实效表面色，再合成 fg。
 */
function contrast(fg: string, bg: string, baseSurface?: string): number {
  const parsedBg = parseColor(bg);
  let effectiveBg: Rgb;
  if (parsedBg[3] < 1) {
    if (!baseSurface) {
      throw new Error(`半透明表面 ${bg} 需要显式提供底层不透明 baseSurface`);
    }
    const base = parseColor(baseSurface);
    effectiveBg = compositeOver(parsedBg, [base[0], base[1], base[2]]);
  } else {
    effectiveBg = [parsedBg[0], parsedBg[1], parsedBg[2]];
  }
  const effectiveFg = compositeOver(parseColor(fg), effectiveBg);
  const l1 = relativeLuminance(effectiveFg);
  const l2 = relativeLuminance(effectiveBg);
  return (Math.max(l1, l2) + 0.05) / (Math.min(l1, l2) + 0.05);
}

function extractColorTokens(tokens: Record<string, string>): string[] {
  return Object.entries(tokens)
    .filter(([, value]) => isColorTokenValue(value))
    .map(([name]) => name)
    .sort();
}

function findUnclassifiedColorTokens(
  tokens: Record<string, string>,
  roleTable: Record<string, TokenRoleSpec>,
): string[] {
  return extractColorTokens(tokens).filter((name) => !(name in roleTable));
}

function evaluateRoleContrast(
  tokens: Record<string, string>,
  roleTable: Record<string, TokenRoleSpec>,
  defaultSurfaces: readonly string[],
  fallbackBaseSurface: string,
): string[] {
  const failures: string[] = [];
  for (const [token, spec] of Object.entries(roleTable)) {
    const value = tokens[token];
    if (!value) {
      failures.push(`角色表中声明的令牌 ${token} 在 tokens.css 中不存在`);
      continue;
    }
    if (spec.role === "text" || spec.role === "non-text") {
      const minRatio = spec.role === "text" ? 4.5 : 3.0;
      const surfaces = spec.surfaces ?? defaultSurfaces;
      for (const surface of surfaces) {
        const bgValue = surface.startsWith("--") ? tokens[surface] : surface;
        const ratio = contrast(value, bgValue, tokens[fallbackBaseSurface]);
        if (ratio < minRatio) {
          failures.push(
            `[${spec.role}] ${token}(${value}) 压在 ${surface}(${bgValue}) 上只有 ${ratio.toFixed(2)}:1（要求 ≥ ${minRatio.toFixed(1)}:1）`,
          );
        }
      }
    } else if (spec.role === "background" && spec.requiredFg) {
      const fgValue = spec.requiredFg.startsWith("--") ? tokens[spec.requiredFg] : spec.requiredFg;
      const ratio = contrast(fgValue, value, tokens[fallbackBaseSurface]);
      if (ratio < 4.5) {
        failures.push(
          `[background] ${spec.requiredFg}(${fgValue}) 压在 ${token}(${value}) 上只有 ${ratio.toFixed(2)}:1（要求 ≥ 4.5:1）`,
        );
      }
    }
  }
  return failures;
}

const light = parseBlock(css, ":root {");
const dark = parseBlock(css, '[data-theme="dark"] {');

/** 可能承载文字的表面底色（画布 / 分层底 / 交互态底 / 强调底 / 极轻语义底）。 */
const TEXT_SURFACES = [
  "--canvas-page",
  "--canvas-default",
  "--canvas-subtle",
  "--canvas-inset",
  "--sidebar-bg",
  "--topbar-bg",
  "--accent-subtle",
  "--control-hover",
  "--control-active",
  "--neutral-muted",
  "--tint-butter",
  "--tint-sage",
] as const;

/** 三级正文色（用于验证 ≥ 1.2× 阶梯）。 */
const HIERARCHY_TEXT_TOKENS = ["--fg-default", "--fg-muted", "--fg-subtle"] as const;

/**
 * 全量颜色令牌角色表：tokens.css 中 :root 与 [data-theme="dark"] 的每一个颜色
 * 自定义属性都必须在此显式登记；新增颜色令牌若未分类会直接导致单测失败。
 */
const TOKEN_ROLES: Record<string, TokenRoleSpec> = {
  // 文字色（WCAG AA ≥ 4.5:1）
  "--fg-default": { role: "text" },
  "--fg-muted": { role: "text" },
  "--fg-subtle": { role: "text" },
  "--accent-fg": { role: "text" },
  "--accent-hover": { role: "text" },
  "--success-fg": { role: "text", surfaces: [...TEXT_SURFACES, "--success-subtle"] },
  "--attention-fg": { role: "text" },
  "--danger-fg": { role: "text", surfaces: [...TEXT_SURFACES, "--danger-subtle"] },

  // 背景与表面色
  "--canvas-default": { role: "background" },
  "--canvas-subtle": { role: "background" },
  "--canvas-inset": { role: "background" },
  "--canvas-page": { role: "background" },
  "--sidebar-bg": { role: "background" },
  "--topbar-bg": { role: "background" },
  "--accent-subtle": { role: "background" },
  "--accent-solid": { role: "background", requiredFg: "#ffffff" },
  "--accent-solid-hover": { role: "background", requiredFg: "#ffffff" },
  "--success-subtle": { role: "background" },
  "--danger-subtle": { role: "background" },
  "--control-hover": { role: "background" },
  "--control-active": { role: "background" },
  "--neutral-muted": { role: "background" },
  "--tint-butter": { role: "background" },
  "--tint-sage": { role: "background" },

  // 装饰性颜色（1px 发丝线 / 外晕光环）
  "--border-default": { role: "decorative" },
  "--border-muted": { role: "decorative" },
  "--border-strong": { role: "decorative" },
  "--danger-border": { role: "decorative" },
  "--accent-ring": { role: "decorative" },
};

describe("设计令牌对比度与分类契约（WCAG AA + rgba Alpha 合成）", () => {
  it("浅色与暗色主题声明的颜色令牌集合完全一致", () => {
    expect(extractColorTokens(light)).toEqual(extractColorTokens(dark));
  });

  for (const [theme, tokens] of [["浅色", light], ["暗色", dark]] as const) {
    describe(theme, () => {
      it("所有颜色自定义属性都已在 TOKEN_ROLES 中显式分类（拒绝未分类令牌）", () => {
        const unclassified = findUnclassifiedColorTokens(tokens, TOKEN_ROLES);
        expect(
          unclassified,
          `发现未分类的颜色令牌，请先在 TOKEN_ROLES 显式声明角色：${unclassified.join(", ")}`,
        ).toEqual([]);

        const declared = new Set(extractColorTokens(tokens));
        const stale = Object.keys(TOKEN_ROLES).filter((name) => !declared.has(name));
        expect(stale, `TOKEN_ROLES 包含 tokens.css 中不存在的过期令牌：${stale.join(", ")}`).toEqual(
          [],
        );
      });

      it("所有 text (≥4.5:1) / non-text (≥3.0:1) / 实心按钮背景令牌均通过 WCAG 对比度门禁", () => {
        const failures = evaluateRoleContrast(tokens, TOKEN_ROLES, TEXT_SURFACES, "--canvas-default");
        expect(failures, failures.join("\n")).toEqual([]);
      });

      it("半透明 --accent-ring（::selection 选中底）alpha 合成到表面后，正文对比度 ≥ 4.5:1", () => {
        for (const surface of ["--canvas-default", "--canvas-page", "--canvas-subtle"] as const) {
          const ratio = contrast(tokens["--fg-default"], tokens["--accent-ring"], tokens[surface]);
          expect(ratio, `--fg-default 在 ${surface} + --accent-ring 上对比度不足`).toBeGreaterThanOrEqual(
            4.5,
          );
        }
      });

      it("三级文字在页面底上保持可区分的层级", () => {
        const page = tokens["--canvas-page"];
        const levels = HIERARCHY_TEXT_TOKENS.map((token) => contrast(tokens[token], page));
        // 逐级变淡：default > muted > subtle，且相邻两级至少差 1.2 倍
        expect(levels[0]).toBeGreaterThan(levels[1] * 1.2);
        expect(levels[1]).toBeGreaterThan(levels[2] * 1.2);
      });
    });
  }

  describe("门禁自检：未分类拦截、rgba() Alpha 合成与 non-text ≥ 3.0 阈值", () => {
    it("检测到新增未分类颜色令牌（hex / rgb / rgba）时必定报错", () => {
      const augmented = {
        ...light,
        "--brand-new-hex": "#3b82f6",
        "--brand-new-rgba": "rgba(59, 130, 246, 0.4)",
        "--non-color-spacing": "16px",
      };
      expect(findUnclassifiedColorTokens(augmented, TOKEN_ROLES)).toEqual([
        "--brand-new-hex",
        "--brand-new-rgba",
      ]);
    });

    it("rgba() 半透明前景色先按真实底色 alpha 合成再算 WCAG 对比度", () => {
      // rgba(0, 0, 0, 0.5) 叠在 #ffffff 上等效 #808080，对比度约 3.95:1（满足 non-text ≥3.0，不满足 text ≥4.5）
      const translucentBlackOnWhite = contrast("rgba(0, 0, 0, 0.5)", "#ffffff");
      expect(translucentBlackOnWhite).toBeGreaterThan(3.9);
      expect(translucentBlackOnWhite).toBeLessThan(4.0);

      // rgba(255, 255, 255, 0.65) 叠在 #09090b 上等效约 #a8a8a9，对比度 > 8:1
      const translucentWhiteOnDark = contrast("rgba(255, 255, 255, 0.65)", "#09090b");
      expect(translucentWhiteOnDark).toBeGreaterThan(8.0);
    });

    it("non-text 角色严格执行 ≥ 3.0:1 门槛", () => {
      const sampleTokens = {
        "--surface": "#ffffff",
        "--ui-pass": "rgba(0, 0, 0, 0.5)", // 3.95:1 >= 3.0 -> PASS
        "--ui-fail": "rgba(0, 0, 0, 0.3)", // 2.18:1 < 3.0 -> FAIL
      };
      const passRoles: Record<string, TokenRoleSpec> = {
        "--surface": { role: "background" },
        "--ui-pass": { role: "non-text", surfaces: ["--surface"] },
      };
      expect(evaluateRoleContrast(sampleTokens, passRoles, ["--surface"], "--surface")).toEqual([]);

      const failRoles: Record<string, TokenRoleSpec> = {
        "--surface": { role: "background" },
        "--ui-fail": { role: "non-text", surfaces: ["--surface"] },
      };
      const failures = evaluateRoleContrast(sampleTokens, failRoles, ["--surface"], "--surface");
      expect(failures).toHaveLength(1);
      expect(failures[0]).toContain("[non-text]");
      expect(failures[0]).toContain("3.0:1");
    });
  });
});

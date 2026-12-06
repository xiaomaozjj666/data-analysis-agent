"""Deterministic staged overflow-release paint-diff visual gate.

Detects clipped SVG / text / chart content hidden behind ``overflow: hidden``
(on the target element or its nearest clipping ancestors) without relying on
brittle layout heuristics:

1. Deterministic page freeze:
   - ``reduced_motion="reduce"``
   - zero-transition / zero-animation stylesheet injected before capture
   - external non-localhost network requests aborted via Playwright routing
2. Staged overflow-release pixel-diff oracle:
   - Capture viewport as authored (``before``)
   - Release ``overflow: visible !important`` stage-by-stage (target element,
     then nearest clipping ancestors)
   - Capture viewport after each stage (``after``)
   - Compute pixel diff outside the outermost released box (excluding a 2px
     anti-aliasing edge band and channel noise <= threshold) via Pillow + NumPy
   - Restore every mutated inline ``style`` attribute verbatim and verify DOM
     restoration
3. Runtime driver:
   - Uses Python ``playwright.sync_api`` when installed in the active Python
     environment, or automatically falls back to Node Playwright
     (``@playwright/test`` / ``playwright``) while keeping all pixel-diff math
     in Python (Pillow + NumPy).

Usage:
    python scripts/lint_visual_render.py --self-test [--json]
    python scripts/lint_visual_render.py --url http://127.0.0.1:8000 [--selector ".chart-card"] [--json]
"""

from __future__ import annotations

import argparse
import glob
import http.server
import json
import math
import os
import shutil
import subprocess
import tempfile
import threading
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import numpy as np
from PIL import Image

REPO_ROOT = Path(__file__).resolve().parents[1]
LOCALHOST_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})

DEFAULT_VIEWPORT_WIDTH = 1280
DEFAULT_VIEWPORT_HEIGHT = 800
DEFAULT_EDGE_BAND_PX = 2
DEFAULT_CHANNEL_THRESHOLD = 12
DEFAULT_MIN_CHANGED_PIXELS = 6
DEFAULT_MAX_STAGES = 3
DEFAULT_AUTO_SELECTORS = "[data-visual-lint-target], .plotly-graph-div, #chart, .chart-card, svg"

FREEZE_CSS = """
*, *::before, *::after {
  animation-duration: 0s !important;
  animation-delay: 0s !important;
  animation-iteration-count: 1 !important;
  transition-duration: 0s !important;
  transition-delay: 0s !important;
  scroll-behavior: auto !important;
  caret-color: transparent !important;
}
""".strip()

# Shared browser-side JS helpers executed identically by Python Playwright and Node Playwright.
_JS_COLLECT_TARGETS = r"""
([selector, maxTargets]) => {
  const nodes = Array.from(document.querySelectorAll(selector));
  const out = [];
  for (let i = 0; i < nodes.length && out.length < maxTargets; i++) {
    const el = nodes[i];
    const rect = el.getBoundingClientRect();
    if (rect.width < 4 || rect.height < 4) continue;
    // Skip elements completely off-screen in the current viewport.
    if (rect.bottom <= 0 || rect.right <= 0 || rect.top >= window.innerHeight || rect.left >= window.innerWidth) {
      continue;
    }
    const token = "vl-target-" + out.length;
    el.setAttribute("data-visual-lint-id", token);
    out.push({
      id: token,
      tag: el.tagName.toLowerCase(),
      domId: el.id || "",
      className: typeof el.className === "string" ? el.className : "",
      rect: { x: rect.x, y: rect.y, width: rect.width, height: rect.height },
    });
  }
  return out;
}
"""

_JS_PLAN_STAGES = r"""
([targetId, maxStages]) => {
  const el = document.querySelector(`[data-visual-lint-id="${targetId}"]`);
  if (!el) return { stages: [], snapshots: [] };

  const isClipping = (node) => {
    const cs = window.getComputedStyle(node);
    const vals = [cs.overflow, cs.overflowX, cs.overflowY];
    if (vals.some((v) => v === "hidden" || v === "clip" || v === "scroll" || v === "auto")) {
      return true;
    }
    return node.tagName.toLowerCase() === "svg" && cs.overflow !== "visible";
  };

  const chain = [];
  // Stage 0 always inspects the target element itself.
  chain.push(el);
  let cur = el.parentElement;
  while (cur && cur !== document.body && cur !== document.documentElement && chain.length < maxStages) {
    if (isClipping(cur)) {
      chain.push(cur);
    }
    cur = cur.parentElement;
  }

  const snapshots = chain.map((node, idx) => {
    const attrKey = `data-visual-lint-stage-${idx}`;
    node.setAttribute(attrKey, targetId);
    const rect = node.getBoundingClientRect();
    return {
      stage: idx,
      attrKey,
      tag: node.tagName.toLowerCase(),
      domId: node.id || "",
      originalStyle: node.getAttribute("style"),
      rect: { x: rect.x, y: rect.y, width: rect.width, height: rect.height },
    };
  });

  return { stages: snapshots.map((s) => s.stage), snapshots };
}
"""

_JS_APPLY_STAGE = r"""
([targetId, stageIdx]) => {
  const node = document.querySelector(`[data-visual-lint-stage-${stageIdx}="${targetId}"]`);
  if (!node) return null;
  node.style.setProperty("overflow", "visible", "important");
  node.style.setProperty("overflow-x", "visible", "important");
  node.style.setProperty("overflow-y", "visible", "important");
  const rect = node.getBoundingClientRect();
  return { x: rect.x, y: rect.y, width: rect.width, height: rect.height };
}
"""

_JS_RESTORE_STYLES = r"""
([targetId, snapshots]) => {
  let allRestored = true;
  const details = [];
  for (let i = snapshots.length - 1; i >= 0; i--) {
    const snap = snapshots[i];
    const node = document.querySelector(`[${snap.attrKey}="${targetId}"]`);
    if (!node) {
      allRestored = false;
      continue;
    }
    if (snap.originalStyle === null) {
      node.removeAttribute("style");
      // Blink flushes a dirty CSSStyleDeclaration on first removal, leaving style="".
      // Removing a second time strips the empty attribute completely.
      if (node.hasAttribute("style")) {
        node.removeAttribute("style");
      }
    } else {
      node.setAttribute("style", snap.originalStyle);
    }
    const current = node.getAttribute("style");
    const matched = current === snap.originalStyle;
    if (!matched) allRestored = false;
    details.push({ stage: snap.stage, matched, before: snap.originalStyle, after: current });
    node.removeAttribute(snap.attrKey);
  }
  const target = document.querySelector(`[data-visual-lint-id="${targetId}"]`);
  if (target) target.removeAttribute("data-visual-lint-id");
  return { allRestored, details };
}
"""

_JS_WAIT_TWO_FRAMES = """
() => new Promise((resolve) => requestAnimationFrame(() => requestAnimationFrame(resolve)))
"""

_SELF_TEST_HTML = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>Visual Render Gate Self-Test Fixture</title>
<style>
  * { box-sizing: border-box; margin: 0; padding: 0; }
  body {
    background: #ffffff;
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
    padding: 32px;
  }
  .row {
    display: flex;
    gap: 140px;
    align-items: flex-start;
  }
  .box {
    border: 1px solid #d4d4d8;
    background: #fafafa;
    position: relative;
  }
  #clean-box {
    width: 220px;
    height: 110px;
    overflow: hidden;
    padding: 12px;
  }
  #clipped-box {
    width: 160px;
    height: 90px;
    overflow: hidden;
    padding: 8px;
  }
  #ancestor-clip-parent {
    width: 150px;
    height: 90px;
    overflow: hidden;
    border: 1px solid #d4d4d8;
    background: #fafafa;
    padding: 8px;
  }
  #ancestor-clipped-target {
    width: 130px;
    height: 70px;
    overflow: visible;
  }
  .overflow-badge {
    display: inline-block;
    width: 240px;
    height: 44px;
    background: #dc2626;
    color: #ffffff;
    font-size: 16px;
    font-weight: 700;
    line-height: 44px;
    padding-left: 12px;
  }
</style>
</head>
<body>
  <div class="row">
    <div id="clean-box" class="box" data-visual-lint-target style="color: #09090b;">
      <svg width="180" height="70" viewBox="0 0 180 70" xmlns="http://www.w3.org/2000/svg">
        <rect x="4" y="4" width="172" height="62" rx="6" fill="#18181b" />
        <text x="20" y="40" fill="#ffffff" font-size="15">Clean SVG Box</text>
      </svg>
    </div>

    <div id="clipped-box" class="box" data-visual-lint-target>
      <svg width="260" height="72" viewBox="0 0 260 72" xmlns="http://www.w3.org/2000/svg">
        <rect x="0" y="6" width="250" height="58" rx="4" fill="#b91c1c" />
        <text x="12" y="42" fill="#ffffff" font-size="16">CLIPPED OVERFLOW TEXT</text>
      </svg>
    </div>

    <div id="ancestor-clip-parent">
      <div id="ancestor-clipped-target" data-visual-lint-target style="margin-top: 2px;">
        <div class="overflow-badge">ANCESTOR CLIPPED</div>
      </div>
    </div>
  </div>
</body>
</html>
"""


@dataclass(frozen=True)
class StageDiffResult:
    """Pixel-diff measurement for a single overflow-release stage."""

    stage: int
    element_tag: str
    element_id: str
    clip_box: dict[str, float]
    changed_pixels: int
    max_channel_delta: int
    clipped: bool


@dataclass(frozen=True)
class TargetAuditResult:
    """Aggregated staged overflow-release audit result for one DOM target."""

    target_id: str
    tag: str
    dom_id: str
    clipped: bool
    first_clip_stage: int | None
    styles_restored: bool
    stages: list[StageDiffResult]


def is_allowed_request_url(url: str) -> bool:
    """Return True only for local/in-memory URLs; external network requests are aborted."""
    parsed = urlparse(url)
    scheme = parsed.scheme.lower()
    if scheme in {"data", "blob", "about", "file"}:
        return True
    if scheme in {"http", "https"}:
        host = (parsed.hostname or "").lower()
        return host in LOCALHOST_HOSTS
    return False


def compute_overflow_diff(
    before_path: Path,
    after_path: Path,
    clip_box: dict[str, float],
    *,
    edge_band_px: int = DEFAULT_EDGE_BAND_PX,
    channel_threshold: int = DEFAULT_CHANNEL_THRESHOLD,
    min_changed_pixels: int = DEFAULT_MIN_CHANGED_PIXELS,
) -> tuple[int, int, bool]:
    """Compute pixel diffs strictly outside ``clip_box`` (expanded by ``edge_band_px``).

    Returns ``(changed_pixels, max_channel_delta, clipped)``.
    """
    with Image.open(before_path) as before_img, Image.open(after_path) as after_img:
        before_arr = np.asarray(before_img.convert("RGB"), dtype=np.int16)
        after_arr = np.asarray(after_img.convert("RGB"), dtype=np.int16)

    if before_arr.shape != after_arr.shape:
        raise ValueError(
            f"Screenshot dimension mismatch: before={before_arr.shape} vs after={after_arr.shape}"
        )

    height, width, _ = before_arr.shape
    delta = np.max(np.abs(after_arr - before_arr), axis=2)

    x0 = max(0, int(math.floor(clip_box["x"])) - edge_band_px)
    y0 = max(0, int(math.floor(clip_box["y"])) - edge_band_px)
    x1 = min(width, int(math.ceil(clip_box["x"] + clip_box["width"])) + edge_band_px)
    y1 = min(height, int(math.ceil(clip_box["y"] + clip_box["height"])) + edge_band_px)

    outside_mask = np.ones((height, width), dtype=bool)
    outside_mask[y0:y1, x0:x1] = False

    if not outside_mask.any():
        return 0, 0, False

    outside_deltas = delta[outside_mask]
    max_delta = int(outside_deltas.max())
    changed_pixels = int(np.count_nonzero(outside_deltas > channel_threshold))
    return changed_pixels, max_delta, changed_pixels >= min_changed_pixels


def _find_cached_chromium_executable() -> str | None:
    roots = [
        os.environ.get("PLAYWRIGHT_BROWSERS_PATH") or "",
        str(Path.home() / "AppData" / "Local" / "ms-playwright"),
        str(Path.home() / ".cache" / "ms-playwright"),
    ]
    for root in roots:
        if not root or not Path(root).is_dir():
            continue
        for pattern in ("chromium-*/chrome-win64/chrome.exe", "chromium-*/chrome-linux/chrome"):
            for candidate in sorted(glob.glob(str(Path(root) / pattern)), reverse=True):
                if Path(candidate).is_file():
                    return candidate
    return None


def _launch_python_chromium(playwright: Any) -> Any:
    for kwargs in ({"channel": "msedge"}, {}):
        try:
            return playwright.chromium.launch(headless=True, **kwargs)
        except Exception:  # noqa: BLE001
            continue
    cached = _find_cached_chromium_executable()
    if cached:
        return playwright.chromium.launch(headless=True, executable_path=cached)
    raise RuntimeError("No usable Chromium/Edge browser found for Python Playwright.")


def _capture_with_python_playwright(
    url: str,
    *,
    selector: str,
    viewport_width: int,
    viewport_height: int,
    max_targets: int,
    max_stages: int,
    out_dir: Path,
) -> dict[str, Any]:
    from playwright.sync_api import sync_playwright

    with sync_playwright() as pw:
        browser = _launch_python_chromium(pw)
        try:
            context = browser.new_context(
                viewport={"width": viewport_width, "height": viewport_height},
                device_scale_factor=1,
                reduced_motion="reduce",
            )
            page = context.new_page()

            blocked_urls: list[str] = []

            def _route_handler(route: Any) -> None:
                req_url = route.request.url
                if is_allowed_request_url(req_url):
                    route.continue_()
                else:
                    blocked_urls.append(req_url)
                    route.abort()

            page.route("**/*", _route_handler)
            page.goto(url, wait_until="load", timeout=30_000)
            page.add_style_tag(content=FREEZE_CSS)
            page.evaluate("() => document.fonts ? document.fonts.ready : Promise.resolve()")
            page.evaluate(_JS_WAIT_TWO_FRAMES)

            targets = page.evaluate(_JS_COLLECT_TARGETS, [selector, max_targets])
            captured_targets: list[dict[str, Any]] = []

            for target in targets:
                target_id = target["id"]
                plan = page.evaluate(_JS_PLAN_STAGES, [target_id, max_stages])
                snapshots = plan["snapshots"]

                before_path = out_dir / f"{target_id}_before.png"
                page.screenshot(path=str(before_path), full_page=False)

                stage_records: list[dict[str, Any]] = []
                try:
                    for snap in snapshots:
                        stage_idx = snap["stage"]
                        stage_box = page.evaluate(_JS_APPLY_STAGE, [target_id, stage_idx])
                        page.evaluate(_JS_WAIT_TWO_FRAMES)
                        after_path = out_dir / f"{target_id}_stage_{stage_idx}.png"
                        page.screenshot(path=str(after_path), full_page=False)
                        stage_records.append(
                            {
                                "stage": stage_idx,
                                "tag": snap["tag"],
                                "dom_id": snap["domId"],
                                "clip_box": stage_box or snap["rect"],
                                "after_path": str(after_path),
                            }
                        )
                finally:
                    restore = page.evaluate(_JS_RESTORE_STYLES, [target_id, snapshots])

                captured_targets.append(
                    {
                        "target_id": target_id,
                        "tag": target["tag"],
                        "dom_id": target["domId"],
                        "before_path": str(before_path),
                        "styles_restored": bool(restore.get("allRestored")),
                        "stages": stage_records,
                    }
                )

            return {
                "driver": "python-playwright",
                "blocked_external_requests": blocked_urls,
                "targets": captured_targets,
            }
        finally:
            browser.close()


def _resolve_node_path() -> str:
    paths: list[str] = []
    existing = os.environ.get("NODE_PATH", "")
    if existing:
        paths.extend(p for p in existing.split(os.pathsep) if p)
    frontend_nm = REPO_ROOT / "frontend" / "node_modules"
    if frontend_nm.is_dir():
        paths.append(str(frontend_nm))
    npm_cmd = shutil.which("npm") or shutil.which("npm.cmd")
    if npm_cmd:
        try:
            proc = subprocess.run(
                [npm_cmd, "root", "-g"],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
            global_root = proc.stdout.strip()
            if global_root and Path(global_root).is_dir():
                paths.append(global_root)
        except Exception:  # noqa: BLE001
            pass
    deduped = list(dict.fromkeys(paths))
    return os.pathsep.join(deduped)


_NODE_CAPTURE_DRIVER = r"""
const fs = require("node:fs");
const path = require("node:path");

function loadPlaywright() {
  for (const mod of ["@playwright/test", "playwright", "playwright-core"]) {
    try {
      const loaded = require(mod);
      if (loaded && loaded.chromium) return loaded;
    } catch (_) {}
  }
  throw new Error("Could not resolve Playwright module (@playwright/test or playwright) in NODE_PATH.");
}

async function launchChromium(chromium, cachedExe) {
  for (const opts of [{ channel: "msedge", headless: true }, { headless: true }]) {
    try {
      return await chromium.launch(opts);
    } catch (_) {}
  }
  if (cachedExe) {
    return await chromium.launch({ headless: true, executablePath: cachedExe });
  }
  throw new Error("No usable Chromium/Edge browser found for Node Playwright.");
}

function isAllowedUrl(rawUrl) {
  try {
    const u = new URL(rawUrl);
    const proto = u.protocol.toLowerCase();
    if (proto === "data:" || proto === "blob:" || proto === "about:" || proto === "file:") return true;
    if (proto === "http:" || proto === "https:") {
      const h = u.hostname.toLowerCase();
      return h === "127.0.0.1" || h === "localhost" || h === "::1" || h === "[::1]";
    }
    return false;
  } catch (_) {
    return false;
  }
}

(async () => {
  const cfgPath = process.argv[2];
  const cfg = JSON.parse(fs.readFileSync(cfgPath, "utf8"));
  const { chromium } = loadPlaywright();
  const browser = await launchChromium(chromium, cfg.cachedExe || null);
  try {
    const context = await browser.newContext({
      viewport: { width: cfg.viewportWidth, height: cfg.viewportHeight },
      deviceScaleFactor: 1,
      reducedMotion: "reduce",
    });
    const page = await context.newPage();
    const blockedUrls = [];
    await page.route("**/*", (route) => {
      const reqUrl = route.request().url();
      if (isAllowedUrl(reqUrl)) {
        route.continue();
      } else {
        blockedUrls.push(reqUrl);
        route.abort();
      }
    });

    await page.goto(cfg.url, { waitUntil: "load", timeout: 30000 });
    await page.addStyleTag({ content: cfg.freezeCss });
    await page.evaluate(() => (document.fonts ? document.fonts.ready : Promise.resolve()));
    await page.evaluate(() => new Promise((r) => requestAnimationFrame(() => requestAnimationFrame(r))));

    const collectTargetsFn = eval("(" + cfg.jsCollectTargets + ")");
    const planStagesFn = eval("(" + cfg.jsPlanStages + ")");
    const applyStageFn = eval("(" + cfg.jsApplyStage + ")");
    const restoreStylesFn = eval("(" + cfg.jsRestoreStyles + ")");

    const targets = await page.evaluate(collectTargetsFn, [cfg.selector, cfg.maxTargets]);
    const capturedTargets = [];

    for (const target of targets) {
      const targetId = target.id;
      const plan = await page.evaluate(planStagesFn, [targetId, cfg.maxStages]);
      const snapshots = plan.snapshots;

      const beforePath = path.join(cfg.outDir, `${targetId}_before.png`);
      await page.screenshot({ path: beforePath, fullPage: false });

      const stageRecords = [];
      let restore = { allRestored: false };
      try {
        for (const snap of snapshots) {
          const stageBox = await page.evaluate(applyStageFn, [targetId, snap.stage]);
          await page.evaluate(() => new Promise((r) => requestAnimationFrame(() => requestAnimationFrame(r))));
          const afterPath = path.join(cfg.outDir, `${targetId}_stage_${snap.stage}.png`);
          await page.screenshot({ path: afterPath, fullPage: false });
          stageRecords.push({
            stage: snap.stage,
            tag: snap.tag,
            dom_id: snap.domId,
            clip_box: stageBox || snap.rect,
            after_path: afterPath,
          });
        }
      } finally {
        restore = await page.evaluate(restoreStylesFn, [targetId, snapshots]);
      }

      capturedTargets.push({
        target_id: targetId,
        tag: target.tag,
        dom_id: target.domId,
        before_path: beforePath,
        styles_restored: Boolean(restore && restore.allRestored),
        stages: stageRecords,
      });
    }

    fs.writeFileSync(
      cfg.resultPath,
      JSON.stringify(
        {
          driver: "node-playwright",
          blocked_external_requests: blockedUrls,
          targets: capturedTargets,
        },
        null,
        2,
      ),
      "utf8",
    );
  } finally {
    await browser.close();
  }
})().catch((err) => {
  console.error(err && err.stack ? err.stack : String(err));
  process.exit(1);
});
"""


def _capture_with_node_playwright(
    url: str,
    *,
    selector: str,
    viewport_width: int,
    viewport_height: int,
    max_targets: int,
    max_stages: int,
    out_dir: Path,
) -> dict[str, Any]:
    node_exe = shutil.which("node")
    if not node_exe:
        raise RuntimeError(
            "Neither Python playwright nor Node.js is available to run visual render audit."
        )
    driver_js = out_dir / "driver.cjs"
    cfg_json = out_dir / "config.json"
    result_json = out_dir / "result.json"

    driver_js.write_text(_NODE_CAPTURE_DRIVER, encoding="utf-8")
    cfg_json.write_text(
        json.dumps(
            {
                "url": url,
                "selector": selector,
                "viewportWidth": viewport_width,
                "viewportHeight": viewport_height,
                "maxTargets": max_targets,
                "maxStages": max_stages,
                "outDir": str(out_dir),
                "resultPath": str(result_json),
                "freezeCss": FREEZE_CSS,
                "cachedExe": _find_cached_chromium_executable(),
                "jsCollectTargets": _JS_COLLECT_TARGETS,
                "jsPlanStages": _JS_PLAN_STAGES,
                "jsApplyStage": _JS_APPLY_STAGE,
                "jsRestoreStyles": _JS_RESTORE_STYLES,
            }
        ),
        encoding="utf-8",
    )

    env = os.environ.copy()
    node_path = _resolve_node_path()
    if node_path:
        env["NODE_PATH"] = node_path

    proc = subprocess.run(
        [node_exe, str(driver_js), str(cfg_json)],
        env=env,
        capture_output=True,
        text=True,
        timeout=90,
        check=False,
    )
    if proc.returncode != 0 or not result_json.is_file():
        raise RuntimeError(
            f"Node Playwright visual capture failed (rc={proc.returncode}):\n"
            f"stdout: {proc.stdout}\nstderr: {proc.stderr}"
        )
    return json.loads(result_json.read_text(encoding="utf-8"))


def _has_python_playwright() -> bool:
    try:
        import playwright.sync_api  # noqa: F401
    except Exception:  # noqa: BLE001
        return False
    return True


def audit_url(
    url: str,
    *,
    selector: str = DEFAULT_AUTO_SELECTORS,
    viewport_width: int = DEFAULT_VIEWPORT_WIDTH,
    viewport_height: int = DEFAULT_VIEWPORT_HEIGHT,
    max_targets: int = 24,
    max_stages: int = DEFAULT_MAX_STAGES,
    edge_band_px: int = DEFAULT_EDGE_BAND_PX,
    channel_threshold: int = DEFAULT_CHANNEL_THRESHOLD,
    min_changed_pixels: int = DEFAULT_MIN_CHANGED_PIXELS,
) -> dict[str, Any]:
    """Run deterministic staged overflow-release visual audit on ``url``."""
    with tempfile.TemporaryDirectory(prefix="daa-visual-lint-") as tmp:
        out_dir = Path(tmp)
        capture_fn = (
            _capture_with_python_playwright
            if _has_python_playwright()
            else _capture_with_node_playwright
        )
        raw = capture_fn(
            url,
            selector=selector,
            viewport_width=viewport_width,
            viewport_height=viewport_height,
            max_targets=max_targets,
            max_stages=max_stages,
            out_dir=out_dir,
        )

        results: list[TargetAuditResult] = []
        for item in raw["targets"]:
            before_path = Path(item["before_path"])
            stage_results: list[StageDiffResult] = []
            first_clip_stage: int | None = None
            for st in item["stages"]:
                changed, max_delta, clipped = compute_overflow_diff(
                    before_path,
                    Path(st["after_path"]),
                    st["clip_box"],
                    edge_band_px=edge_band_px,
                    channel_threshold=channel_threshold,
                    min_changed_pixels=min_changed_pixels,
                )
                if clipped and first_clip_stage is None:
                    first_clip_stage = int(st["stage"])
                stage_results.append(
                    StageDiffResult(
                        stage=int(st["stage"]),
                        element_tag=str(st["tag"]),
                        element_id=str(st["dom_id"]),
                        clip_box=st["clip_box"],
                        changed_pixels=changed,
                        max_channel_delta=max_delta,
                        clipped=clipped,
                    )
                )
            results.append(
                TargetAuditResult(
                    target_id=str(item["target_id"]),
                    tag=str(item["tag"]),
                    dom_id=str(item["dom_id"]),
                    clipped=first_clip_stage is not None,
                    first_clip_stage=first_clip_stage,
                    styles_restored=bool(item["styles_restored"]),
                    stages=stage_results,
                )
            )

    clipped_count = sum(1 for r in results if r.clipped)
    unrestored_count = sum(1 for r in results if not r.styles_restored)
    return {
        "url": url,
        "driver": raw["driver"],
        "viewport": {"width": viewport_width, "height": viewport_height},
        "blocked_external_requests": raw["blocked_external_requests"],
        "targets_checked": len(results),
        "clipped_count": clipped_count,
        "unrestored_count": unrestored_count,
        "passed": clipped_count == 0 and unrestored_count == 0,
        "targets": [asdict(r) for r in results],
    }


def _start_fixture_server(html: str) -> tuple[http.server.ThreadingHTTPServer, str]:
    payload = html.encode("utf-8")

    class _FixtureHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _FixtureHandler)
    port = int(server.server_address[1])
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, f"http://127.0.0.1:{port}/"


def run_self_test() -> dict[str, Any]:
    """Run built-in self-test verifying clean pass, clipped detection, and DOM restoration."""
    server, url = _start_fixture_server(_SELF_TEST_HTML)
    try:
        report = audit_url(
            url,
            selector="[data-visual-lint-target]",
            viewport_width=1280,
            viewport_height=600,
        )
    finally:
        server.shutdown()
        server.server_close()

    by_id = {t["dom_id"]: t for t in report["targets"]}
    checks: dict[str, bool] = {
        "clean_box_passed": (
            "clean-box" in by_id
            and not by_id["clean-box"]["clipped"]
            and by_id["clean-box"]["styles_restored"]
        ),
        "clipped_box_detected": (
            "clipped-box" in by_id
            and by_id["clipped-box"]["clipped"]
            and by_id["clipped-box"]["first_clip_stage"] == 0
            and by_id["clipped-box"]["styles_restored"]
        ),
        "ancestor_clipped_detected": (
            "ancestor-clipped-target" in by_id
            and by_id["ancestor-clipped-target"]["clipped"]
            and by_id["ancestor-clipped-target"]["first_clip_stage"] == 1
            and by_id["ancestor-clipped-target"]["styles_restored"]
        ),
        "all_styles_restored": report["unrestored_count"] == 0,
    }
    return {
        "mode": "self-test",
        "driver": report["driver"],
        "passed": all(checks.values()),
        "checks": checks,
        "report": report,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Deterministic staged overflow-release paint-diff visual gate."
    )
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument(
        "--self-test",
        action="store_true",
        help="Run built-in clean vs clipped fixture verification.",
    )
    mode.add_argument(
        "--url",
        type=str,
        help="Audit a live or local HTTP(S) page for overflow clipping.",
    )
    parser.add_argument(
        "--selector",
        default=DEFAULT_AUTO_SELECTORS,
        help="CSS selector for elements to audit in --url mode.",
    )
    parser.add_argument("--width", type=int, default=DEFAULT_VIEWPORT_WIDTH)
    parser.add_argument("--height", type=int, default=DEFAULT_VIEWPORT_HEIGHT)
    parser.add_argument("--edge-band", type=int, default=DEFAULT_EDGE_BAND_PX)
    parser.add_argument("--channel-threshold", type=int, default=DEFAULT_CHANNEL_THRESHOLD)
    parser.add_argument("--min-changed-pixels", type=int, default=DEFAULT_MIN_CHANGED_PIXELS)
    parser.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON summary.")
    args = parser.parse_args(argv)

    if args.self_test:
        outcome = run_self_test()
        if args.as_json:
            print(json.dumps(outcome, ensure_ascii=False, indent=2))
        else:
            status = "PASS" if outcome["passed"] else "FAIL"
            print(f"[visual-lint self-test] {status} (driver={outcome['driver']})")
            for name, ok in outcome["checks"].items():
                print(f"  - {name}: {'PASS' if ok else 'FAIL'}")
            for target in outcome["report"]["targets"]:
                stage_summary = ", ".join(
                    f"s{s['stage']}={s['changed_pixels']}px" for s in target["stages"]
                )
                print(
                    f"  * #{target['dom_id']}: clipped={target['clipped']} "
                    f"restored={target['styles_restored']} ({stage_summary})"
                )
        return 0 if outcome["passed"] else 1

    report = audit_url(
        args.url,
        selector=args.selector,
        viewport_width=args.width,
        viewport_height=args.height,
        edge_band_px=args.edge_band,
        channel_threshold=args.channel_threshold,
        min_changed_pixels=args.min_changed_pixels,
    )
    if args.as_json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        status = "PASS" if report["passed"] else "FAIL"
        print(
            f"[visual-lint] {status}: checked={report['targets_checked']} "
            f"clipped={report['clipped_count']} unrestored={report['unrestored_count']} "
            f"(driver={report['driver']})"
        )
        for target in report["targets"]:
            if target["clipped"] or not target["styles_restored"]:
                label = target["dom_id"] or target["tag"]
                print(
                    f"  - {label}: clipped={target['clipped']} "
                    f"first_stage={target['first_clip_stage']} "
                    f"restored={target['styles_restored']}"
                )
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())

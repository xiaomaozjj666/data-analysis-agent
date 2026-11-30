// 剪贴板写入辅助：优先使用异步 Clipboard API，HTTP 非安全上下文或受限环境下
// 自动回退到隐藏 textarea + document.execCommand("copy")。
function fallbackExecCommandCopy(text: string): boolean {
  if (typeof document === "undefined" || typeof document.execCommand !== "function") {
    return false;
  }
  const textarea = document.createElement("textarea");
  textarea.value = text;
  textarea.setAttribute("readonly", "");
  textarea.style.position = "fixed";
  textarea.style.top = "-9999px";
  textarea.style.left = "-9999px";
  textarea.style.opacity = "0";
  document.body.appendChild(textarea);
  textarea.select();
  let ok = false;
  try {
    ok = document.execCommand("copy");
  } catch {
    ok = false;
  } finally {
    textarea.remove();
  }
  return ok;
}

export function copyText(text: string): Promise<void> {
  if (typeof navigator !== "undefined" && navigator.clipboard?.writeText) {
    if (typeof document === "undefined" || typeof document.execCommand !== "function") {
      return navigator.clipboard.writeText(text);
    }
    return navigator.clipboard.writeText(text).catch((err) => {
      if (fallbackExecCommandCopy(text)) return;
      throw err;
    });
  }
  if (fallbackExecCommandCopy(text)) return Promise.resolve();
  return Promise.reject(new Error("clipboard unavailable"));
}

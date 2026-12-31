import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import {
  ApiError,
  api,
  cleanupEmptySessions,
  describeApiError,
  fetchJsonWithTimeout,
  fetchWithRetry,
  logout,
  requestHeaders,
  uploadWithProgress,
} from "../api";

type ProgressHandler = (event: Partial<ProgressEvent> & { lengthComputable: boolean }) => void;

class FakeXHR {
  static instances: FakeXHR[] = [];
  upload: { onprogress: ProgressHandler | null } = { onprogress: null };
  status = 0;
  responseText = "";
  headers: Record<string, string> = {};
  sent: FormData | null = null;
  onload: (() => void) | null = null;
  onerror: (() => void) | null = null;
  onabort: (() => void) | null = null;
  ontimeout: (() => void) | null = null;
  timeout = 0;
  aborted = false;

  constructor() {
    FakeXHR.instances.push(this);
  }

  open() {}
  setRequestHeader(key: string, value: string) {
    this.headers[key] = value;
  }
  getResponseHeader(name: string) {
    return this.headers[name.toLowerCase()] ?? null;
  }
  send(form: FormData) {
    this.sent = form;
  }
  abort() {
    this.aborted = true;
    this.onabort?.();
  }
  respond(status: number, body: string, contentType = "application/json") {
    this.status = status;
    this.responseText = body;
    this.headers["content-type"] = contentType;
    this.onload?.();
  }
  fail() {
    this.onerror?.();
  }
  triggerTimeout() {
    this.ontimeout?.();
  }
}

function latestXhr(): FakeXHR {
  const instance = FakeXHR.instances[FakeXHR.instances.length - 1];
  if (!instance) throw new Error("没有创建 XHR 实例");
  return instance;
}

beforeEach(() => {
  FakeXHR.instances = [];
  vi.stubGlobal("XMLHttpRequest", FakeXHR);
  window.localStorage.clear();
});

afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe("requestHeaders / describeApiError", () => {
  it("存在访问令牌时附加 X-App-Token", () => {
    window.localStorage.setItem("data-desk-access-token", "token-1");
    expect(requestHeaders({ "X-Custom": "1" })).toEqual({
      "X-Custom": "1",
      "X-App-Token": "token-1",
    });
  });

  it("无令牌时只保留原 headers", () => {
    expect(requestHeaders()).toEqual({});
  });

  it("错误描述覆盖空值 / 字符串截断 / detail / message / error / 无法序列化", () => {
    expect(describeApiError(null, 500)).toBe("请求失败 (500)");
    expect(describeApiError("", 502)).toBe("请求失败 (502)");
    expect(describeApiError("x".repeat(300), 500)).toHaveLength(201);
    expect(describeApiError({ detail: "明细" }, 400)).toBe("明细");
    expect(describeApiError({ message: "消息" }, 400)).toBe("消息");
    expect(describeApiError({ error: "错误" }, 400)).toBe("错误");
    expect(describeApiError({ foo: "bar" }, 400)).toBe('{"foo":"bar"}');
    const circular: Record<string, unknown> = {};
    circular.self = circular;
    expect(describeApiError(circular, 418)).toBe("请求失败 (418)");
    expect(describeApiError(42, 400)).toBe("42");
  });

  it("将 Cloudflare / 反代 HTML 错误页翻译为友好中文提示，不泄漏原始标签", () => {
    const cf502Html =
      '<!DOCTYPE html> <!--[if lt IE 7]> <html class="no-js ie6 oldie" lang="en-US"> <![endif]--> <title>jjz68.cn | 502: Bad gateway</title></html>';
    const msg502 = describeApiError(cf502Html, 502);
    expect(msg502).toContain("502");
    expect(msg502).not.toContain("<!DOCTYPE");
    expect(msg502).not.toContain("<html");

    expect(describeApiError("<html><body>503 Service Unavailable</body></html>", 503)).toContain("503");
    expect(describeApiError("<!doctype html><html><body>504</body></html>", 504)).toContain("504");
    expect(describeApiError(cf502Html, 522)).toContain("522");
    expect(describeApiError(cf502Html, 524)).toContain("524");
    expect(describeApiError("<html><body>Forbidden</body></html>", 403)).toContain("403");
    expect(describeApiError("<html><body>Rate limited</body></html>", 429)).toContain("429");
    expect(describeApiError("<html><body>Server Error</body></html>", 500)).toContain("500");
    expect(describeApiError("<html><body>Not Found</body></html>", 404)).toBe("请求失败 (404)");
  });
});

describe("api", () => {
  it("解析 JSON 响应", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(() =>
        Promise.resolve(
          new Response(JSON.stringify({ ok: true }), {
            status: 200,
            headers: { "content-type": "application/json" },
          }),
        ),
      ),
    );
    await expect(api<{ ok: boolean }>("/x")).resolves.toEqual({ ok: true });
  });

  it("非 JSON 响应按文本返回", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(() => Promise.resolve(new Response("plain", { status: 200, headers: { "content-type": "text/plain" } }))),
    );
    await expect(api("/x")).resolves.toBe("plain");
  });

  it("非 2xx 抛 ApiError 并保留 Retry-After", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(() =>
        Promise.resolve(
          new Response(JSON.stringify({ detail: "太频繁" }), {
            status: 429,
            headers: { "content-type": "application/json", "retry-after": "3" },
          }),
        ),
      ),
    );
    await expect(api("/x")).rejects.toMatchObject({
      name: "ApiError",
      status: 429,
      message: "太频繁",
      retryAfter: 3,
    });
  });

  it("用户主动取消时原样抛出 AbortError", async () => {
    const controller = new AbortController();
    vi.stubGlobal(
      "fetch",
      vi.fn(
        (_url: string, init: RequestInit) =>
          new Promise((_resolve, reject) => {
            init.signal?.addEventListener("abort", () =>
              reject(new DOMException("Aborted", "AbortError")),
            );
          }),
      ),
    );
    const pending = api("/x", { signal: controller.signal });
    controller.abort();
    await expect(pending).rejects.toMatchObject({ name: "AbortError" });
  });

  it("内部超时被翻译成友好提示", async () => {
    vi.useFakeTimers();
    vi.stubGlobal(
      "fetch",
      vi.fn(
        (_url: string, init: RequestInit) =>
          new Promise((_resolve, reject) => {
            init.signal?.addEventListener("abort", () =>
              reject(new DOMException("Aborted", "AbortError")),
            );
          }),
      ),
    );
    const assertion = expect(api("/x", { timeoutMs: 500, retries: 0 })).rejects.toThrow(
      "连接服务超时，请检查网络后重试。",
    );
    vi.advanceTimersByTime(500);
    await assertion;
  });

  it("带用户信号时仍保留超时兜底，并在结束后移除监听", async () => {
    vi.useFakeTimers();
    const controller = new AbortController();
    const removeSpy = vi.spyOn(controller.signal, "removeEventListener");
    vi.stubGlobal(
      "fetch",
      vi.fn(
        (_url: string, init: RequestInit) =>
          new Promise((_resolve, reject) => {
            init.signal?.addEventListener("abort", () =>
              reject(new DOMException("Aborted", "AbortError")),
            );
          }),
      ),
    );
    const assertion = expect(
      api("/x", { signal: controller.signal, timeoutMs: 200, retries: 0 }),
    ).rejects.toThrow("连接服务超时，请检查网络后重试。");
    vi.advanceTimersByTime(200);
    await assertion;
    // 长生命周期 signal 上不能残留每次请求的 abort 回调
    expect(removeSpy).toHaveBeenCalledWith("abort", expect.any(Function));
  });

  it("网络错误在关闭重试时原样向上抛", async () => {
    vi.stubGlobal("fetch", vi.fn(() => Promise.reject(new TypeError("network down"))));
    await expect(api("/x", { retries: 0 })).rejects.toThrow("network down");
  });

  it("GET 请求默认自动重试 2 次（含 502/503/504 瞬时网关错误与超时）", async () => {
    vi.useFakeTimers();
    let calls = 0;
    const fetchMock = vi.fn(() => {
      calls += 1;
      if (calls === 1) {
        return Promise.resolve(new Response("Bad Gateway", { status: 502 }));
      }
      if (calls === 2) {
        return Promise.resolve(new Response("Gateway Timeout", { status: 504 }));
      }
      return Promise.resolve(
        new Response(JSON.stringify({ ok: true, attempt: calls }), {
          status: 200,
          headers: { "content-type": "application/json" },
        }),
      );
    });
    vi.stubGlobal("fetch", fetchMock);

    const pending = api<{ ok: boolean; attempt: number }>("/sessions");
    await vi.advanceTimersByTimeAsync(400);
    await vi.advanceTimersByTimeAsync(800);
    await expect(pending).resolves.toEqual({ ok: true, attempt: 3 });
    expect(fetchMock).toHaveBeenCalledTimes(3);
  });

  it("POST 等写请求默认不重试，且 502/503/504 永不重试写请求", async () => {
    const fetchNetworkFail = vi.fn(() => Promise.reject(new TypeError("Failed to fetch")));
    vi.stubGlobal("fetch", fetchNetworkFail);
    await expect(api("/submit", { method: "POST" })).rejects.toThrow("Failed to fetch");
    expect(fetchNetworkFail).toHaveBeenCalledTimes(1);

    const fetchGatewayFail = vi.fn(() =>
      Promise.resolve(new Response(JSON.stringify({ detail: "网关异常" }), {
        status: 503,
        headers: { "content-type": "application/json" },
      })),
    );
    vi.stubGlobal("fetch", fetchGatewayFail);
    await expect(api("/submit", { method: "POST", retries: 2 })).rejects.toMatchObject({
      name: "ApiError",
      status: 503,
      message: "网关异常",
    });
    expect(fetchGatewayFail).toHaveBeenCalledTimes(1);
  });

  it("retries > 0 时对网络层 TypeError 指数退避重试并在恢复后成功", async () => {
    vi.useFakeTimers();
    let calls = 0;
    const fetchMock = vi.fn(() => {
      calls += 1;
      if (calls < 3) return Promise.reject(new TypeError("Failed to fetch"));
      return Promise.resolve(
        new Response(JSON.stringify({ ok: true, attempt: calls }), {
          status: 200,
          headers: { "content-type": "application/json" },
        }),
      );
    });
    vi.stubGlobal("fetch", fetchMock);

    const pending = api<{ ok: boolean; attempt: number }>("/sessions", { retries: 2 });
    await vi.advanceTimersByTimeAsync(400);
    await vi.advanceTimersByTimeAsync(800);
    await expect(pending).resolves.toEqual({ ok: true, attempt: 3 });
    expect(fetchMock).toHaveBeenCalledTimes(3);
  });

  it("retries > 0 时对内部超时重试；全部耗尽后抛出统一中文超时提示", async () => {
    vi.useFakeTimers();
    const fetchMock = vi.fn(
      (_url: string, init: RequestInit) =>
        new Promise<Response>((_resolve, reject) => {
          init.signal?.addEventListener("abort", () =>
            reject(new DOMException("Aborted", "AbortError")),
          );
        }),
    );
    vi.stubGlobal("fetch", fetchMock);

    const assertion = expect(
      api("/slow", { timeoutMs: 100, retries: 1 }),
    ).rejects.toThrow("连接服务超时，请检查网络后重试。");
    // 第 1 次超时 (100ms) → 退避 (400ms) → 第 2 次超时 (100ms)
    await vi.advanceTimersByTimeAsync(100);
    await vi.advanceTimersByTimeAsync(400);
    await vi.advanceTimersByTimeAsync(100);
    await assertion;
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });

  it("服务器已返回 ApiError（4xx/5xx）时即使启用 retries 也不重试", async () => {
    const fetchMock = vi.fn(() =>
      Promise.resolve(
        new Response(JSON.stringify({ detail: "会话不存在" }), {
          status: 404,
          headers: { "content-type": "application/json" },
        }),
      ),
    );
    vi.stubGlobal("fetch", fetchMock);

    await expect(api("/missing", { retries: 2 })).rejects.toMatchObject({
      name: "ApiError",
      status: 404,
      message: "会话不存在",
    });
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it("退避等待期间触发 AbortSignal 立即中断且不发起后续重试", async () => {
    vi.useFakeTimers();
    const controller = new AbortController();
    const fetchMock = vi.fn(() => Promise.reject(new TypeError("Failed to fetch")));
    vi.stubGlobal("fetch", fetchMock);

    const pending = api("/abort-during-backoff", { retries: 2, signal: controller.signal });
    // 让第 1 次失败进入 400ms 退避等待
    await vi.advanceTimersByTimeAsync(10);
    controller.abort();
    await expect(pending).rejects.toMatchObject({ name: "AbortError" });
    await vi.advanceTimersByTimeAsync(2000);
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it("非法 retries（NaN / 负数）安全退化为仅请求一次", async () => {
    const fetchMock = vi.fn(() => Promise.reject(new TypeError("offline")));
    vi.stubGlobal("fetch", fetchMock);
    await expect(api("/x", { retries: Number.NaN })).rejects.toThrow("offline");
    await expect(api("/x", { retries: -3 })).rejects.toThrow("offline");
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });
});

describe("uploadWithProgress", () => {
  const form = () => new FormData();

  it("成功上传解析 JSON 并回调进度", async () => {
    const onProgress = vi.fn();
    const pending = uploadWithProgress<{ id: string }>("/upload", form(), { onProgress });
    const xhr = latestXhr();
    expect(xhr.headers["X-App-Token"]).toBeUndefined();
    xhr.upload.onprogress?.({ lengthComputable: true, loaded: 5, total: 10 });
    expect(onProgress).toHaveBeenCalledWith(50);
    // 无法计算长度时忽略进度
    xhr.upload.onprogress?.({ lengthComputable: false, loaded: 1, total: 0 });
    expect(onProgress).toHaveBeenCalledTimes(1);
    xhr.respond(201, JSON.stringify({ id: "s1" }));
    await expect(pending).resolves.toEqual({ id: "s1" });
  });

  it("非 JSON 成功响应按文本返回，非法 JSON 保留原文", async () => {
    const pending = uploadWithProgress("/upload", form());
    latestXhr().respond(200, "{broken", "application/json");
    await expect(pending).resolves.toBe("{broken");

    const textPending = uploadWithProgress("/upload", form());
    latestXhr().respond(200, "ok", "text/plain");
    await expect(textPending).resolves.toBe("ok");
  });

  it("非 2xx 抛 ApiError", async () => {
    const pending = uploadWithProgress("/upload", form());
    latestXhr().respond(413, JSON.stringify({ detail: "文件过大" }), "application/json");
    await expect(pending).rejects.toMatchObject({ name: "ApiError", status: 413, message: "文件过大" });
  });

  it("网络错误抛 TypeError", async () => {
    const pending = uploadWithProgress("/upload", form());
    latestXhr().fail();
    await expect(pending).rejects.toBeInstanceOf(TypeError);
  });

  it("传入已取消的 signal 立即拒绝，不发送请求", async () => {
    const controller = new AbortController();
    controller.abort();
    await expect(
      uploadWithProgress("/upload", form(), { signal: controller.signal }),
    ).rejects.toMatchObject({ name: "AbortError" });
    // 已取消的请求直接拒绝，不创建 XHR
    expect(FakeXHR.instances).toHaveLength(0);
  });

  it("上传途中取消会中断 XHR 并抛 AbortError", async () => {
    const controller = new AbortController();
    const pending = uploadWithProgress("/upload", form(), { signal: controller.signal });
    const xhr = latestXhr();
    controller.abort();
    expect(xhr.aborted).toBe(true);
    await expect(pending).rejects.toMatchObject({ name: "AbortError" });
  });

  it("设置 XHR timeout 并在超时时给出中文提示", async () => {
    const pending = uploadWithProgress("/upload", form(), { timeoutMs: 15_000 });
    const xhr = latestXhr();
    expect(xhr.timeout).toBe(15_000);
    xhr.triggerTimeout();
    await expect(pending).rejects.toThrow("文件上传超时，请检查网络连接或拆分文件后重试。");
  });
});

describe("logout / cleanupEmptySessions", () => {
  it("logout 调用后端 /api/auth/logout 并清除本地访问令牌", async () => {
    window.localStorage.setItem("data-desk-access-token", "secret-token");
    const fetchMock = vi.fn(() =>
      Promise.resolve(
        new Response(JSON.stringify({ ok: true }), {
          status: 200,
          headers: { "content-type": "application/json" },
        }),
      ),
    );
    vi.stubGlobal("fetch", fetchMock);
    await logout();
    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect(String((fetchMock.mock.calls[0] as unknown[])[0])).toContain("/api/auth/logout");
    expect(window.localStorage.getItem("data-desk-access-token")).toBeNull();
  });

  it("logout 在后端请求失败时仍清理本地访问令牌", async () => {
    window.localStorage.setItem("data-desk-access-token", "secret-token");
    vi.stubGlobal("fetch", vi.fn(() => Promise.reject(new TypeError("offline"))));
    await expect(logout()).resolves.toBeUndefined();
    expect(window.localStorage.getItem("data-desk-access-token")).toBeNull();
  });

  it("cleanupEmptySessions 按约定向后端提交 keep_session_ids", async () => {
    const fetchMock = vi.fn(() =>
      Promise.resolve(
        new Response(JSON.stringify({ moved: 2, trash_dir: "/tmp/trash", failed: [] }), {
          status: 200,
          headers: { "content-type": "application/json" },
        }),
      ),
    );
    vi.stubGlobal("fetch", fetchMock);
    const res = await cleanupEmptySessions({ keepSessionIds: ["s-current"] });
    expect(res).toEqual({ moved: 2, trash_dir: "/tmp/trash", failed: [] });
    const [url, init] = fetchMock.mock.calls[0] as unknown as [string, RequestInit];
    expect(url).toContain("/api/sessions/cleanup-empty");
    expect(JSON.parse(String(init.body))).toEqual({
      dry_run: false,
      confirm: true,
      keep_session_ids: ["s-current"],
    });
  });
});

describe("fetchJsonWithTimeout", () => {
  it("成功返回 JSON", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(() =>
        Promise.resolve(
          new Response(JSON.stringify({ thumbnail: "x" }), {
            status: 200,
            headers: { "content-type": "application/json" },
          }),
        ),
      ),
    );
    await expect(fetchJsonWithTimeout("/thumb")).resolves.toEqual({ thumbnail: "x" });
  });

  it("非 2xx 抛 ApiError", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(() => Promise.resolve(new Response("丢失", { status: 404 }))),
    );
    await expect(fetchJsonWithTimeout("/thumb")).rejects.toBeInstanceOf(ApiError);
  });

  it("单次超时后以 TimeoutError 退出，避免永久挂起", async () => {
    vi.useFakeTimers();
    vi.stubGlobal(
      "fetch",
      vi.fn(
        (_url: string, init: RequestInit) =>
          new Promise((_resolve, reject) => {
            init.signal?.addEventListener("abort", () =>
              reject(new DOMException("Aborted", "AbortError")),
            );
          }),
      ),
    );
    const assertion = expect(
      fetchJsonWithTimeout("/thumb", 100, { retries: 0 }),
    ).rejects.toMatchObject({
      name: "TimeoutError",
    });
    vi.advanceTimersByTime(100);
    await assertion;
  });

  it("默认对瞬时 503 与网络抖动自动重试，并支持外部 AbortSignal 立即取消", async () => {
    vi.useFakeTimers();
    let calls = 0;
    const fetchMock = vi.fn(() => {
      calls += 1;
      if (calls === 1) return Promise.resolve(new Response("busy", { status: 503 }));
      return Promise.resolve(
        new Response(JSON.stringify({ ok: true }), {
          status: 200,
          headers: { "content-type": "application/json" },
        }),
      );
    });
    vi.stubGlobal("fetch", fetchMock);

    const pending = fetchJsonWithTimeout<{ ok: boolean }>("/thumb");
    await vi.advanceTimersByTimeAsync(400);
    await expect(pending).resolves.toEqual({ ok: true });
    expect(fetchMock).toHaveBeenCalledTimes(2);

    // 切换会话触发外部 signal.abort() 时立即以 AbortError 终止，不进入重试
    const controller = new AbortController();
    const cancelMock = vi.fn(
      (_url: string, init: RequestInit) =>
        new Promise((_resolve, reject) => {
          init.signal?.addEventListener("abort", () =>
            reject(new DOMException("Aborted", "AbortError")),
          );
        }),
    );
    vi.stubGlobal("fetch", cancelMock);
    const canceled = fetchJsonWithTimeout("/thumb-cancel", 5000, { signal: controller.signal });
    controller.abort();
    await expect(canceled).rejects.toMatchObject({ name: "AbortError" });
    expect(cancelMock).toHaveBeenCalledTimes(1);
  });
});

describe("fetchWithRetry", () => {
  it("不传 consume 时直接返回 Response，并在 502 后自动重试成功", async () => {
    vi.useFakeTimers();
    let calls = 0;
    const fetchMock = vi.fn(() => {
      calls += 1;
      if (calls === 1) return Promise.resolve(new Response("upstream error", { status: 502 }));
      return Promise.resolve(new Response("hello", { status: 200 }));
    });
    vi.stubGlobal("fetch", fetchMock);

    const pending = fetchWithRetry("/raw");
    await vi.advanceTimersByTimeAsync(400);
    const resp = await pending;
    expect(resp.status).toBe(200);
    expect(await resp.text()).toBe("hello");
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });

  it("对 Cloudflare 520-524 瞬时源站错误自动重试，全部耗尽后输出可读中文而非 HTML", async () => {
    vi.useFakeTimers();
    const cfHtml =
      '<!DOCTYPE html> <!--[if lt IE 7]> <html class="no-js ie6 oldie" lang="en-US"> <![endif]--> <body>522</body></html>';
    let calls = 0;
    const recoverMock = vi.fn(() => {
      calls += 1;
      if (calls === 1) {
        return Promise.resolve(
          new Response(cfHtml, { status: 522, headers: { "content-type": "text/html; charset=UTF-8" } }),
        );
      }
      if (calls === 2) {
        return Promise.resolve(
          new Response(cfHtml, { status: 524, headers: { "content-type": "text/html; charset=UTF-8" } }),
        );
      }
      return Promise.resolve(
        new Response(JSON.stringify({ id: "demo_01" }), {
          status: 200,
          headers: { "content-type": "application/json" },
        }),
      );
    });
    vi.stubGlobal("fetch", recoverMock);

    const recovered = api<{ id: string }>("/api/sessions/demo_01", { retries: 2 });
    await vi.advanceTimersByTimeAsync(400);
    await vi.advanceTimersByTimeAsync(800);
    await expect(recovered).resolves.toEqual({ id: "demo_01" });
    expect(recoverMock).toHaveBeenCalledTimes(3);

    // 全部重试仍返回 Cloudflare 502 HTML（哪怕带异常 application/json 头）时，抛出干净中文提示
    const failMock = vi.fn(() =>
      Promise.resolve(
        new Response(cfHtml, {
          status: 502,
          headers: { "content-type": "application/json" },
        }),
      ),
    );
    vi.stubGlobal("fetch", failMock);
    const failed = api("/api/sessions/demo_01", { retries: 1 });
    const assertion = expect(failed).rejects.toMatchObject({
      name: "ApiError",
      status: 502,
      message: expect.stringContaining("502"),
    });
    await vi.advanceTimersByTimeAsync(400);
    await assertion;
    await failed.catch((err: Error) => {
      expect(err.message).not.toContain("<!DOCTYPE");
    });
    expect(failMock).toHaveBeenCalledTimes(2);
  });
});

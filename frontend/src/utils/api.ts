import { API_URL, ACCESS_TOKEN_KEY } from "../constants";

type HeadersInit = Record<string, string>;

interface ApiOptions extends RequestInit {
  timeoutMs?: number;
  signal?: AbortSignal;
  /**
   * 网络层故障（TypeError: Failed to fetch / 超时）或幂等读请求的瞬时网关错误
   * （502/503/504 及 Cloudflare 520–524）时的额外重试次数。
   * 默认值：幂等读请求（GET/HEAD）为 2，写请求（POST/PUT/PATCH/DELETE）为 0。
   * 显式传入 0 可关闭重试；用户主动取消（AbortSignal）与 4xx/500 一律不重试。
   */
  retries?: number;
}

const TRANSIENT_GATEWAY_STATUSES = new Set([502, 503, 504, 520, 521, 522, 523, 524]);
const DEFAULT_GET_TIMEOUT_MS = 15_000;
const DEFAULT_MUTATION_TIMEOUT_MS = 30_000;
const DEFAULT_GET_RETRIES = 2;
const RETRY_BASE_DELAY_MS = 400;

function isIdempotentReadMethod(method?: string): boolean {
  const normalized = (method ?? "GET").toUpperCase();
  return normalized === "GET" || normalized === "HEAD";
}

function resolveRetryCount(retries: number | undefined, idempotent: boolean): number {
  if (retries === undefined) return idempotent ? DEFAULT_GET_RETRIES : 0;
  return Number.isFinite(retries) ? Math.min(5, Math.max(0, Math.floor(retries))) : 0;
}

interface ErrorPayload {
  detail?: string;
  message?: string;
  error?: string;
}

function requestHeaders(headers: HeadersInit = {}): HeadersInit {
  const token = window.localStorage.getItem(ACCESS_TOKEN_KEY);
  return {
    ...headers,
    ...(token ? { "X-App-Token": token } : {}),
  };
}

const HTML_ERROR_MARKER_RE =
  /^\s*(?:<!doctype\s+html\b|<html\b|<head\b|<body\b|<title\b|<!--[\s\S]*?<html\b)/i;
const HTML_CLOSING_TAG_RE = /<\/(?:html|body|title|head)>/i;

function isHtmlErrorPayload(text: string): boolean {
  return HTML_ERROR_MARKER_RE.test(text) || HTML_CLOSING_TAG_RE.test(text);
}

function describeHtmlError(status: number): string {
  if (status === 502) {
    return "服务网关暂时不可用（502），后端可能正在重启或更新，请稍后重试。";
  }
  if (status === 503) {
    return "服务暂时繁忙或正在启动（503），请稍后重试。";
  }
  if (status === 504) {
    return "服务响应超时（504），请稍后重试。";
  }
  if (status >= 520 && status <= 523) {
    return `无法连接到源站服务（${status}），服务可能正在重启，请稍后重试。`;
  }
  if (status === 524) {
    return "源站响应超时（524），请稍后重试。";
  }
  if (status === 403) {
    return "访问被安全网关拦截（403），请刷新页面后重试。";
  }
  if (status === 429) {
    return "请求过于频繁（429），请稍后重试。";
  }
  if (status >= 500) {
    return `服务暂时不可用（${status}），请稍后重试。`;
  }
  return `请求失败 (${status})`;
}

function describeApiError(payload: unknown, status: number): string {
  if (payload == null || payload === "") return `请求失败 (${status})`;
  if (typeof payload === "string") {
    // 反代 / Cloudflare 返回整页 HTML 错误页（如 502 Bad Gateway / 524 Timeout）时，
    // 绝不把原始 <!DOCTYPE html> 标签泄漏到界面提示中，统一翻译为可读中文提示。
    if (isHtmlErrorPayload(payload)) {
      return describeHtmlError(status);
    }
    const trimmed = payload.length > 200 ? `${payload.slice(0, 200)}…` : payload;
    return trimmed;
  }
  if (typeof payload === "object") {
    const obj = payload as ErrorPayload;
    if (typeof obj.detail === "string" && obj.detail) return obj.detail;
    // FastAPI HTTPException 默认 {detail: ...}，但也可能嵌套其他字段。
    const fallback = obj.message || obj.error;
    if (typeof fallback === "string" && fallback) return fallback;
    try {
      return JSON.stringify(payload);
    } catch {
      return `请求失败 (${status})`;
    }
  }
  return String(payload);
}

// 自定义错误类保留 HTTP status，让上层能区分 404（会话失效）等场景，
// 而不是去解析 error.message 字符串。retryAfter 来自 429 响应的
// Retry-After 头，供「快速起草」展示需要等待的秒数。
class ApiError extends Error {
  status: number;
  retryAfter?: number;
  constructor(message: string, status: number, retryAfter?: number) {
    super(message);
    this.name = "ApiError";
    this.status = status;
    if (retryAfter !== undefined) this.retryAfter = retryAfter;
  }
}

function sleepWithAbort(ms: number, signal?: AbortSignal): Promise<void> {
  if (signal?.aborted) {
    return Promise.reject(new DOMException("Aborted", "AbortError"));
  }
  return new Promise<void>((resolve, reject) => {
    const onAbort = () => {
      window.clearTimeout(timer);
      reject(new DOMException("Aborted", "AbortError"));
    };
    const timer = window.setTimeout(() => {
      signal?.removeEventListener("abort", onAbort);
      resolve();
    }, ms);
    signal?.addEventListener("abort", onAbort, { once: true });
  });
}

// 统一带超时 + 自动重试的底层 fetch 封装：
// 1. 无论是否传入外部 AbortSignal，每次尝试都绑定内部超时，且消费回调（text/json/blob）
//    在同一超时保护窗口内执行，避免服务端建连后半开挂起导致响应体永久 pending；
// 2. 幂等读请求（GET/HEAD）默认 timeoutMs=15s、retries=2，遇到连接中断、单次超时或
//    反代瞬时 502/503/504 时按指数退避在新连接上自愈；
// 3. 写请求默认 retries=0、timeoutMs=30s，且 HTTP 非 2xx 永不重试；用户主动 abort 永不重试。
async function fetchWithRetry(path: string, options?: ApiOptions): Promise<Response>;
async function fetchWithRetry<T>(
  path: string,
  options: ApiOptions,
  consume: (response: Response) => Promise<T>,
): Promise<T>;
async function fetchWithRetry<T = Response>(
  path: string,
  options: ApiOptions = {},
  consume?: (response: Response) => Promise<T>,
): Promise<T> {
  const idempotent = isIdempotentReadMethod(options.method);
  const {
    timeoutMs = idempotent ? DEFAULT_GET_TIMEOUT_MS : DEFAULT_MUTATION_TIMEOUT_MS,
    signal: providedSignal,
    retries,
    ...fetchOptions
  } = options;
  const maxAttempts = resolveRetryCount(retries, idempotent) + 1;
  for (let attempt = 1; attempt <= maxAttempts; attempt++) {
    try {
      return await runFetchAttempt<T>(
        path,
        timeoutMs,
        providedSignal,
        fetchOptions,
        async (response) => {
          if (
            idempotent &&
            TRANSIENT_GATEWAY_STATUSES.has(response.status) &&
            attempt < maxAttempts
          ) {
            try {
              await response.body?.cancel?.();
            } catch {
              // 释放响应体失败不影响重试
            }
            throw new ApiError(`请求失败 (${response.status})`, response.status);
          }
          if (consume) return await consume(response);
          return response as unknown as T;
        },
      );
    } catch (err) {
      const error = err as Error;
      // 用户主动取消：绝不重试（否则会制造"取消后又冒出来"的幽灵请求）
      if (providedSignal?.aborted) throw error;
      // 仅幂等读请求的瞬时网关错误（502/503/504）可自愈；其余 4xx/5xx 立即抛给上层
      const retryableGateway =
        idempotent && err instanceof ApiError && TRANSIENT_GATEWAY_STATUSES.has(err.status);
      if (err instanceof ApiError && !retryableGateway) throw error;
      const transient =
        retryableGateway || err instanceof TypeError || error.name === "TimeoutError";
      if (!transient || attempt >= maxAttempts) {
        throw error;
      }
      // 指数退避：400ms / 800ms / 1600ms …；退避期间支持 AbortSignal 立即中断，避免取消后幽灵重试
      await sleepWithAbort(RETRY_BASE_DELAY_MS * 2 ** (attempt - 1), providedSignal);
    }
  }
  // 理论不可达：循环最后一轮要么 return 要么 throw
  throw new Error("请求失败");
}

async function api<T = unknown>(path: string, options: ApiOptions = {}): Promise<T> {
  try {
    return await fetchWithRetry<T>(path, options, async (response) => {
      const contentType = response.headers.get("content-type") || "";
      let payload: unknown;
      if (contentType.includes("application/json")) {
        if (response.ok) {
          payload = await response.json();
        } else {
          // 先克隆一份以防代理带着 application/json 头却返回了 HTML 错误页：
          // 正常 JSON 走 response.json()，非法 JSON 再从 clone 读取文本交由 describeApiError 翻译。
          const clone = typeof response.clone === "function" ? response.clone() : null;
          try {
            payload = await response.json();
          } catch {
            payload = clone ? await clone.text() : "";
          }
        }
      } else {
        payload = await response.text();
      }
      if (!response.ok) {
        const retryAfter = Number(response.headers.get("retry-after"));
        throw new ApiError(
          describeApiError(payload, response.status),
          response.status,
          Number.isFinite(retryAfter) && retryAfter > 0 ? retryAfter : undefined,
        );
      }
      return payload as T;
    });
  } catch (err) {
    const error = err as Error;
    if (error.name === "TimeoutError") {
      throw new Error("连接服务超时，请检查网络后重试。");
    }
    throw error;
  }
}

// 单次请求尝试。重试语义由外层 fetchWithRetry() 负责，这里保持"只尝试一次"的原子行为。
async function runFetchAttempt<T>(
  path: string,
  timeoutMs: number,
  providedSignal: AbortSignal | undefined,
  fetchOptions: RequestInit,
  consume: (response: Response) => Promise<T>,
): Promise<T> {
  // 无论调用方是否传入取消信号，都保留内部超时：轮询请求带着用户信号调用时，
  // 若服务端半开连接（进程被冻住/网络黑洞），没有超时就会永久 pending，
  // 前端会一直停在"检查中"。外部中止通过 forwardAbort 转接到内部 controller，
  // 靠 timedOut 标记区分"超时"与"用户主动取消"。
  const controller = new AbortController();
  let timedOut = false;
  const timeout = window.setTimeout(() => {
    timedOut = true;
    controller.abort();
  }, timeoutMs);
  const forwardAbort = () => controller.abort();
  if (providedSignal) {
    if (providedSignal.aborted) controller.abort();
    else providedSignal.addEventListener("abort", forwardAbort, { once: true });
  }
  try {
    const response = await fetch(`${API_URL}${path}`, {
      ...fetchOptions,
      headers: requestHeaders(fetchOptions.headers as HeadersInit | undefined),
      signal: controller.signal,
    });
    return await consume(response);
  } catch (err) {
    const error = err as Error;
    if (error.name === "AbortError") {
      // 用户取消优先于超时：即使两者几乎同时发生，也保持 AbortError 语义，
      // 让上层把它当成"主动停止"而不是网络故障。
      if (providedSignal?.aborted) throw error;
      // 内部超时取消：给通用超时提示，不硬编码部署平台名称。
      // name 标成 TimeoutError 供外层重试判断，提示文案由外层最终失败时统一给出。
      if (timedOut) {
        const timeoutErr = new Error("连接服务超时，请检查网络后重试。");
        timeoutErr.name = "TimeoutError";
        throw timeoutErr;
      }
      throw error;
    }
    throw error;
  } finally {
    window.clearTimeout(timeout);
    // 必须移除监听，避免长生命周期 signal 上堆积回调（每次请求一个闭包）。
    providedSignal?.removeEventListener("abort", forwardAbort);
  }
}

// 带进度回调的文件上传：fetch 不支持上传进度，改用 XHR 的 upload.onprogress。
// 行为与 api() 对齐：自动带 X-App-Token、非 2xx 抛 ApiError（复用 describeApiError）、
// 支持 AbortSignal 取消（抛标准 AbortError，调用方可用 error.name 判断）、支持超时兜底。
// 不设 Content-Type，由浏览器为 FormData 自动生成 multipart boundary。
interface UploadOptions {
  onProgress?: (percent: number) => void;
  signal?: AbortSignal;
  timeoutMs?: number;
}

const DEFAULT_UPLOAD_TIMEOUT_MS = 120_000;

function uploadWithProgress<T = unknown>(path: string, form: FormData, options: UploadOptions = {}): Promise<T> {
  const { onProgress, signal, timeoutMs = DEFAULT_UPLOAD_TIMEOUT_MS } = options;
  return new Promise<T>((resolve, reject) => {
    // 已取消的请求不需要（也不应该）创建 XHR：浏览器会立刻触发一次 abort，
    // 白白占用连接池槽位。
    if (signal?.aborted) {
      reject(new DOMException("Aborted", "AbortError"));
      return;
    }
    const xhr = new XMLHttpRequest();
    xhr.open("POST", `${API_URL}${path}`);
    xhr.timeout = timeoutMs;
    const headers = requestHeaders();
    for (const [key, value] of Object.entries(headers)) xhr.setRequestHeader(key, value);
    const onAbort = () => xhr.abort();
    if (signal) signal.addEventListener("abort", onAbort, { once: true });
    xhr.upload.onprogress = (event) => {
      if (event.lengthComputable && onProgress) {
        onProgress(Math.round((event.loaded / event.total) * 100));
      }
    };
    xhr.onload = () => {
      if (signal) signal.removeEventListener("abort", onAbort);
      let payload: unknown = xhr.responseText;
      const contentType = xhr.getResponseHeader("content-type") || "";
      if (contentType.includes("application/json")) {
        try { payload = JSON.parse(xhr.responseText); } catch { /* 保留原始文本 */ }
      }
      if (xhr.status >= 200 && xhr.status < 300) {
        resolve(payload as T);
      } else {
        reject(new ApiError(describeApiError(payload, xhr.status), xhr.status));
      }
    };
    xhr.onerror = () => {
      if (signal) signal.removeEventListener("abort", onAbort);
      reject(new TypeError("网络错误，上传失败，请检查连接后重试。"));
    };
    xhr.ontimeout = () => {
      if (signal) signal.removeEventListener("abort", onAbort);
      reject(new Error("文件上传超时，请检查网络连接或拆分文件后重试。"));
    };
    xhr.onabort = () => {
      if (signal) signal.removeEventListener("abort", onAbort);
      reject(new DOMException("Aborted", "AbortError"));
    };
    xhr.send(form);
  });
}

// 退出登录 / 切换令牌：通知后端清除鉴权 Cookie（若启用），并移除本地令牌。
// 无论后端请求是否成功都确保清理客户端令牌，避免网络异常阻塞用户切换身份。
async function logout(): Promise<void> {
  try {
    await api("/api/auth/logout", { method: "POST", timeoutMs: 8000 });
  } catch {
    // 后端不可达或旧版无此接口时仍完成客户端退出
  } finally {
    try {
      window.localStorage.removeItem(ACCESS_TOKEN_KEY);
    } catch {
      // 隐私模式禁用存储时忽略
    }
  }
}

interface CleanupEmptyOptions {
  dryRun?: boolean;
  confirm?: boolean;
  keepSessionIds?: string[];
}

interface CleanupEmptyResult {
  dry_run?: boolean;
  moved?: number;
  trash_dir?: string | null;
  failed?: string[];
  kept_protected?: number;
  candidates?: { id: string; path: string; size: number }[];
  total_size_mb?: number;
  hint?: string;
}

// 清理空会话：将无对话与无结论的空壳会话移入后端回收站（可恢复）。
function cleanupEmptySessions(options: CleanupEmptyOptions = {}): Promise<CleanupEmptyResult> {
  const { dryRun = false, confirm = !dryRun, keepSessionIds = [] } = options;
  return api<CleanupEmptyResult>("/api/sessions/cleanup-empty", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      dry_run: dryRun,
      confirm,
      keep_session_ids: keepSessionIds,
    }),
  });
}

interface FetchJsonOptions {
  signal?: AbortSignal;
  retries?: number;
}

// 缩略图等轻量 JSON 拉取：带超时兜底、自动重试（网络抖动/超时/502-504）与
// 外部 AbortSignal 透传（切换会话/滚出视口时立即释放浏览器连接池槽位）。
async function fetchJsonWithTimeout<T = unknown>(
  path: string,
  timeoutMs = 12_000,
  options: FetchJsonOptions = {},
): Promise<T> {
  return fetchWithRetry<T>(
    path,
    {
      timeoutMs,
      signal: options.signal,
      retries: options.retries,
    },
    async (response) => {
      if (!response.ok) {
        const raw = typeof response.text === "function" ? await response.text() : "";
        throw new ApiError(describeApiError(raw, response.status), response.status);
      }
      return (await response.json()) as T;
    },
  );
}

export {
  api,
  fetchWithRetry,
  requestHeaders,
  describeApiError,
  ApiError,
  uploadWithProgress,
  fetchJsonWithTimeout,
  logout,
  cleanupEmptySessions,
  type ApiOptions,
  type FetchJsonOptions,
  type CleanupEmptyOptions,
  type CleanupEmptyResult,
};

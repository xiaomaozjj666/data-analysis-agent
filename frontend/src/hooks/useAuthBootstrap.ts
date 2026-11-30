import { useCallback, useEffect } from "react";
import { api } from "../utils/api";
import type { Settings } from "../types";

// /api/auth 返回的轻量结构（原 App.tsx 内的局部 interface，随 effect 一并迁入）。
interface AuthStatus {
  required?: boolean;
  authenticated?: boolean;
  role?: string | null;
}

interface UseAuthBootstrapDeps {
  setAuthRequired: (v: boolean) => void;
  setAuthenticated: (v: boolean) => void;
  setAuthReady: (v: boolean) => void;
  setAuthRole?: (v: string | null) => void;
  setSettings: (v: Settings) => void;
  setEffort: (v: string) => void;
  setThinking: (v: boolean) => void;
  setError: (v: string) => void;
  fetchHistory: () => void;
  authReady: boolean;
  authRequired: boolean;
  authenticated: boolean;
}

interface UseAuthBootstrapResult {
  refreshAuth: () => Promise<void>;
}

// 认证引导 hook：合并原 App.tsx 中两个 useEffect，并暴露 refreshAuth 供
// AccessGate 登录成功后平滑重拉鉴权与配置（替代整页 window.location.reload）。
function useAuthBootstrap(deps: UseAuthBootstrapDeps): UseAuthBootstrapResult {
  const {
    setAuthRequired, setAuthenticated, setAuthReady, setAuthRole,
    setSettings, setEffort, setThinking, setError,
    fetchHistory, authReady, authRequired, authenticated,
  } = deps;

  const refreshAuth = useCallback(() => {
    // 首屏探活缩短超时到 10s：默认 30s 会让后端不可用时
    // "正在连接…"卡太久，尽早落到 catch 展示连接错误。
    return api<AuthStatus>("/api/auth", { timeoutMs: 10000 })
      .then((status) => {
        setAuthRequired(!!status.required);
        setAuthenticated(!!status.authenticated);
        setAuthRole?.(typeof status.role === "string" && status.role ? status.role : null);
        if (!status.required || status.authenticated) return api<Settings>("/api/settings");
        return null;
      })
      .then((value) => {
        if (value) {
          setSettings(value);
          setEffort(value.reasoning_effort);
          setThinking(value.thinking_enabled);
        }
        setAuthReady(true);
      })
      .catch((err: Error) => {
        setAuthReady(true);
        setError(`后端连接失败：${err.message}`);
      });
  }, [
    setAuthRequired,
    setAuthenticated,
    setAuthRole,
    setSettings,
    setEffort,
    setThinking,
    setAuthReady,
    setError,
  ]);

  // 初次挂载：探测后端鉴权要求，按需拉取 settings。失败时仍标记 authReady
  // 让 UI 不至于永久卡在"正在连接…"，并展示连接错误。
  useEffect(() => {
    void refreshAuth();
    // 依赖与原 App.tsx 保持一致：setter 稳定，仅挂载执行一次。
  }, []);

  // 鉴权通过后立即拉取一次历史会话列表，让用户初次进入就能看到之前的会话。
  // 依赖与原 App.tsx 保持一致 [authReady, authRequired, authenticated]。
  useEffect(() => {
    if (authReady && (!authRequired || authenticated)) fetchHistory();
  }, [authReady, authRequired, authenticated]);

  return { refreshAuth };
}

export default useAuthBootstrap;

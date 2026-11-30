import React, { useState } from "react";
import { Eye, EyeOff, Moon, Sun } from "lucide-react";
import { api } from "../utils/api";
import { ACCESS_TOKEN_KEY, THEME_KEY } from "../constants";

interface AccessGateProps {
  onAuthenticated: () => void;
  theme?: "light" | "dark";
  onToggleTheme?: () => void;
}

interface AuthStatus {
  required?: boolean;
  authenticated?: boolean;
  [key: string]: unknown;
}

function readCurrentTheme(): "light" | "dark" {
  if (typeof document !== "undefined" && document.documentElement.dataset.theme === "dark") {
    return "dark";
  }
  return "light";
}

function AccessGate({ onAuthenticated, theme, onToggleTheme }: AccessGateProps) {
  const [token, setToken] = useState("");
  const [showToken, setShowToken] = useState(false);
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState("");
  const [localTheme, setLocalTheme] = useState<"light" | "dark">(readCurrentTheme);
  const effectiveTheme = theme ?? localTheme;

  function handleThemeToggle() {
    if (onToggleTheme) {
      onToggleTheme();
      return;
    }
    const next: "light" | "dark" = effectiveTheme === "dark" ? "light" : "dark";
    document.documentElement.dataset.theme = next;
    try {
      window.localStorage.setItem(THEME_KEY, next);
    } catch {
      /* ignore storage errors */
    }
    setLocalTheme(next);
  }

  async function submit(event: React.FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!token.trim()) return;
    setBusy(true);
    setMessage("");
    window.localStorage.setItem(ACCESS_TOKEN_KEY, token.trim());
    try {
      const status = await api<AuthStatus>("/api/auth");
      if (!status.authenticated) throw new Error("访问令牌无效。");
      onAuthenticated();
    } catch (error) {
      const err = error as Error;
      window.localStorage.removeItem(ACCESS_TOKEN_KEY);
      setMessage(err.message);
    } finally {
      setBusy(false);
    }
  }

  return (
    <main className="auth-gate">
      <button
        type="button"
        className="icon-button theme-toggle auth-theme-toggle"
        onClick={handleThemeToggle}
        title={effectiveTheme === "dark" ? "切换到亮色主题" : "切换到暗色主题"}
        aria-label={effectiveTheme === "dark" ? "切换到亮色主题" : "切换到暗色主题"}
      >
        {effectiveTheme === "dark" ? <Sun size={16} aria-hidden="true" /> : <Moon size={16} aria-hidden="true" />}
      </button>
      <form className="auth-card" onSubmit={submit}>
        <div className="auth-card-head">
          <span className="section-kicker">DATA DESK</span>
        </div>
        <h1>进入数据工作台</h1>
        <p>请输入部署管理员提供的访问令牌。</p>
        <label htmlFor="access-token-input" className="auth-field-label">
          访问令牌
        </label>
        <div className="auth-password-wrap">
          <input
            id="access-token-input"
            type={showToken ? "text" : "password"}
            autoComplete="current-password"
            spellCheck={false}
            value={token}
            onChange={(event) => setToken(event.target.value)}
            placeholder="应用访问令牌"
            autoFocus
          />
          <button
            type="button"
            className="auth-eye-btn"
            onClick={() => setShowToken((value) => !value)}
            title={showToken ? "隐藏访问令牌" : "显示访问令牌"}
            aria-label={showToken ? "隐藏访问令牌" : "显示访问令牌"}
            aria-pressed={showToken}
          >
            {showToken ? <EyeOff size={15} aria-hidden="true" /> : <Eye size={15} aria-hidden="true" />}
          </button>
        </div>
        <button className="primary" type="submit" disabled={busy || !token.trim()}>
          {busy ? "验证中" : "进入工作台"}
        </button>
        {message && <small className="auth-error" role="alert">{message}</small>}
      </form>
    </main>
  );
}

interface MetricProps {
  label: string;
  value: React.ReactNode;
  unit?: string;
}

function Metric({ label, value, unit }: MetricProps) {
  return (
    <div className="metric">
      <span>{label}</span>
      <strong>{value}<small>{unit}</small></strong>
    </div>
  );
}

export { AccessGate, Metric };

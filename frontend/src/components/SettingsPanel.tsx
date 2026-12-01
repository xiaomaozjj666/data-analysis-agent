import { useEffect, useRef, useState } from "react";
import { Check, Eye, EyeOff, KeyRound, LoaderCircle, LogOut, Settings2, Trash2, X } from "lucide-react";
import { createPortal } from "react-dom";
import { useI18n } from "../i18n";
import { useAppStore } from "../store/useAppStore";
import type { Locale } from "../store/useUIStore";
import { api } from "../utils/api";
import type { Settings } from "../types";

export interface SettingsPanelProps {
  authEnabled?: boolean;
  authRole?: string | null;
  onLogout?: () => void;
}

// 侧栏"分析引擎"区块：model-line 状态按钮 + 设置面板（API Key / 思考模式 /
// 推理强度 / 连接测试 / 清除密钥 / 保存）+ 可选退出登录入口。
function SettingsPanel({ authEnabled, authRole, onLogout }: SettingsPanelProps) {
  const { locale, t, setLocale } = useI18n();
  const isEn = locale === "en-US";
  const {
    settings, apiKey, effort, thinking,
    setSettings, setApiKey, setEffort, setThinking,
    showKey, keyOpen,
    setShowKey, setKeyOpen,
    savingSettings, setSavingSettings,
    setError,
  } = useAppStore();

  const [testingKey, setTestingKey] = useState(false);
  const [clearingKey, setClearingKey] = useState(false);
  const [testResult, setTestResult] = useState<{ ok: boolean; message: string } | null>(null);
  const testRequest = useRef<AbortController | null>(null);
  const dialogRef = useRef<HTMLDialogElement>(null);

  useEffect(() => {
    const dialog = dialogRef.current;
    if (!keyOpen || !dialog) return;
    dialog.showModal();
    return () => dialog.close();
  }, [keyOpen]);

  useEffect(() => {
    if (!keyOpen) return;
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key !== "Escape") return;
      event.preventDefault();
      closeSettings();
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [keyOpen]);

  function resetConnectionTest() {
    testRequest.current?.abort();
    testRequest.current = null;
    setTestingKey(false);
    setTestResult(null);
  }

  function closeSettings() {
    resetConnectionTest();
    dialogRef.current?.close();
    setKeyOpen(false);
    setApiKey("");
    setShowKey(false);
  }

  async function testConnection() {
    const request = new AbortController();
    testRequest.current = request;
    setTestingKey(true);
    setTestResult(null);
    const timeout = window.setTimeout(() => {
      if (testRequest.current !== request) return;
      request.abort();
      setTestResult({
        ok: false,
        message: isEn ? "Connection test timed out. Please try again." : "测试连接超时，请重试。",
      });
    }, 10000);
    try {
      const response = await api<{ message: string }>("/api/settings/test", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ api_key: apiKey.trim() || undefined }),
        signal: request.signal,
      });
      if (!request.signal.aborted) setTestResult({ ok: true, message: response.message });
    } catch (err) {
      if (!request.signal.aborted) {
        setTestResult({
          ok: false,
          message: err instanceof Error ? err.message : isEn ? "Connection failed" : "连接失败",
        });
      }
    } finally {
      window.clearTimeout(timeout);
      if (testRequest.current === request) {
        testRequest.current = null;
        setTestingKey(false);
      }
    }
  }

  async function clearSavedKey() {
    if (clearingKey || savingSettings || testingKey) return;
    setError("");
    setClearingKey(true);
    resetConnectionTest();
    try {
      const payload = await api<Settings>("/api/settings/key", { method: "DELETE" });
      setSettings(payload);
      setApiKey("");
      setTestResult({
        ok: true,
        message: isEn ? "Saved API key cleared." : "已清除已保存的 API Key。",
      });
    } catch (err) {
      const error = err as Error;
      setTestResult({
        ok: false,
        message: error.message || (isEn ? "Failed to clear key" : "清除密钥失败"),
      });
    } finally {
      setClearingKey(false);
    }
  }

  async function saveSettings() {
    if (savingSettings || testingKey || clearingKey) return;
    setError("");
    setSavingSettings(true);
    try {
      const payload = await api<Settings>("/api/settings", {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          api_key: apiKey.trim() || undefined,
          thinking_enabled: thinking,
          reasoning_effort: effort,
          persist_key: true,
        }),
      });
      setSettings(payload);
      closeSettings();
      if (payload.warning) setError(payload.warning);
    } catch (err) {
      const error = err as Error;
      setError(error.message);
    } finally {
      setSavingSettings(false);
    }
  }

  const roleLabel =
    authRole === "admin"
      ? isEn
        ? "Admin"
        : "管理员"
      : authRole === "viewer"
        ? isEn
          ? "Read-only"
          : "只读"
        : null;

  return (
    <div className="provider-block">
      <span className="sidebar-label">{t("nav.analysisEngine")}</span>
      <button
        type="button"
        className="model-line"
        aria-haspopup="dialog"
        aria-expanded={keyOpen}
        onClick={() => setKeyOpen(true)}
      >
        <span>
          <i className={settings?.configured ? "online" : ""} />
          <span>
            <strong>{settings?.model || "deepseek-flash"}</strong>
            <small>{settings?.configured ? t("nav.configured") : t("nav.waitingConfig")}</small>
          </span>
        </span>
        <Settings2 size={15} />
      </button>
      {authEnabled && onLogout && (
        <button
          type="button"
          className="sidebar-logout"
          onClick={onLogout}
          title={isEn ? "Sign out or switch access token" : "退出登录或切换访问令牌"}
        >
          <span>
            <LogOut size={13} aria-hidden="true" />
            <span>{isEn ? "Sign out / Switch token" : "退出登录 / 切换令牌"}</span>
          </span>
          {roleLabel && <span className="sidebar-role-badge">{roleLabel}</span>}
        </button>
      )}
      {keyOpen && createPortal(
        <dialog
          ref={dialogRef}
          className="settings-dialog"
          aria-labelledby="model-settings-title"
          onCancel={(event) => { event.preventDefault(); closeSettings(); }}
          onClick={(event) => { if (event.target === event.currentTarget) closeSettings(); }}
        >
          <form className="settings-form" autoComplete="off" onSubmit={(event) => { event.preventDefault(); void saveSettings(); }}>
            <div className="settings-title">
              <h2 id="model-settings-title">{t("settings.title")}</h2>
              <button type="button" title={t("settings.closeHint")} aria-label={t("settings.close")} onClick={closeSettings}><X size={15} /></button>
            </div>
            <label htmlFor="model-api-key">API Key</label>
            <div className="secret-input">
              <KeyRound size={14} />
              <input
                id="model-api-key"
                type={showKey ? "text" : "password"}
                autoComplete="new-password"
                spellCheck={false}
                value={apiKey}
                onChange={(event) => { resetConnectionTest(); setApiKey(event.target.value); }}
                placeholder={
                  settings?.configured
                    ? isEn
                      ? "Leave blank to keep current key"
                      : "留空以使用当前密钥"
                    : isEn
                      ? "Enter DeepSeek API Key"
                      : "输入 DeepSeek Key"
                }
              />
              <button
                type="button"
                title={showKey ? (isEn ? "Hide key" : "隐藏 Key") : (isEn ? "Show key" : "显示 Key")}
                aria-label={showKey ? (isEn ? "Hide key" : "隐藏 Key") : (isEn ? "Show key" : "显示 Key")}
                onClick={() => setShowKey((value) => !value)}
              >
                {showKey ? <EyeOff size={14} /> : <Eye size={14} />}
              </button>
            </div>
            <label className="toggle-row">
              <span>{isEn ? "Thinking mode" : "思考模式"}</span>
              <input type="checkbox" checked={thinking} onChange={(event) => setThinking(event.target.checked)} />
            </label>
            <label>{isEn ? "Reasoning effort" : "推理强度"}</label>
            <div className="segment">
              {[
                { value: "high", label: isEn ? "Standard" : "标准", hint: isEn ? "Standard speed, good for most analyses" : "标准推理速度，适合大多数场景" },
                { value: "max", label: isEn ? "Deep" : "深度", hint: isEn ? "Deepest reasoning, higher quality but slower" : "最深推理，效果更好但更慢" },
              ].map(({ value, label, hint }) => (
                <button
                  type="button"
                  key={value}
                  title={hint}
                  className={effort === value ? "selected" : ""}
                  onClick={() => setEffort(value)}
                >
                  {label}
                </button>
              ))}
            </div>
            {/* 界面语言：零依赖 i18n，选择后立即生效并写入 localStorage */}
            <label htmlFor="ui-language">{t("settings.language")}</label>
            <select
              id="ui-language"
              className="language-select"
              value={locale}
              onChange={(event) => setLocale(event.target.value as Locale)}
            >
              <option value="zh-CN">{t("settings.zh")}</option>
              <option value="en-US">{t("settings.en")}</option>
            </select>
            {/* 连接测试 / 清除密钥结果 */}
            {testResult && (
              <div className={`test-result ${testResult.ok ? "ok" : "fail"}`} role="status">
                {testResult.ok ? "✓ " : "✗ "}{testResult.message}
              </div>
            )}
            {/* 操作区：清除密钥（已配置时）+ 测试连接 + 保存设置 */}
            <div className="settings-actions">
              {settings?.configured && (
                <button
                  type="button"
                  className="settings-clear-btn"
                  onClick={() => void clearSavedKey()}
                  disabled={clearingKey || savingSettings || testingKey}
                  title={isEn ? "Clear saved API key" : "清除已保存的 API Key"}
                >
                  {clearingKey ? (
                    isEn ? "Clearing…" : "清除中…"
                  ) : (
                    <>
                      <Trash2 size={13} aria-hidden="true" style={{ verticalAlign: "-2px", marginRight: 4 }} />
                      {isEn ? "Clear key" : "清除密钥"}
                    </>
                  )}
                </button>
              )}
              <button
                type="button"
                className="test-button"
                onClick={testConnection}
                disabled={testingKey || savingSettings || clearingKey || (!apiKey.trim() && !settings?.configured)}
              >
                {testingKey ? (isEn ? "Testing…" : "测试中…") : (isEn ? "Test connection" : "测试连接")}
              </button>
              <button type="submit" className="save-button" disabled={savingSettings || testingKey || clearingKey}>
                {savingSettings ? (
                  <><LoaderCircle size={14} className="spin" />{isEn ? "Saving…" : "保存中…"}</>
                ) : (
                  <><Check size={14} />{isEn ? "Save settings" : "保存设置"}</>
                )}
              </button>
            </div>
          </form>
        </dialog>,
        document.body,
      )}
    </div>
  );
}

export default SettingsPanel;

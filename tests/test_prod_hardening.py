"""生产加固回归测试：认证 Cookie / 预览沙箱 / 流式回调 / S3 完整归档 / 并发安全与性能优化。"""

from __future__ import annotations

import shutil
import threading
import time
import unicodedata
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient
from langchain_deepseek import ChatDeepSeek
from langchain_openai import ChatOpenAI

from data_agent import api
from data_agent.agent import AnalysisCancelled, DataAnalysisAgent, create_chat_model
from data_agent.config import AgentSettings
from data_agent.nodes.finalize import finalize
from data_agent.registry import SessionRegistry
from data_agent.storage import LocalSessionStorage, S3SessionStorage
from data_agent.workspace import (
    ECHARTS_BUNDLE_NAME,
    ECHARTS_CDN_URL,
    ECHARTS_GL_BUNDLE_NAME,
    DataWorkspace,
    shared_bundle_path,
    warm_bundles,
)


def _isolate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    runs_dir = tmp_path / "runs"
    runs_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.delenv("APP_ACCESS_TOKEN", raising=False)
    monkeypatch.delenv("APP_VIEWER_TOKEN", raising=False)
    monkeypatch.setattr(api.bootstrap_settings, "runs_dir", runs_dir)
    monkeypatch.setattr(api, "registry", SessionRegistry(runs_dir, 10, 24))
    api.request_buckets.clear()
    return runs_dir


def test_preview_framing_cookie_auth_logout_and_docs_gating(tmp_path, monkeypatch):
    """启用令牌后：/preview 支持同源 Cookie 鉴权、返回 SAMEORIGIN + frame-ancestors 'self'、
    /docs 受保护、/api/auth/logout 可清除 Cookie 供切换角色。"""
    _isolate(tmp_path, monkeypatch)
    monkeypatch.setenv("APP_ACCESS_TOKEN", "admin-secret")
    monkeypatch.setenv("APP_VIEWER_TOKEN", "viewer-secret")
    client = TestClient(api.app)

    # 未认证访问 /docs、/redoc、/openapi.json 必须返回 401
    for docs_path in ("/docs", "/redoc", "/openapi.json"):
        assert client.get(docs_path).status_code == 401

    # 用管理员头登录 /api/auth：返回 role=admin 并下发 HttpOnly Cookie
    auth = client.get("/api/auth", headers={"X-App-Token": "admin-secret"})
    assert auth.status_code == 200
    assert auth.json() == {"required": True, "authenticated": True, "role": "admin"}
    assert "data_agent_auth=" in auth.headers.get("set-cookie", "")

    # 仅凭同源 Cookie（无 X-App-Token 头）可访问 /docs 与 /openapi.json
    assert client.get("/openapi.json").status_code == 200
    assert client.get("/docs").status_code == 200

    # 创建演示会话并获取预分析 HTML 图表预览
    created = client.post("/api/sessions/sample?kind=regional_policy")
    assert created.status_code == 201
    preview_url = next(a["preview_url"] for a in created.json()["artifacts"] if a.get("preview_url"))

    # 仅凭同源 Cookie（模拟 <iframe src="/api/.../preview"> / 新标签打开）返回 200 + SAMEORIGIN
    cold = client.get(preview_url, headers={"Accept-Encoding": "gzip"})
    assert cold.status_code == 200
    assert cold.headers["x-frame-options"] == "SAMEORIGIN"
    assert "frame-ancestors 'self'" in cold.headers["content-security-policy"]
    assert cold.headers.get("content-encoding") == "gzip"
    assert "Accept-Encoding" in cold.headers.get("vary", "")
    assert "Plotly" in cold.text

    # 热缓存命中（gzip 与 非 gzip 均可正常响应）+ 304 携带 SAMEORIGIN
    warm_gz = client.get(preview_url, headers={"Accept-Encoding": "gzip"})
    assert warm_gz.status_code == 200
    assert warm_gz.headers.get("content-encoding") == "gzip"
    assert warm_gz.text == cold.text

    warm_plain = client.get(preview_url, headers={"Accept-Encoding": "identity"})
    assert warm_plain.status_code == 200
    assert warm_plain.headers.get("content-encoding") is None
    assert warm_plain.text == cold.text

    etag = cold.headers["etag"]
    not_modified = client.get(preview_url, headers={"If-None-Match": etag})
    assert not_modified.status_code == 304
    assert not_modified.headers["x-frame-options"] == "SAMEORIGIN"

    # 显式传入错误请求头时绝不回退到已有 Cookie
    assert client.get(preview_url, headers={"X-App-Token": "wrong-token"}).status_code == 401

    # 切换到 viewer 令牌后：Cookie 鉴权 GET 允许、POST 写操作 403，但 logout 允许并清 Cookie
    viewer_auth = client.get("/api/auth", headers={"X-App-Token": "viewer-secret"})
    assert viewer_auth.json() == {"required": True, "authenticated": True, "role": "viewer"}
    assert client.get(preview_url).status_code == 200
    assert client.post("/api/sessions/sample").status_code == 403

    logout = client.post("/api/auth/logout")
    assert logout.status_code == 200
    assert logout.json() == {"ok": True}
    # 退出后 Cookie 已清空，再次无头访问 /preview 返回 401
    assert client.get(preview_url).status_code == 401
    # 带无效 Cookie 调用 /api/auth 应清除脏 Cookie 并返回 authenticated=False
    client.cookies.set("data_agent_auth", "stale-invalid-cookie")
    stale = client.get("/api/auth")
    assert stale.json() == {"required": True, "authenticated": False, "role": None}


def test_cors_outermost_on_error_responses_patch_preflight_and_hsts(tmp_path, monkeypatch):
    """CORSMiddleware 位于最外层：401/403/429 均带 CORS 头、允许 PATCH、HTTPS 下发 HSTS 与 Secure Cookie。"""
    _isolate(tmp_path, monkeypatch)
    monkeypatch.setenv("APP_ACCESS_TOKEN", "admin-token")
    monkeypatch.setenv("APP_VIEWER_TOKEN", "viewer-token")
    origin = "http://127.0.0.1:5173"
    client = TestClient(api.app)

    # 401 响应带 CORS 头
    unauth = client.get("/api/settings", headers={"Origin": origin})
    assert unauth.status_code == 401
    assert unauth.headers.get("access-control-allow-origin") == origin

    # 403 响应带 CORS 头
    denied = client.post(
        "/api/sessions/x/cancel",
        headers={"Origin": origin, "X-App-Token": "viewer-token"},
    )
    assert denied.status_code == 403
    assert denied.headers.get("access-control-allow-origin") == origin

    # 429 响应带 CORS 头
    monkeypatch.setattr(api.bootstrap_settings, "health_rate_limit_per_minute", 1)
    assert client.get("/api/health", headers={"Origin": origin}).status_code == 200
    limited = client.get("/api/health", headers={"Origin": origin})
    assert limited.status_code == 429
    assert limited.headers.get("access-control-allow-origin") == origin

    # OPTIONS 预检允许 PATCH
    preflight = client.options(
        "/api/sessions/demo",
        headers={
            "Origin": origin,
            "Access-Control-Request-Method": "PATCH",
        },
    )
    assert preflight.status_code == 200
    assert "PATCH" in preflight.headers.get("access-control-allow-methods", "")

    # HTTPS 请求附带 HSTS 且 Cookie 带 Secure 标志
    https_client = TestClient(api.app, base_url="https://testserver")
    monkeypatch.setattr(api.bootstrap_settings, "health_rate_limit_per_minute", 60)
    resp = https_client.get("/api/auth", headers={"X-App-Token": "admin-token"})
    assert resp.status_code == 200
    assert "max-age=" in resp.headers.get("strict-transport-security", "")
    set_cookies = resp.headers.get_list("set-cookie")
    assert any("data_agent_auth=" in c and "Secure" in c for c in set_cookies)


def test_create_chat_model_enables_streaming_and_callbacks_fire(tmp_path):
    """create_chat_model 默认开启 streaming=True + stream_usage=True；
    finalize 与 chat 在真实 ChatDeepSeek 上能逐 token 触发回调并累计用量。"""
    ds_settings = AgentSettings(
        provider="deepseek",
        api_key="test-key",
        model="deepseek-flash",
        thinking_enabled=True,
        reasoning_effort="high",
    )
    ds_model = create_chat_model(ds_settings)
    assert isinstance(ds_model, ChatDeepSeek)
    assert ds_model.streaming is True
    assert ds_model.stream_usage is True
    assert ds_model._should_stream(async_api=False) is True
    assert ds_model._should_stream_usage() is True

    oa_settings = AgentSettings(
        provider="openai",
        api_key="test-key",
        model="gpt-4.1-mini",
        base_url=None,
    )
    oa_model = create_chat_model(oa_settings)
    assert isinstance(oa_model, ChatOpenAI)
    assert oa_model.streaming is True
    assert oa_model.stream_usage is True

    non_stream = create_chat_model(ds_settings, streaming=False)
    assert non_stream.streaming is False

    # 用伪造的 OpenAI SSE 流验证 finalize 即使遇到 streaming=False 模型也能触发回调
    class _FakeChunk:
        def __init__(self, data: dict) -> None:
            self._data = data

        def model_dump(self) -> dict:
            return self._data

    class _FakeStream:
        def __init__(self, items: list[_FakeChunk]) -> None:
            self._items = items

        def __enter__(self):
            return iter(self._items)

        def __exit__(self, *args):
            return False

    def _make_chunks():
        return [
            _FakeChunk(
                {
                    "id": "c1",
                    "choices": [
                        {
                            "index": 0,
                            "delta": {"role": "assistant", "reasoning_content": "先看趋势"},
                            "finish_reason": None,
                        }
                    ],
                }
            ),
            _FakeChunk(
                {
                    "id": "c1",
                    "choices": [
                        {
                            "index": 0,
                            "delta": {"content": "核心结论："},
                            "finish_reason": None,
                        }
                    ],
                }
            ),
            _FakeChunk(
                {
                    "id": "c1",
                    "choices": [
                        {
                            "index": 0,
                            "delta": {"content": "华东领先。"},
                            "finish_reason": "stop",
                        }
                    ],
                }
            ),
            _FakeChunk(
                {
                    "id": "c1",
                    "choices": [],
                    "usage": {"prompt_tokens": 12, "completion_tokens": 8, "total_tokens": 20},
                }
            ),
        ]

    mock_client = MagicMock()
    mock_client.create.side_effect = lambda **kwargs: _FakeStream(_make_chunks())
    # 1) 测试 create_chat_model 默认返回的 ChatDeepSeek(streaming=True) 在 finalize & chat 上均逐 token 回调
    object.__setattr__(ds_model, "client", mock_client)

    workspace = DataWorkspace(tmp_path / "runs", session_id="stream_test")
    csv_path = workspace.save_upload("sales.csv", b"region,sales\nEast,100\nWest,200\n")
    workspace.load(csv_path)

    events: list[tuple[str, dict]] = []
    agent = DataAnalysisAgent(
        workspace,
        settings=ds_settings,
        model=ds_model,
        event_callback=lambda kind, payload: events.append((kind, payload)),
    )
    out = finalize(
        agent,
        {
            "query": "总结销售额",
            "completed_steps": [{"id": "s1", "title": "汇总", "summary": "华东 100"}],
            "plan": [],
            "trace": [],
        },
    )
    assert "核心结论：华东领先。" in out["response"]
    assert out["reasoning"] == "先看趋势"
    assert ("thinking_chunk", {"chunk": "先看趋势"}) in events
    assert ("report_chunk", {"chunk": "核心结论："}) in events
    assert ("report_chunk", {"chunk": "华东领先。"}) in events
    assert out["usage"]["total_tokens"] == 20

    # 2) 测试 chat() 同样触发 chat_chunk + thinking_chunk + _last_usage
    events.clear()
    reply, _new_arts = agent.chat("追问华东")
    assert reply == "核心结论：华东领先。"
    assert ("chat_chunk", {"chunk": "核心结论："}) in events
    assert ("thinking_chunk", {"chunk": "先看趋势"}) in events
    assert agent._last_reasoning == "先看趋势"
    assert agent._last_usage is not None and agent._last_usage["total_tokens"] == 20

    # 3) 测试未显式传 streaming 的默认 ChatDeepSeek(streaming=False) 在 finalize 仍通过 stream=True 流式输出
    default_ds = ChatDeepSeek(model="deepseek-flash", api_key="test-key", stream_usage=True)
    object.__setattr__(default_ds, "client", mock_client)
    events.clear()
    agent2 = DataAnalysisAgent(
        workspace,
        settings=ds_settings,
        model=default_ds,
        event_callback=lambda kind, payload: events.append((kind, payload)),
    )
    out2 = finalize(
        agent2,
        {
            "query": "总结",
            "completed_steps": [{"id": "s1", "title": "汇总", "summary": "华东 100"}],
            "plan": [],
            "trace": [],
        },
    )
    assert ("report_chunk", {"chunk": "核心结论："}) in events
    assert out2["usage"]["total_tokens"] == 20


def test_s3_sync_second_sync_preserves_unchanged_files_and_skips_noop(tmp_path):
    """S3 同步回归：无变更跳过上传；有变更必须上传包含全部现存文件的完整 ZIP，绝不丢失 input/*.csv。"""
    remote_root = tmp_path / "remote"
    uploads: list[str] = []

    class _CountingS3Client:
        def upload_file(self, source: str, bucket: str, key: str) -> None:
            uploads.append(key)
            dest = remote_root / bucket / key
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, dest)

        def download_file(self, bucket: str, key: str, destination: str) -> None:
            Path(destination).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(remote_root / bucket / key, destination)

    storage = object.__new__(S3SessionStorage)
    storage.bucket = "bkt"
    storage.endpoint_url = "https://example.invalid"
    storage.prefix = "sessions"
    storage.client = _CountingS3Client()
    storage._mtimes = {}

    source = tmp_path / "runs" / "api_s3_full"
    (source / "input").mkdir(parents=True)
    (source / "input" / "sales.csv").write_text("region,sales\nEast,100\n", encoding="utf-8")
    (source / "session.json").write_text('{"title": null}', encoding="utf-8")

    # 第 1 次同步：上传完整归档
    storage.sync_session("api_s3_full", source)
    assert len(uploads) == 1

    # 第 2 次同步（无任何文件变化）：直接跳过上传
    storage.sync_session("api_s3_full", source)
    assert len(uploads) == 1

    # 仅修改 session.json（input/sales.csv 未变）：必须重新打包全部现存文件
    time.sleep(0.02)
    (source / "session.json").write_text('{"title": "已重命名"}', encoding="utf-8")
    storage.sync_session("api_s3_full", source)
    assert len(uploads) == 2

    archive_path = remote_root / "bkt" / "sessions" / "api_s3_full.zip"
    with zipfile.ZipFile(archive_path) as zf:
        names = set(zf.namelist())
    assert {"input/sales.csv", "session.json"}.issubset(names)

    # 删除本地目录后应能完整恢复 input/sales.csv 与最新 session.json
    shutil.rmtree(source)
    assert storage.restore_session("api_s3_full", source) is True
    assert (source / "input" / "sales.csv").is_file()
    assert "已重命名" in (source / "session.json").read_text(encoding="utf-8")


def test_registry_delete_clears_deleting_on_rmtree_failure_and_list_recent_epoch(
    tmp_path, monkeypatch
):
    """registry.delete 失败时必须清掉 _deleting；list_recent 内存与磁盘统一返回墙钟 epoch。"""
    runs = tmp_path / "runs"
    reg = SessionRegistry(runs, max_sessions=10, ttl_hours=24)
    ws = DataWorkspace(runs, session_id="api_del_fail")
    src = ws.save_upload("sales.csv", b"region,sales\nEast,100\n")
    ws.load(src)
    sid, _ = reg.create(ws)

    # list_recent 内存态 updated_at 应是 Unix epoch（不是 monotonic）
    recent = reg.list_recent(limit=10)
    assert len(recent) == 1
    assert recent[0]["in_memory"] is True
    assert recent[0]["updated_at"] > 1_700_000_000

    # rmtree 失败抛 500 后，_deleting 必须被清除，后续 get() 不应永久 404
    monkeypatch.setattr("data_agent.registry._robust_rmtree", lambda path: [str(path / "locked")])
    with pytest.raises(Exception) as exc_info:
        reg.delete(sid)
    assert getattr(exc_info.value, "status_code", None) == 500
    assert sid not in reg._deleting
    # 会话仍可恢复访问
    restored = reg.get(sid)
    assert restored.workspace.root.name == sid


def test_workspace_reuses_parent_shared_bundles_and_restores_3d_cleanly(tmp_path, monkeypatch):
    """不设置 DATA_AGENT_BUNDLE_CACHE_DIR 时，多个会话应共享 runs/_bundles/；
    restore_artifacts 应跳过 echarts-gl.min.js 且把 .echarts.json 归类为 chart_data。"""
    monkeypatch.delenv("DATA_AGENT_BUNDLE_CACHE_DIR", raising=False)
    runs = tmp_path / "runs"
    runs.mkdir(parents=True)

    payload = b"/*" + b"e" * 2048 + b"*/"
    downloads: list[str] = []

    class _Resp:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self) -> bytes:
            return payload

    def _urlopen(url, timeout=None):  # noqa: ANN001, ARG001
        downloads.append(url)
        return _Resp()

    with patch("urllib.request.urlopen", _urlopen):
        ready = warm_bundles(runs)
        assert ready[ECHARTS_BUNDLE_NAME] is True
        assert shared_bundle_path(runs, ECHARTS_BUNDLE_NAME).is_file()

        ws1 = DataWorkspace(runs, session_id="s1")
        ws2 = DataWorkspace(runs, session_id="s2")
        b1 = ws1.ensure_echarts_bundle()
        b2 = ws2.ensure_echarts_bundle()

    # 预热一次后，两个新会话零次额外下载，也不在会话目录内创建 _bundles
    assert downloads.count(ECHARTS_CDN_URL) == 1
    assert b1 is not None and b2 is not None
    assert not (ws1.root / "_bundles").exists()
    assert not (ws2.root / "_bundles").exists()

    # restore_artifacts 跳过 echarts-gl.min.js 并正确分类 .echarts.json
    (ws1.artifacts_dir / ECHARTS_GL_BUNDLE_NAME).write_bytes(payload)
    (ws1.artifacts_dir / "chart_3d.html").write_text("<html></html>", encoding="utf-8")
    (ws1.artifacts_dir / "chart_3d.echarts.json").write_text("{}", encoding="utf-8")
    ws1.restore_artifacts()
    by_name = {item["name"]: item["kind"] for item in ws1.artifacts}
    assert ECHARTS_GL_BUNDLE_NAME not in by_name
    assert by_name["chart_3d.html"] == "visualization"
    assert by_name["chart_3d.echarts.json"] == "chart_data"


def test_record_provenance_real_session_record_and_cancel_chat_stream(tmp_path, monkeypatch):
    """_record_provenance 在真实 SessionRecord 失败时不抛 AttributeError；
    POST /cancel 可取消进行中的 /chat/stream 且不破坏已完成的主分析状态。"""
    from data_agent import provenance
    from data_agent.routers.analysis import _record_provenance

    _isolate(tmp_path, monkeypatch)
    client = TestClient(api.app)
    created = client.post(
        "/api/sessions",
        files={"file": ("sales.csv", b"region,sales\nEast,100\nWest,200\n", "text/csv")},
    ).json()
    sid = created["id"]
    record = api.registry.get(sid)

    # 真实 SessionRecord 没有 session_id 属性，异常分支必须安全记录而不抛 AttributeError
    monkeypatch.setattr(
        provenance,
        "record_analysis",
        lambda *a, **k: (_ for _ in ()).throw(OSError("disk error")),
    )
    _record_provenance(
        record,
        SimpleNamespace(response="ok", trace=[], artifacts=[], usage=None),
        SimpleNamespace(provider="deepseek", model="deepseek-flash"),
        task="test",
    )

    # 模拟已完成主分析且正在运行 /chat/stream 的会话，POST /cancel 应触发 cancel_event
    monkeypatch.setattr(
        api,
        "_effective_settings",
        lambda: AgentSettings(provider="deepseek", api_key="test-key", runs_dir=tmp_path / "runs"),
    )
    record.set_finished("completed")
    chat_started = threading.Event()
    chat_cancelled = threading.Event()

    class _BlockingChatAgent:
        def __init__(self, workspace, settings, cancel_event=None, event_callback=None, **kw):
            self.cancel_event = cancel_event
            self._last_usage = None
            self._last_reasoning = ""

        def chat(self, query, history=None):
            chat_started.set()
            if self.cancel_event.wait(timeout=3.0):
                chat_cancelled.set()
                raise AnalysisCancelled("追问已取消。")
            return "timeout", []

    monkeypatch.setattr(api, "DataAnalysisAgent", _BlockingChatAgent)

    def _trigger_cancel() -> None:
        assert chat_started.wait(timeout=3.0)
        resp = client.post(f"/api/sessions/{sid}/cancel")
        assert resp.status_code == 200
        assert resp.json() == {"status": "cancelling"}

    canceller = threading.Thread(target=_trigger_cancel, daemon=True)
    canceller.start()
    with client.stream("POST", f"/api/sessions/{sid}/chat/stream", json={"task": "追问一下"}) as r:
        body = "".join(r.iter_text())
    canceller.join(timeout=3.0)
    assert chat_cancelled.is_set()
    assert "event: cancelled" in body
    # 主分析的 completed 状态不应被追问取消覆盖
    assert record.analysis_status == "completed"


def test_cleanup_empty_sessions_safety_and_remote_cleanup(tmp_path, monkeypatch):
    """cleanup-empty：移动失败不 pop 内存记录；移动成功清理远端存储；运行中会话不受影响。"""
    runs = _isolate(tmp_path, monkeypatch)
    deleted_remote: list[str] = []

    class _SpyStorage(LocalSessionStorage):
        def delete_session(self, session_id: str) -> None:
            deleted_remote.append(session_id)

    reg = SessionRegistry(runs, 10, 24, storage=_SpyStorage())
    monkeypatch.setattr(api, "registry", reg)
    client = TestClient(api.app)

    s1 = client.post(
        "/api/sessions", files={"file": ("a.csv", b"a,b\n1,2\n", "text/csv")}
    ).json()["id"]
    s2 = client.post(
        "/api/sessions", files={"file": ("b.csv", b"a,b\n3,4\n", "text/csv")}
    ).json()["id"]
    s3 = client.post(
        "/api/sessions", files={"file": ("c.csv", b"a,b\n5,6\n", "text/csv")}
    ).json()["id"]

    # s3 模拟持锁运行中（扫描之后、移动之前启动的 TOCTOU 也应被二次校验拦住）
    rec3 = reg.get(s3)
    rec3.run_lock.acquire()
    real_move = shutil.move

    def _flaky_move(src: str, dst: str) -> str:
        if Path(src).name == s2:
            raise OSError("locked file")
        return real_move(src, dst)

    monkeypatch.setattr("data_agent.routers.sessions.shutil.move", _flaky_move)
    try:
        resp = client.post(
            "/api/sessions/cleanup-empty",
            json={"dry_run": False, "confirm": True, "keep_session_ids": []},
        )
    finally:
        rec3.run_lock.release()

    assert resp.status_code == 200
    body = resp.json()
    assert body["moved"] == 1
    assert len(body["failed"]) == 1 and s2 in body["failed"][0]
    assert s1 not in reg._items
    assert s2 in reg._items  # 移动失败的会话必须保留在内存中
    assert s3 in reg._items  # 运行中的会话必须跳过
    assert deleted_remote == [s1]  # 只有成功移入回收站的会话清理远端


def test_health_checks_runs_dir_writability_and_download_injects_gl_fix(tmp_path, monkeypatch):
    """/api/health 探测 runs_dir 可写性；download_artifact 注入 gl-refresh-fix；
    edit_chart 同步远端存储；_preview_etag 使用纳秒级 mtime_ns。"""
    from data_agent.routers._artifacts.cache import _preview_etag

    _isolate(tmp_path, monkeypatch)
    client = TestClient(api.app)

    ok = client.get("/api/health")
    assert ok.status_code == 200
    assert ok.json()["status"] == "ok"
    assert ok.json()["runs_dir_writable"] is True

    monkeypatch.setattr("data_agent.routers.settings._is_runs_dir_writable", lambda _p: False)
    degraded = client.get("/api/health")
    assert degraded.status_code == 503
    assert degraded.json()["status"] == "degraded"
    assert degraded.json()["runs_dir_writable"] is False

    # 还原后测试 download_artifact 的 gl-refresh-fix 注入与 edit_chart 的 _sync_storage
    monkeypatch.undo()
    _isolate(tmp_path, monkeypatch)
    synced: list[str] = []
    monkeypatch.setattr(api.registry, "_sync_storage", lambda sid, _root: synced.append(sid))
    created = client.post("/api/sessions/sample?kind=regional_policy").json()
    sid = created["id"]
    chart = next(a for a in created["artifacts"] if a.get("engine") == "plotly")

    dl = client.get(chart["download_url"])
    assert dl.status_code == 200
    assert "/*gl-refresh-fix*/" in dl.text

    edit = client.put(
        f"/api/sessions/{sid}/artifacts/{chart['name']}/edit",
        json={"color": "#112233"},
    )
    assert edit.status_code == 200
    assert sid in synced

    # 纳秒 ETag 检查（同秒内改变 mtime_ns 也能立即失效）
    probe = tmp_path / "etag.html"
    probe.write_text("<html>1</html>", encoding="utf-8")
    e1 = _preview_etag(probe)
    st = probe.stat()
    import os

    os.utime(probe, ns=(st.st_atime_ns, st.st_mtime_ns + 500_000))
    e2 = _preview_etag(probe)
    assert e1 != e2


def test_lifespan_and_perf_fast_paths(tmp_path, monkeypatch):
    """FastAPI lifespan 触发预热；sales_audit._normalize_blank ASCII 快路径与 Unicode 参考一致；
    demo_insights._fast_bigdata_insights 覆盖边界分支。"""
    from data_agent.demo_insights import _fast_bigdata_insights
    from data_agent.sales_audit import _BLANK_CATEGORIES, _BLANK_GLYPHS, _normalize_blank

    # 验证 _normalize_blank 在全部 128 个 ASCII 字符 + 混合空格上与完整 Unicode 路径完全等价
    for code in range(128):
        ch = chr(code)
        expected = "".join(
            c
            for c in unicodedata.normalize("NFKC", ch)
            if c not in _BLANK_GLYPHS and unicodedata.category(c) not in _BLANK_CATEGORIES
        )
        assert _normalize_blank(ch) == expected
    assert _normalize_blank("ORD 001") == "ORD001"
    assert _normalize_blank("ORD-001") == "ORD-001"
    assert _normalize_blank("ORD\u200b001") == "ORD001"

    # 验证 _fast_bigdata_insights 各类分支（无 group、>5 group、极端值、坏 CSV、缺列）
    assert _fast_bigdata_insights("a,b\n1,2\n3,4\n5,6\n7,8\n9,10\n") is None
    assert _fast_bigdata_insights("x,y\n1,2\n") is None
    assert _fast_bigdata_insights("x,y\na,b\na,b\na,b\na,b\na,b\n") is None
    many_groups_csv = "x,y,group\n" + "\n".join(
        f"{i},{i * 2},G{i % 7}" for i in range(1, 20)
    ) + "\n99999,99999,G0\n"
    res = _fast_bigdata_insights(many_groups_csv)
    assert res is not None
    assert any(c["type"] == "donut" and "其余合并为其他" in c["subtitle"] for c in res["charts"])
    assert any(c["type"] == "scatter" and len(c["outliers"]) >= 1 for c in res["charts"])

    no_group_csv = "x,y\n" + "\n".join(f"{i},{i}" for i in range(10)) + "\n"
    res2 = _fast_bigdata_insights(no_group_csv)
    assert res2 is not None and res2["kpis"][1]["value"] == "1"

    # FastAPI lifespan 启动路径触发 _warm_chart_bundles
    _isolate(tmp_path, monkeypatch)
    warmed = threading.Event()
    monkeypatch.setattr(api, "_warm_chart_bundles", lambda: warmed.set())
    with TestClient(api.app) as client:
        assert client.get("/api/version").status_code == 200
    assert warmed.is_set()

"""FastAPI 应用工厂：装配中间件、错误处理器、路由与前端静态资源。

本模块从原单体 ``api.py`` 拆分而来，仅保留应用创建与装配逻辑：

- ``app``：FastAPI 实例，由 ``setup_middleware`` / ``register_error_handlers`` /
  ``include_router`` 装配中间件、错误处理器与各路由模块。
- 前端 SPA 静态资源挂载与 catch-all fallback 路由。
- 从拆分模块 re-export 全部共享单例与辅助函数，保持
  ``data_agent.api.<name>`` 访问路径不变，兼容测试的 ``monkeypatch.setattr(api, ...)``
  以及 ``from data_agent.api import SessionRegistry`` 等既有导入。

拆分目标：
- ``data_agent.registry``：``SessionRegistry`` / ``SessionRecord`` / 单例 /
  产物与会话载荷构造 / 请求模型 / 版本常量。
- ``data_agent.middleware``：CORS / GZip / 访问令牌 / 滑动窗口速率限制 / 安全头。
- ``data_agent.errors``：统一错误响应辅助。
- ``data_agent.routers.{sessions,analysis,artifacts,settings}``：按域拆分的路由。
"""

from __future__ import annotations

import asyncio  # noqa: F401 — 测试通过 data_agent.api.asyncio.wait_for 打补丁
import logging
import os
import threading
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, Response

# Agent 类需经 api.DataAnalysisAgent 访问，以便测试 monkeypatch 注入 FakeAgent。
from data_agent.agent import DataAnalysisAgent  # noqa: F401
from data_agent.errors import register_error_handlers
from data_agent.middleware import (
    MAX_RATE_LIMIT_BUCKETS,  # noqa: F401
    _check_access,  # noqa: F401
    _check_rate_limit,  # noqa: F401
    _client_identifier,  # noqa: F401
    _prune_rate_buckets_locked,  # noqa: F401
    request_buckets,  # noqa: F401
    request_buckets_lock,  # noqa: F401
    setup_middleware,
    trusted_proxy_hops,  # noqa: F401
)

# 共享单例、请求模型、辅助函数、版本常量 —— 由 registry 持有并在 import 时初始化。
# 所有 re-export 项标注 noqa: F401，避免被 ruff 误判为未使用导入而移除。
from data_agent.registry import (
    _SAMPLE_SALES_CSV,  # noqa: F401
    API_VERSION,  # noqa: F401
    API_VERSION_INT,  # noqa: F401
    MIN_CLIENT_VERSION,  # noqa: F401
    SSE_QUEUE_MAXSIZE,  # noqa: F401
    AnalyzeRequest,  # noqa: F401
    ChartEditRequest,  # noqa: F401
    SessionRecord,  # noqa: F401
    SessionRegistry,  # noqa: F401
    SettingsUpdate,  # noqa: F401
    _artifact_file,  # noqa: F401
    _artifact_payload,  # noqa: F401
    _effective_settings,  # noqa: F401
    _elapsed_seconds,  # noqa: F401
    _history,  # noqa: F401
    _result_payload,  # noqa: F401
    _save_runtime_api_key,  # noqa: F401
    analysis_slots,  # noqa: F401
    bootstrap_settings,  # noqa: F401
    registry,  # noqa: F401
    runtime_settings,  # noqa: F401
    runtime_settings_lock,  # noqa: F401
    session_storage,  # noqa: F401
)
from data_agent.routers import analysis, artifacts, provenance, sessions
from data_agent.routers import audit_bundle as audit_bundle_router
from data_agent.routers import audit_draft as audit_draft_router
from data_agent.routers import audit_ledger as audit_ledger_router
from data_agent.routers import audit_lineage as audit_lineage_router
from data_agent.routers import audit_policy as audit_policy_router
from data_agent.routers import audit_schema as audit_schema_router
from data_agent.routers import automation as automation_router
from data_agent.routers import settings as settings_router
from data_agent.routers import sql as sql_router

# 图表预览辅助需经 api._inline_echarts_bundle 访问（test_echarts_engine 直接调用）。
from data_agent.routers.artifacts import (
    _harden_preview_document,  # noqa: F401
    _inline_echarts_bundle,  # noqa: F401
    _inline_plotly_bundle,  # noqa: F401
)

# ---------------------------------------------------------------------------
# FastAPI 应用装配。
# ---------------------------------------------------------------------------
# LangSmith tracing 后台上报碰到免费额度限流时会刷 429 warning，
# 不影响任何分析功能，降为 ERROR 级别避免淹没业务日志。
logging.getLogger("langsmith").setLevel(logging.ERROR)
logging.getLogger("langsmith.client").setLevel(logging.ERROR)

def _warm_chart_bundles() -> None:
    """后台预热 CDN 图表 bundle（echarts / echarts-gl）。

    不预热的话，**每个新会话的首张 ECharts 图要多等约 6 秒**——那是 1MB 的
    bundle 走 CDN 的下载时间，而这份文件对所有会话都一样。放到后台线程里
    预热一次，用户请求基本不再为它等待；失败只是记日志（离线时图表会按
    原逻辑 fallback 到 CDN 直引），绝不影响启动。
    """
    from data_agent.workspace import warm_bundles  # noqa: PLC0415

    def _warm() -> None:
        try:
            # registry 已在模块顶部导入（测试会对它打补丁），这里不要再 import 一次
            ready = warm_bundles(registry.runs_dir)
            logging.getLogger("data_agent.api").info("图表 bundle 预热完成: %s", ready)
        except Exception:  # pragma: no cover - 预热失败不影响任何功能
            logging.getLogger("data_agent.api").warning(
                "图表 bundle 预热失败（不影响生成，届时按需下载）",
                exc_info=True,
            )

    threading.Thread(target=_warm, name="warm-chart-bundles", daemon=True).start()


def _bootstrap_sessions() -> None:
    """后台执行持久化存储恢复与预置演示会话自动导入（按需触发，不阻塞启动）。

    - 仅当 ``session_storage.persistent`` 为 True 或配置了
      ``DATA_AGENT_DEMO_MANIFEST_URL`` / ``DATA_AGENT_DEMO_SEED_DIR`` 时才启动后台线程；
    - 本地开发与单测默认两者均未启用，零网络调用、零后台线程；
    - 先恢复持久化存储再导入预置演示，保证远端已有演示不会被重复下载。
    """
    from data_agent.demo_seed import (  # noqa: PLC0415
        is_demo_seed_configured,
        mark_demo_seed_running,
        seed_demo_sessions,
    )

    need_restore = bool(session_storage.persistent)
    need_seed = is_demo_seed_configured()
    if not need_restore and not need_seed:
        return
    if need_seed:
        mark_demo_seed_running()

    target_registry = registry

    def _run() -> None:
        log = logging.getLogger("data_agent.api")
        if need_restore:
            try:
                restored = target_registry.restore_all_from_storage()
                log.info("持久化存储启动恢复完成: restored=%d", restored)
            except Exception:  # pragma: no cover - 后台恢复失败不影响服务启动
                log.warning("持久化存储启动恢复失败", exc_info=True)
        if need_seed:
            try:
                status = seed_demo_sessions(target_registry)
                log.info(
                    "演示会话自动导入完成: status=%s seeded=%d skipped=%d failed=%d",
                    status["status"],
                    len(status["seeded"]),
                    len(status["skipped"]),
                    len(status["failed"]),
                )
            except Exception:  # pragma: no cover - 后台导入失败不影响服务启动
                log.warning("演示会话自动导入失败", exc_info=True)

    threading.Thread(target=_run, name="bootstrap-sessions", daemon=True).start()


@asynccontextmanager
async def _lifespan(_app: FastAPI) -> AsyncIterator[None]:
    _warm_chart_bundles()
    _bootstrap_sessions()
    yield


app = FastAPI(
    title="Data Analysis Agent API",
    version="2.0.0",
    description="Plan-and-Execute + ReAct data analysis service",
    lifespan=_lifespan,
)


setup_middleware(app)
register_error_handlers(app)

app.include_router(sessions.router)
app.include_router(analysis.router)
app.include_router(artifacts.router)
app.include_router(provenance.router)
app.include_router(audit_draft_router.router)
app.include_router(audit_ledger_router.router)
app.include_router(audit_schema_router.router)
app.include_router(audit_lineage_router.router)
app.include_router(audit_bundle_router.router)
app.include_router(audit_policy_router.router)
app.include_router(settings_router.router)
app.include_router(automation_router.router)
app.include_router(sql_router.router)


# ---------------------------------------------------------------------------
# 前端 SPA 静态资源挂载与 catch-all fallback。
# 静态资源（JS/CSS/图片）文件名含 hash，可长期缓存；index.html 必须禁止缓存，
# 否则浏览器加载旧 HTML 引用的旧 JS 文件名，导致用户看到过期版本。
# catch-all 路由必须注册在所有 /api/... 路由之后，确保 API 端点优先匹配。
# ---------------------------------------------------------------------------
def _resolve_frontend_dist() -> Path:
    """定位前端构建产物目录。

    安装为 wheel 后 ``__file__`` 位于 site-packages，``parents[2]`` 指向解释器
    目录而非仓库根；Docker 与 Render 因此都显式设置 ``DATA_AGENT_STATIC_DIR``。
    优先使用该变量，其次源码树相对路径，最后回退进程工作目录。
    """
    candidates: list[Path] = []
    configured = os.getenv("DATA_AGENT_STATIC_DIR", "").strip()
    if configured:
        # 显式配置即为唯一来源：产物缺失时按“未构建”返回 404，
        # 不悄悄换用源码树或工作目录里的另一份（可能是旧版本的）产物。
        return Path(configured).expanduser()
    candidates.append(Path(__file__).resolve().parents[2] / "frontend" / "dist")
    candidates.append(Path.cwd() / "frontend" / "dist")
    for candidate in candidates:
        if (candidate / "index.html").is_file():
            return candidate
    return candidates[0]


frontend_dist = _resolve_frontend_dist()


# catch-all 路由在所有 /api/... 路由之后注册（模块加载时即完成），保证 API 端点优先匹配。
# 统一由本路由托管 /assets/* 与根静态文件，保证：
# 1. Vite 产出的带内容哈希资源（/assets/*）返回 1 年 immutable 强缓存；
# 2. 根目录未带哈希的文件（favicon.svg、robots.txt 等）仅返回短缓存（绝不 immutable）；
# 3. index.html 与 SPA 回退返回 no-cache；缺失的 /assets/* 返回 404 而非回退 HTML；
# 4. handler 运行时读取模块级 frontend_dist，测试 monkeypatch 替换 dist 立即生效。
@app.get("/{full_path:path}", include_in_schema=False)
def frontend_app(full_path: str) -> Response:
    if full_path.startswith(("api/", "chart-bundles/", "docs", "redoc", "openapi.json")):
        raise HTTPException(status_code=404, detail="Not found")
    dist = frontend_dist  # 请求时取值，支持测试 monkeypatch 覆盖
    if not dist.is_dir():
        # 前端未构建（如仅运行后端、dist 未生成）：不提供 SPA 回退，避免对缺失文件
        # 调用 FileResponse 触发 500。API 路由不受影响（已在 catch-all 之前匹配）。
        raise HTTPException(status_code=404, detail="Not found")
    raw_path = dist / full_path
    try:
        if raw_path.is_symlink():
            raise HTTPException(status_code=404, detail="Not found")
        dist_resolved = dist.resolve()
        requested = raw_path.resolve()
    except OSError:
        # 超长文件名等畸形路径（扫描器把代码片段当 URL）会让 is_symlink()/resolve() 抛
        # OSError（ENAMETOOLONG 不在 pathlib 的忽略列表里）。这类请求等价于"文件不存在"，
        # 按 404 处理而不是让 traceback 冒成 500。HTTPException 不是 OSError 子类，不受影响。
        raise HTTPException(status_code=404, detail="Not found") from None
    if dist_resolved in requested.parents and requested.is_file():
        rel_posix = requested.relative_to(dist_resolved).as_posix()
        if rel_posix == "index.html":
            cache_control = "no-cache, no-store, must-revalidate"
        elif rel_posix.startswith("assets/"):
            # Vite /assets/* 文件名含内容哈希，可长期强缓存
            cache_control = "public, max-age=31536000, immutable"
        else:
            # 根目录未带哈希的静态文件（favicon.svg / robots.txt 等）绝不设 immutable
            cache_control = "public, max-age=3600"
        return FileResponse(requested, headers={"Cache-Control": cache_control})
    if full_path.startswith("assets/"):
        raise HTTPException(status_code=404, detail="Not found")
    # index.html 必须禁止缓存，否则浏览器加载旧 HTML 引用的旧 JS 文件名
    return FileResponse(
        dist / "index.html",
        headers={"Cache-Control": "no-cache, no-store, must-revalidate"},
    )

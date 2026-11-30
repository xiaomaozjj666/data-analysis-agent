"""HTTP 中间件：CORS、GZip 压缩、访问令牌、滑动窗口速率限制与版本头。

``setup_middleware(app)`` 把上述中间件装配到 FastAPI 应用上。速率限制相关
的可变状态（``request_buckets``、``request_buckets_lock``、
``MAX_RATE_LIMIT_BUCKETS``、``trusted_proxy_hops()``）定义在本模块，由
``api.py`` re-export；限流函数内部通过 ``api.<name>`` 访问这些状态，以便
测试用 ``monkeypatch.setattr(api, "request_buckets", ...)`` 等替换时能被
此处感知（与路由层访问 ``api.registry`` 同理）。
"""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import logging
import os
import re
import sys
import threading
import time
from collections import defaultdict, deque
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from fastapi import HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import JSONResponse

from data_agent._runtime_config import bind_runtime_scope
from data_agent.observability import observe_http_request

logger = logging.getLogger(__name__)

_REQUEST_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}")
_RUNTIME_COOKIE = "data_agent_client_id"
_RUNTIME_SCOPE_RE = re.compile(r"[a-f0-9]{32}")
_AUTH_COOKIE = "data_agent_auth"
_HEALTH_PATHS = {"/api/health", "/api/version", "/api/auth", "/api/auth/logout"}
_DOCS_PATHS = {"/docs", "/docs/oauth2-redirect", "/redoc", "/openapi.json"}


def _resolve_bind_host() -> str:
    """从 uvicorn 命令行推断监听地址，供「空 token 只允许环回」的启动校验使用。

    Dockerfile、Render Blueprint 与 run.ps1 都通过 uvicorn CLI 显式传入
    ``--host``；命令行里没有 ``--host`` 时取 uvicorn 的默认值 ``127.0.0.1``。
    """
    argv = sys.argv[1:]
    for index, item in enumerate(argv):
        if item == "--host" and index + 1 < len(argv):
            return argv[index + 1].strip()
        if item.startswith("--host="):
            return item.split("=", 1)[1].strip()
    return "127.0.0.1"


def _is_loopback_host(host: str) -> bool:
    """``localhost`` / 127.0.0.0/8 / ::1 视为环回；无法解析的主机名按非环回处理。"""
    normalized = host.strip().strip("[]").lower()
    if normalized == "localhost":
        return True
    try:
        return ipaddress.ip_address(normalized).is_loopback
    except ValueError:
        return False


def _auth_cookie_digest(secret: str, role: str) -> str:
    """用 HMAC-SHA256 派生认证 Cookie 值，不在浏览器 Cookie 中存放明文令牌。"""
    return hmac.new(
        secret.encode("utf-8"),
        f"data-agent-auth:{role}".encode(),
        hashlib.sha256,
    ).hexdigest()


def _expected_auth_cookie(role: str) -> str:
    secret = (
        os.getenv("APP_ACCESS_TOKEN", "").strip()
        if role == "admin"
        else os.getenv("APP_VIEWER_TOKEN", "").strip()
    )
    return _auth_cookie_digest(secret, role) if secret else ""


def _set_auth_cookie(response: Any, request: Request, role: str) -> None:
    digest = _expected_auth_cookie(role)
    if not digest:
        return
    response.set_cookie(
        _AUTH_COOKIE,
        digest,
        max_age=30 * 24 * 3600,
        httponly=True,
        secure=request.url.scheme == "https",
        samesite="lax",
        path="/",
    )


def _clear_auth_cookie(response: Any, request: Request) -> None:
    response.delete_cookie(
        _AUTH_COOKIE,
        httponly=True,
        secure=request.url.scheme == "https",
        samesite="lax",
        path="/",
    )


def _check_access(request: Request) -> None:
    expected = os.getenv("APP_ACCESS_TOKEN", "").strip()
    viewer = os.getenv("APP_VIEWER_TOKEN", "").strip()
    if not expected and not viewer:
        return
    has_header = False
    provided = request.headers.get("x-app-token", "")
    if provided:
        has_header = True
        if provided.lower().startswith("bearer "):
            provided = provided[7:]
    if not has_header:
        auth_header = request.headers.get("authorization", "")
        if auth_header:
            has_header = True
            provided = (
                auth_header[7:] if auth_header.lower().startswith("bearer ") else auth_header
            )
    if has_header:
        candidate = provided.strip().encode("utf-8")
        # 编码成 bytes 再比较：hmac.compare_digest 对含非 ASCII 字符的 str 会抛
        # TypeError（"comparing strings with non-ASCII characters is not
        # supported"），恶意构造的令牌头会变成 500 而不是 401。按字节比较没有
        # 这个限制，时序安全性也不变。两个令牌都要比较，避免通过响应时间区分
        # 「全权令牌」与「只读令牌」。
        full_ok = bool(expected) and hmac.compare_digest(candidate, expected.encode("utf-8"))
        viewer_ok = bool(viewer) and hmac.compare_digest(candidate, viewer.encode("utf-8"))
        if full_ok:
            request.state.actor = "admin"
            request.state.auth_via_header = True
            return
        if viewer_ok:
            request.state.actor = "viewer"
            request.state.auth_via_header = True
            if request.method not in {"GET", "HEAD", "OPTIONS"}:
                raise HTTPException(status_code=403, detail="只读令牌不能执行写操作。")
            return
        raise HTTPException(status_code=401, detail="需要有效的应用访问令牌。")

    # 未显式携带认证头时，允许同源 HttpOnly 认证 Cookie（供 <iframe> / 新标签打开
    # 产物预览或 /docs 使用）。同样两个角色都比较以保持恒定时间。
    cookie_token = request.cookies.get(_AUTH_COOKIE, "").strip().encode("utf-8")
    if cookie_token:
        expected_cookie = (
            _auth_cookie_digest(expected, "admin").encode("utf-8") if expected else b""
        )
        viewer_cookie = (
            _auth_cookie_digest(viewer, "viewer").encode("utf-8") if viewer else b""
        )
        full_cookie_ok = bool(expected_cookie) and hmac.compare_digest(
            cookie_token, expected_cookie
        )
        viewer_cookie_ok = bool(viewer_cookie) and hmac.compare_digest(
            cookie_token, viewer_cookie
        )
        if full_cookie_ok:
            request.state.actor = "admin"
            return
        if viewer_cookie_ok:
            request.state.actor = "viewer"
            if request.method not in {"GET", "HEAD", "OPTIONS"}:
                raise HTTPException(status_code=403, detail="只读令牌不能执行写操作。")
            return
    raise HTTPException(status_code=401, detail="需要有效的应用访问令牌。")


def _append_audit(*, actor: str, method: str, path: str, status: int, request_id: str) -> None:
    """可选的持久审计日志（``DATA_AGENT_AUDIT_LOG`` 指向 JSONL 文件）。

    写失败只告警一次并不影响请求：审计是旁路，不能变成可用性风险。日志里
    不包含请求体、查询串、令牌或客户端 IP（最小化留存）。
    """
    target = os.environ.get("DATA_AGENT_AUDIT_LOG", "").strip()
    if not target:
        return
    record = {
        "at": datetime.now(UTC).isoformat(timespec="seconds"),
        "actor": actor,
        "method": method,
        "path": path,
        "status": status,
        "request_id": request_id,
    }
    try:
        log_path = Path(target).expanduser()
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with log_path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")
    except OSError as exc:
        global _audit_warning_shown
        if not _audit_warning_shown:
            _audit_warning_shown = True
            logger.warning("cannot write audit log %s: %s", target, exc)


_audit_warning_shown = False


# Rate-limit bucket dictionary hard cap. An attacker spoofing X-Forwarded-For
# can otherwise manufacture unlimited unique keys and OOM the process. 10K
# entries × ~60 floats each stays under 5MB and is plenty for legitimate load.
MAX_RATE_LIMIT_BUCKETS = 10_000

# Number of trusted reverse-proxy hops in front of this process. Each trusted
# proxy appends the IP it received the request from to X-Forwarded-For. We
# therefore trust the Nth-from-last entry; taking the leftmost entry when no
# proxy is declared would let attackers forge the header and bypass limits.
# Default 0 means "direct exposure, ignore XFF"; set 1 for Render/Nginx.
_hops_warning_shown = False


def trusted_proxy_hops() -> int:
    """Trusted XFF hops，每次调用时读环境变量。

    不能在导入期求值：``load_dotenv()`` 在 config 导入链里晚于本模块，
    导入期读取会让只写在 ``.env`` 里的该变量被静默忽略——反代后部署若只配
    .env，限流键会退化为代理 IP，全部客户端共享同一个限流桶。
    （与 ``sql_guard.query_time_budget_ms`` 同一套按调用求值的约定。）

    非法值（非数字）回退 0 并告警一次，而不是让每个请求 500：导入期求值
    时代码写错配置是"启动即炸"（好在部署时就能发现），改调用期后同样的
    错误会变成"首个请求 500"——更难排查，且按 0 回退正是安全默认
    （不信任 XFF，退化为直连 socket 键）。
    """
    global _hops_warning_shown
    raw = os.getenv("DATA_AGENT_TRUSTED_PROXY_HOPS", "0")
    try:
        return max(0, int(raw))
    except ValueError:
        if not _hops_warning_shown:
            _hops_warning_shown = True
            logger.warning(
                "DATA_AGENT_TRUSTED_PROXY_HOPS=%r 不是合法整数，按 0 处理（不信任 X-Forwarded-For）",
                raw,
            )
        return 0


request_buckets: dict[str, deque[float]] = defaultdict(deque)
request_buckets_lock = threading.Lock()


def _client_identifier(request: Request) -> str:
    """Best-effort client identifier for rate limiting.

    Only consults ``X-Forwarded-For`` when ``DATA_AGENT_TRUSTED_PROXY_HOPS`` is
    set, taking the Nth-from-last entry so an attacker cannot forge a header
    to spin up fresh identities. Falls back to the direct socket address so
    the limiter always has a stable key.
    """
    # 通过 ``api.trusted_proxy_hops`` 访问，兼容测试 monkeypatch。
    from data_agent import api

    hops = api.trusted_proxy_hops()
    if hops > 0:
        forwarded = request.headers.get("x-forwarded-for", "")
        if forwarded:
            parts = [item.strip() for item in forwarded.split(",") if item.strip()]
            if len(parts) >= hops:
                return parts[-hops]
            # XFF has fewer entries than declared hops — likely an internal
            # health check that bypassed the proxy. Fall through to direct host.
    if request.client:
        return request.client.host
    return "unknown"


def _prune_rate_buckets_locked(now: float) -> None:
    """Bound the rate-limit dict size. Caller must hold request_buckets_lock."""
    # 通过 ``api.*`` 访问，兼容测试 monkeypatch（request_buckets / MAX_RATE_LIMIT_BUCKETS）。
    from data_agent import api

    if len(api.request_buckets) < api.MAX_RATE_LIMIT_BUCKETS:
        return
    # Drop buckets with no activity in the last 60s (the common case).
    stale = [
        key for key, bucket in api.request_buckets.items() if not bucket or now - bucket[-1] >= 60
    ]
    for key in stale:
        del api.request_buckets[key]
    # If still over the cap, evict the oldest 25% by last-seen timestamp to
    # amortise the cost across many writes instead of scanning every request.
    if len(api.request_buckets) >= api.MAX_RATE_LIMIT_BUCKETS:
        ordered = sorted(
            api.request_buckets.items(),
            key=lambda kv: kv[1][-1] if kv[1] else 0.0,
        )
        excess = len(api.request_buckets) - api.MAX_RATE_LIMIT_BUCKETS // 2
        for key, _ in ordered[: max(excess, 0)]:
            del api.request_buckets[key]


def _check_rate_limit(request: Request) -> None:
    """对所有 API 方法限流；读取与健康检查使用独立、较高的路径配额。"""
    path = request.url.path
    if not path.startswith("/api/"):
        return
    # 通过 ``api.*`` 访问，兼容测试 monkeypatch（bootstrap_settings / request_buckets）。
    from data_agent import api

    if path in _HEALTH_PATHS:
        limit = api.bootstrap_settings.health_rate_limit_per_minute
        suffix = "|health"
    elif request.method in {"GET", "HEAD"}:
        limit = api.bootstrap_settings.read_rate_limit_per_minute
        suffix = "|read"
    else:
        limit = api.bootstrap_settings.rate_limit_per_minute
        # 写请求保留历史键，兼容直接操作 request_buckets 的旧集成。
        suffix = ""
    now = time.monotonic()
    key = _client_identifier(request) + suffix
    with api.request_buckets_lock:
        _prune_rate_buckets_locked(now)
        bucket = api.request_buckets[key]
        while bucket and now - bucket[0] >= 60:
            bucket.popleft()
        if len(bucket) >= limit:
            raise HTTPException(
                status_code=429,
                detail="请求过于频繁，请稍后再试。",
                headers={"Retry-After": "60"},
            )
        bucket.append(now)


def setup_middleware(app) -> None:  # type: ignore[no-untyped-def]
    """Attach CORS、GZip、安全头与速率限制中间件到 ``app``。"""
    from data_agent import api

    # 未配置访问令牌时只允许绑定环回地址：0.0.0.0 / 公网 IP 上裸奔等于把
    # runs/ 下全部会话公开。Dockerfile、Render 与 run.ps1 都显式传 --host，
    # 因此启动时即可判定（见 _resolve_bind_host）。
    access_token = os.getenv("APP_ACCESS_TOKEN", "").strip()
    viewer_token = os.getenv("APP_VIEWER_TOKEN", "").strip()
    if not access_token and viewer_token:
        logger.warning(
            "只配置了 APP_VIEWER_TOKEN：所有写操作（POST/PUT/PATCH/DELETE）都会被拒绝，"
            "服务以只读模式运行。"
        )
    if not access_token and not viewer_token:
        bind_host = _resolve_bind_host()
        if not _is_loopback_host(bind_host):
            raise RuntimeError(
                f"APP_ACCESS_TOKEN / APP_VIEWER_TOKEN 均未设置，但服务监听地址 {bind_host!r} "
                "不是环回地址。请至少设置一个访问令牌，或把绑定地址改为 127.0.0.1。"
            )
        # 生产类环境即使绑在环回也提示（可能是反向代理背后只绑本机）。
        if os.getenv("RENDER") or os.getenv("DATA_AGENT_STORAGE_BACKEND") == "s3":
            logger.warning(
                "APP_ACCESS_TOKEN is empty in a production-like environment. "
                "Set APP_ACCESS_TOKEN to enable API authentication."
            )

    allowed_origins = [
        item.strip()
        for item in os.getenv(
            "DATA_AGENT_CORS_ORIGINS",
            "http://127.0.0.1:5173,http://localhost:5173",
        ).split(",")
        if item.strip()
    ]
    # 中间件注册顺序：FastAPI/Starlette 后注册的在外层。
    # 目标执行顺序（外 → 内）：CORSMiddleware → protect_api → GZipMiddleware，
    # 确保 401/403/429 提前返回时同样附带 CORS 头，且预检 OPTIONS 直接由 CORS 处理。
    app.add_middleware(GZipMiddleware, minimum_size=1000, compresslevel=5)

    @app.middleware("http")
    async def protect_api(request: Request, call_next):  # type: ignore[no-untyped-def]
        started = time.perf_counter()
        supplied_id = request.headers.get("x-request-id", "").strip()
        request_id = supplied_id if _REQUEST_ID_RE.fullmatch(supplied_id) else uuid4().hex
        request.state.request_id = request_id

        # 浏览器第一次访问时由服务端生成不可猜测的配置作用域；客户端只需
        # 像处理普通会话一样保留 HttpOnly Cookie，旧的无上下文调用不受影响。
        scope = request.cookies.get(_RUNTIME_COOKIE, "")
        new_scope = not bool(_RUNTIME_SCOPE_RE.fullmatch(scope))
        if new_scope:
            scope = uuid4().hex

        response = None
        status_code = 500
        path = request.url.path
        is_api = path.startswith("/api/")
        is_docs = path in _DOCS_PATHS
        with bind_runtime_scope(scope):
            try:
                # CORS preflight 不携带应用令牌，由外层 CORSMiddleware 直接处理；
                # /docs、/redoc、/openapi.json 在启用访问令牌时同样要求认证。
                if request.method != "OPTIONS" and (is_api or is_docs):
                    try:
                        if path not in {"/api/health", "/api/auth", "/api/auth/logout"}:
                            _check_access(request)
                        if is_api:
                            _check_rate_limit(request)
                    except HTTPException as exc:
                        response = JSONResponse(
                            status_code=exc.status_code,
                            content={"detail": exc.detail},
                            headers=exc.headers,
                        )
                if response is None:
                    response = await call_next(request)
                status_code = response.status_code
                # 操作审计：只记方法/路径/状态/身份，不记请求体与查询串
                # （查询串可能含一次性 token 或数据片段）。写操作 INFO，
                # 拒绝访问 WARNING，便于事后追责与异常探测。
                actor = getattr(request.state, "actor", "anonymous")
                if is_api:
                    if status_code in {401, 403}:
                        logger.warning(
                            "audit denied actor=%s method=%s path=%s status=%s request_id=%s",
                            actor,
                            request.method,
                            path,
                            status_code,
                            request_id,
                        )
                        _append_audit(
                            actor=actor,
                            method=request.method,
                            path=path,
                            status=status_code,
                            request_id=request_id,
                        )
                    elif request.method not in {"GET", "HEAD", "OPTIONS"}:
                        logger.info(
                            "audit actor=%s method=%s path=%s status=%s request_id=%s",
                            actor,
                            request.method,
                            path,
                            status_code,
                            request_id,
                        )
                        _append_audit(
                            actor=actor,
                            method=request.method,
                            path=path,
                            status=status_code,
                            request_id=request_id,
                        )
                response.headers.setdefault("X-Content-Type-Options", "nosniff")
                response.headers.setdefault("Referrer-Policy", "no-referrer")
                response.headers.setdefault("X-Frame-Options", "DENY")
                response.headers.setdefault("Content-Security-Policy", "frame-ancestors 'self'")
                response.headers.setdefault(
                    "Permissions-Policy",
                    "camera=(), microphone=(), geolocation=(), payment=(), usb=()",
                )
                if request.url.scheme == "https":
                    response.headers.setdefault(
                        "Strict-Transport-Security", "max-age=31536000; includeSubDomains"
                    )
                response.headers.setdefault("X-API-Version", api.API_VERSION)
                response.headers["X-Request-ID"] = request_id
                # 通过认证头验证成功时，下发/刷新同源 HttpOnly 认证 Cookie，
                # 让同源 <iframe> 产物预览与新标签打开自动鉴权（不再需要把令牌放进 URL）。
                if (
                    getattr(request.state, "auth_via_header", False)
                    and path != "/api/auth/logout"
                    and status_code < 400
                    and actor in {"admin", "viewer"}
                ):
                    expected_digest = _expected_auth_cookie(actor)
                    if expected_digest and request.cookies.get(_AUTH_COOKIE) != expected_digest:
                        _set_auth_cookie(response, request, actor)
                if new_scope:
                    response.set_cookie(
                        _RUNTIME_COOKIE,
                        scope,
                        max_age=30 * 24 * 3600,
                        httponly=True,
                        secure=request.url.scheme == "https",
                        samesite="lax",
                        path="/",
                    )
                return response
            finally:
                duration = time.perf_counter() - started
                # call_next 返回后 scope 中才有匹配路由；认证/限流提前拒绝时
                # 使用固定标签，绝不把 session_id、查询串或原始路径写进指标。
                matched_route = request.scope.get("route")
                route = getattr(matched_route, "path", "unresolved")
                if path != "/metrics":
                    observe_http_request(request.method, route, status_code, duration)
                logger.info(
                    json.dumps(
                        {
                            "event": "http_request",
                            "request_id": request_id,
                            "method": request.method,
                            "route": route,
                            "status_code": status_code,
                            "duration_ms": round(duration * 1000, 3),
                        },
                        ensure_ascii=False,
                        separators=(",", ":"),
                    )
                )

    app.add_middleware(
        CORSMiddleware,
        allow_origins=allowed_origins,
        allow_credentials=False,
        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
        allow_headers=["*"],
        expose_headers=["X-Request-ID", "X-API-Version"],
    )

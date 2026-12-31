"""启动时自动导入预置演示会话（支持本地目录与 HTTPS 远端清单）。

设计目标：
- 在 Render Free / 临时容器磁盘重启后自动恢复精选展示会话，避免空屏；
- 支持两种来源：
  1. ``DATA_AGENT_DEMO_SEED_DIR``：本地目录，扫描 ``*.zip``（离线 / Docker / 单测）；
  2. ``DATA_AGENT_DEMO_MANIFEST_URL``：HTTPS JSON 清单，逐包校验下载。
- 严格安全护栏：
  - 仅允许 ``https://``（拒绝 ``http://``、``file://`` 等），禁止 URL 内嵌凭据；
  - 初始 URL 与每一跳重定向均经 ``socket.getaddrinfo`` 解析并拒绝回环/私网/
    链路本地/组播/未指定/保留地址（含 IPv4-mapped IPv6）；
  - 手动有界跟随重定向（最多 5 跳，禁用 ``follow_redirects=True``）；
  - 远端归档强制校验 64 位十六进制 SHA-256，校验失败立即删除临时文件；
  - 流式下载与解压双上限（清单 ≤ 256 KB、单包 ≤ 32 MB、成员 ≤ 10,000、
    解压后 ≤ 512 MB），并拦截 zip-slip 路径穿越与归档内符号链接；
  - 幂等非破坏：若会话已在注册表或磁盘已有 ``session.json`` 则直接跳过；
    先解压到临时兄弟目录，任何失败均彻底清理，不留半截目录。
"""

from __future__ import annotations

import hashlib
import hmac
import io
import ipaddress
import json
import logging
import os
import re
import shutil
import socket
import stat
import tempfile
import threading
import time
import urllib.parse
import zipfile
from pathlib import Path
from typing import TYPE_CHECKING, Any, BinaryIO
from uuid import uuid4

import httpx

if TYPE_CHECKING:
    from data_agent.registry import SessionRegistry

logger = logging.getLogger(__name__)

DEMO_SEED_DIR_ENV = "DATA_AGENT_DEMO_SEED_DIR"
DEMO_MANIFEST_URL_ENV = "DATA_AGENT_DEMO_MANIFEST_URL"
DEMO_SHA256_MARKER = ".demo_sha256"

MAX_MANIFEST_BYTES = 256 * 1024  # 256 KB
MAX_BUNDLE_BYTES = 32 * 1024 * 1024  # 32 MB
MAX_ZIP_MEMBERS = 10_000
MAX_UNCOMPRESSED_BYTES = 512 * 1024 * 1024  # 512 MB
MAX_BUNDLES_PER_MANIFEST = 50
MAX_REDIRECT_HOPS = 5
DOWNLOAD_CHUNK_SIZE = 65_536

REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
RETRYABLE_HTTP_STATUSES = frozenset({429, 502, 503, 504})
HTTP_TIMEOUT = httpx.Timeout(connect=15.0, read=60.0, write=10.0, pool=10.0)
DOWNLOAD_MAX_RETRIES = 2
DOWNLOAD_RETRY_BACKOFF_SECONDS = 1.5


class _RetryableDownloadError(RuntimeError):
    """远端网关/限流等可重试 HTTP 状态（429/502/503/504）。"""

_SESSION_ID_RE = re.compile(r"^[a-zA-Z0-9_-]{1,80}$")
_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_UNSAFE_IP_FLAGS = (
    "is_private",
    "is_loopback",
    "is_link_local",
    "is_multicast",
    "is_reserved",
    "is_unspecified",
)


def _initial_status() -> dict[str, Any]:
    return {
        "enabled": False,
        "status": "disabled",
        "seeded": [],
        "skipped": [],
        "failed": [],
        "last_error": None,
    }


_status_lock = threading.Lock()
_status: dict[str, Any] = _initial_status()


def is_demo_seed_configured() -> bool:
    """是否通过环境变量启用了任意演示自动导入来源。"""
    return bool(
        os.getenv(DEMO_SEED_DIR_ENV, "").strip()
        or os.getenv(DEMO_MANIFEST_URL_ENV, "").strip()
    )


def get_demo_seed_status() -> dict[str, Any]:
    """线程安全地返回演示会话自动导入状态快照。"""
    with _status_lock:
        return {
            "enabled": bool(_status["enabled"]),
            "status": str(_status["status"]),
            "seeded": list(_status["seeded"]),
            "skipped": list(_status["skipped"]),
            "failed": list(_status["failed"]),
            "last_error": _status["last_error"],
        }


def reset_demo_seed_status() -> None:
    """将状态重置为 disabled（供测试隔离使用）。"""
    with _status_lock:
        _status.clear()
        _status.update(_initial_status())


def mark_demo_seed_running() -> None:
    """在启动后台导入线程前标记运行态，便于 /api/health 立即观测。"""
    with _status_lock:
        _status.clear()
        _status.update(
            {
                "enabled": True,
                "status": "running",
                "seeded": [],
                "skipped": [],
                "failed": [],
                "last_error": None,
            }
        )


def _set_status(
    *,
    enabled: bool,
    status: str,
    seeded: list[str],
    skipped: list[str],
    failed: list[str],
    last_error: str | None,
) -> dict[str, Any]:
    with _status_lock:
        _status.clear()
        _status.update(
            {
                "enabled": enabled,
                "status": status,
                "seeded": list(seeded),
                "skipped": list(skipped),
                "failed": list(failed),
                "last_error": last_error,
            }
        )
    return get_demo_seed_status()


def _sanitize_session_id(raw: str) -> str:
    """将本地归档文件名清洗为合法的 session_id（匹配 ``^[a-zA-Z0-9_-]{1,80}$``）。"""
    cleaned = re.sub(r"[^a-zA-Z0-9_-]+", "_", raw.strip()).strip("_")[:80]
    if not _SESSION_ID_RE.fullmatch(cleaned):
        raise ValueError(f"Invalid demo session_id derived from '{raw}'")
    return cleaned


def _is_unsafe_ip(addr: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if any(getattr(addr, flag) for flag in _UNSAFE_IP_FLAGS):
        return True
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        return any(getattr(addr.ipv4_mapped, flag) for flag in _UNSAFE_IP_FLAGS)
    return False


def validate_remote_url(url: str) -> str:
    """校验远端 URL 必须为公网 HTTPS 地址（防 SSRF）。"""
    cleaned = (url or "").strip()
    if not cleaned:
        raise ValueError("Remote URL is empty")
    parsed = urllib.parse.urlsplit(cleaned)
    if parsed.scheme.lower() != "https":
        raise ValueError(f"Only https:// URLs are allowed (got '{parsed.scheme or 'none'}')")
    if parsed.username or parsed.password:
        raise ValueError("URL credentials are not allowed")
    host = (parsed.hostname or "").strip().strip("[]")
    if not host:
        raise ValueError("URL is missing hostname")
    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        literal = None
    if literal is not None and _is_unsafe_ip(literal):
        raise ValueError(f"Blocked non-public IP literal: {host}")
    port = parsed.port or 443
    try:
        infos = socket.getaddrinfo(host, port)
    except OSError as exc:
        raise ValueError(f"DNS resolution failed for {host}: {exc}") from exc
    if not infos:
        raise ValueError(f"DNS resolution returned no addresses for {host}")
    for info in infos:
        addr = ipaddress.ip_address(info[4][0])
        if _is_unsafe_ip(addr):
            raise ValueError(f"Host '{host}' resolved to blocked IP address")
    return cleaned


def _download_with_validated_redirects(
    url: str,
    *,
    max_bytes: int,
    sink: BinaryIO,
    client: httpx.Client,
    hasher: Any | None = None,
) -> int:
    """逐跳校验 HTTPS + SSRF 并流式下载，强制上限 ``max_bytes``。"""
    current_url = url
    for _ in range(MAX_REDIRECT_HOPS + 1):
        current_url = validate_remote_url(current_url)
        with client.stream(
            "GET",
            current_url,
            headers={"User-Agent": "data-analysis-agent-demo-seed/1"},
        ) as response:
            if response.status_code in REDIRECT_STATUSES:
                location = response.headers.get("location", "").strip()
                if not location:
                    raise ValueError("Redirect response missing Location header")
                current_url = urllib.parse.urljoin(current_url, location)
                continue
            if response.status_code != 200:
                msg = f"Unexpected HTTP {response.status_code} for {current_url}"
                if response.status_code in RETRYABLE_HTTP_STATUSES:
                    raise _RetryableDownloadError(msg)
                raise RuntimeError(msg)
            content_length = response.headers.get("content-length")
            if content_length is not None:
                try:
                    declared = int(content_length)
                except ValueError:
                    declared = -1
                if declared > max_bytes:
                    raise ValueError(f"Remote content exceeds size limit ({max_bytes} bytes)")
            total = 0
            for chunk in response.iter_bytes(chunk_size=DOWNLOAD_CHUNK_SIZE):
                total += len(chunk)
                if total > max_bytes:
                    raise ValueError(f"Remote content exceeds size limit ({max_bytes} bytes)")
                sink.write(chunk)
                if hasher is not None:
                    hasher.update(chunk)
            return total
    raise ValueError(f"Too many HTTP redirects (max {MAX_REDIRECT_HOPS})")


def _download_bytes_with_retries(
    url: str,
    *,
    max_bytes: int,
    client: httpx.Client,
    max_retries: int = DOWNLOAD_MAX_RETRIES,
    backoff_seconds: float = DOWNLOAD_RETRY_BACKOFF_SECONDS,
) -> bytes:
    """下载小体量文本/清单，遇瞬时超时/连接波动/502-504/429 自动退避重试。"""
    attempts = max(0, max_retries) + 1
    for attempt in range(attempts):
        buf = io.BytesIO()
        try:
            _download_with_validated_redirects(
                url,
                max_bytes=max_bytes,
                sink=buf,
                client=client,
            )
            return buf.getvalue()
        except (
            _RetryableDownloadError,
            httpx.TimeoutException,
            httpx.NetworkError,
            httpx.RemoteProtocolError,
        ) as exc:
            if attempt + 1 >= attempts:
                raise
            delay = max(0.0, backoff_seconds) * (2**attempt)
            logger.warning(
                "Transient demo manifest download error (%s), retry %d/%d in %.1fs",
                exc,
                attempt + 1,
                attempts - 1,
                delay,
            )
            if delay > 0:
                time.sleep(delay)
    raise RuntimeError("Demo manifest download failed")  # pragma: no cover


def _download_file_with_retries(
    url: str,
    *,
    max_bytes: int,
    dest_path: Path,
    client: httpx.Client,
    max_retries: int = DOWNLOAD_MAX_RETRIES,
    backoff_seconds: float = DOWNLOAD_RETRY_BACKOFF_SECONDS,
) -> tuple[int, str]:
    """流式下载归档到临时文件并计算 SHA-256；瞬时网络/网关错误自动重置文件并重试。"""
    attempts = max(0, max_retries) + 1
    for attempt in range(attempts):
        hasher = hashlib.sha256()
        try:
            with dest_path.open("wb") as sink:
                downloaded = _download_with_validated_redirects(
                    url,
                    max_bytes=max_bytes,
                    sink=sink,
                    client=client,
                    hasher=hasher,
                )
            return downloaded, hasher.hexdigest().lower()
        except (
            _RetryableDownloadError,
            httpx.TimeoutException,
            httpx.NetworkError,
            httpx.RemoteProtocolError,
        ) as exc:
            if attempt + 1 >= attempts:
                raise
            delay = max(0.0, backoff_seconds) * (2**attempt)
            logger.warning(
                "Transient demo bundle download error for %s (%s), retry %d/%d in %.1fs",
                dest_path.name,
                exc,
                attempt + 1,
                attempts - 1,
                delay,
            )
            if delay > 0:
                time.sleep(delay)
    raise RuntimeError("Demo bundle download failed")  # pragma: no cover


def _parse_manifest(raw_bytes: bytes) -> list[Any]:
    data = json.loads(raw_bytes.decode("utf-8"))
    if not isinstance(data, dict):
        raise ValueError("Demo manifest must be a JSON object")
    version = data.get("version")
    if isinstance(version, bool) or version != 1:
        raise ValueError(f"Unsupported demo manifest version: {version!r}")
    bundles = data.get("bundles")
    if not isinstance(bundles, list):
        raise ValueError("Demo manifest 'bundles' must be a list")
    if len(bundles) > MAX_BUNDLES_PER_MANIFEST:
        raise ValueError(
            f"Demo manifest exceeds bundle limit ({MAX_BUNDLES_PER_MANIFEST})"
        )
    return bundles


def _parse_bundle_entry(
    entry: Any,
    *,
    max_bundle_bytes: int,
) -> tuple[str, str, str, int | None]:
    if not isinstance(entry, dict):
        raise ValueError("Bundle entry must be a JSON object")
    session_id = entry.get("session_id")
    if not isinstance(session_id, str) or not _SESSION_ID_RE.fullmatch(session_id):
        raise ValueError(f"Invalid bundle session_id: {session_id!r}")
    url = entry.get("url")
    if not isinstance(url, str) or not url.strip():
        raise ValueError(f"Missing bundle url for {session_id}")
    sha256 = entry.get("sha256")
    if not isinstance(sha256, str) or not _SHA256_RE.fullmatch(sha256):
        raise ValueError(f"Invalid or missing sha256 for {session_id}")
    raw_size = entry.get("size")
    size: int | None = None
    if raw_size is not None:
        if isinstance(raw_size, bool) or not isinstance(raw_size, int) or raw_size <= 0:
            raise ValueError(f"Invalid bundle size for {session_id}: {raw_size!r}")
        if raw_size > max_bundle_bytes:
            raise ValueError(
                f"Bundle size {raw_size} exceeds limit ({max_bundle_bytes} bytes)"
            )
        size = raw_size
    return session_id, url.strip(), sha256.lower(), size


def _safe_extract_zip(
    archive_path: Path,
    destination: Path,
    *,
    max_members: int = MAX_ZIP_MEMBERS,
    max_uncompressed: int = MAX_UNCOMPRESSED_BYTES,
) -> None:
    """防 zip-slip / zip-bomb / 符号链接的安全流式解压。"""
    root = destination.resolve()
    root.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(archive_path, "r") as bundle:
        members = bundle.infolist()
        if len(members) > max_members:
            raise ValueError(f"Archive exceeds member limit ({max_members})")
        declared_total = 0
        for member in members:
            if stat.S_ISLNK((member.external_attr >> 16) & 0xFFFF):
                raise ValueError(f"Archive contains symlink: {member.filename}")
            member_target = (root / member.filename).resolve()
            if member_target != root and root not in member_target.parents:
                raise ValueError(f"Archive contains unsafe path: {member.filename}")
            declared_total += member.file_size
            if declared_total > max_uncompressed:
                raise ValueError(
                    f"Archive uncompressed size exceeds limit ({max_uncompressed} bytes)"
                )
        actual_total = 0
        for member in members:
            member_target = (root / member.filename).resolve()
            if member.is_dir():
                member_target.mkdir(parents=True, exist_ok=True)
                continue
            member_target.parent.mkdir(parents=True, exist_ok=True)
            with bundle.open(member, "r") as src, member_target.open("wb") as dst:
                while True:
                    chunk = src.read(DOWNLOAD_CHUNK_SIZE)
                    if not chunk:
                        break
                    actual_total += len(chunk)
                    if actual_total > max_uncompressed:
                        raise ValueError(
                            f"Archive uncompressed size exceeds limit ({max_uncompressed} bytes)"
                        )
                    dst.write(chunk)


def _read_demo_sha256(target_dir: Path) -> str | None:
    marker = target_dir / DEMO_SHA256_MARKER
    if not marker.is_file():
        return None
    try:
        value = marker.read_text(encoding="utf-8").strip().lower()
    except OSError:
        return None
    return value if _SHA256_RE.fullmatch(value) else None


def _needs_demo_upgrade(
    registry: SessionRegistry, session_id: str, expected_sha256: str
) -> bool:
    """判断已存在的内置演示会话是否需要按远端清单 SHA-256 原子升级。

    - 仅针对 ``demo_*`` 且磁盘上已包含合法 ``session.json`` 的会话（空占位目录与用户会话不动）；
    - 正在运行分析中的会话跳过，不打断执行；
    - 无 ``.demo_sha256`` 标记（旧版导入）或标记与清单 SHA-256 不一致时返回 True。
    """
    if not session_id.startswith("demo_"):
        return False
    target_dir = (registry.runs_dir / session_id).resolve()
    if registry.runs_dir not in target_dir.parents:
        return False
    if not (target_dir / "session.json").is_file():
        return False
    with registry._lock:  # noqa: SLF001
        existing = registry._items.get(session_id)  # noqa: SLF001
    if existing is not None and (existing.run_lock.locked() or existing.is_running()):
        return False
    installed_sha = _read_demo_sha256(target_dir)
    return installed_sha is None or not hmac.compare_digest(installed_sha, expected_sha256)


def _install_archive(
    registry: SessionRegistry,
    session_id: str,
    archive_path: Path,
    *,
    max_members: int = MAX_ZIP_MEMBERS,
    max_uncompressed: int = MAX_UNCOMPRESSED_BYTES,
    expected_sha256: str | None = None,
    replace_existing: bool = False,
) -> bool:
    """将校验通过的 ZIP 安装为目标会话；已存在时默认幂等返回 False。

    当 ``replace_existing=True``（仅用于远端清单 SHA-256 变更的 ``demo_*`` 升级）时，
    先解压到兄弟临时目录并写入 ``.demo_sha256``，再通过备份目录原子交换，任何异常
    自动回滚旧目录，避免留下损坏或空白会话。
    """
    if not replace_existing and registry.has_session(session_id):
        return False
    runs_dir = registry.runs_dir
    runs_dir.mkdir(parents=True, exist_ok=True)
    target_dir = (runs_dir / session_id).resolve()
    if runs_dir not in target_dir.parents:
        raise ValueError(f"Unsafe target directory for session '{session_id}'")
    if replace_existing and not session_id.startswith("demo_"):
        return False
    staging_dir = runs_dir / f".seed_{session_id}_{uuid4().hex[:8]}"
    backup_dir = runs_dir / f".seed_bak_{session_id}_{uuid4().hex[:8]}"
    installed_target = False
    moved_backup = False
    try:
        _safe_extract_zip(
            archive_path,
            staging_dir,
            max_members=max_members,
            max_uncompressed=max_uncompressed,
        )
        if expected_sha256:
            (staging_dir / DEMO_SHA256_MARKER).write_text(
                expected_sha256.lower(), encoding="utf-8"
            )
        if not replace_existing:
            with registry._get_restore_lock(session_id):  # noqa: SLF001
                with registry._lock:  # noqa: SLF001
                    if session_id in registry._items or target_dir.exists():  # noqa: SLF001
                        return False
                    staging_dir.rename(target_dir)
                    installed_target = True
                try:
                    record = registry.restore_from_directory(session_id)
                    if record is None:
                        raise ValueError(
                            f"Extracted archive for '{session_id}' is not a valid session"
                        )
                    if not (target_dir / "session.json").is_file():
                        registry.persist(session_id, record)
                    installed_target = False
                    return True
                except Exception:
                    if installed_target and target_dir.exists():
                        shutil.rmtree(target_dir, ignore_errors=True)
                        installed_target = False
                    raise

        # 原子替换既有 demo_* 会话：持有会话级恢复锁（不阻塞其他会话），
        # 目录交换在全局 _lock 内毫秒级完成，杜绝并发 GET 撞见空目录返回 404；
        # 替换失败时自动在锁内回滚备份目录与原内存记录。
        with registry._get_restore_lock(session_id):  # noqa: SLF001
            with registry._lock:  # noqa: SLF001
                existing = registry._items.get(session_id)  # noqa: SLF001
                if existing is not None and (existing.run_lock.locked() or existing.is_running()):
                    return False
                removed_record = registry._items.pop(session_id, None)  # noqa: SLF001
                if target_dir.exists():
                    target_dir.rename(backup_dir)
                    moved_backup = True
                staging_dir.rename(target_dir)
                installed_target = True
            try:
                record = registry.restore_from_directory(session_id)
                if record is None:
                    raise ValueError(
                        f"Extracted archive for '{session_id}' is not a valid session"
                    )
                if not (target_dir / "session.json").is_file():
                    registry.persist(session_id, record)
                installed_target = False
            except Exception:
                with registry._lock:  # noqa: SLF001
                    if installed_target and target_dir.exists():
                        shutil.rmtree(target_dir, ignore_errors=True)
                        installed_target = False
                    if moved_backup and backup_dir.exists():
                        backup_dir.rename(target_dir)
                        moved_backup = False
                    if removed_record is not None:
                        registry._items.setdefault(session_id, removed_record)  # noqa: SLF001
                raise
        if moved_backup:
            shutil.rmtree(backup_dir, ignore_errors=True)
            moved_backup = False
        return True
    finally:
        shutil.rmtree(staging_dir, ignore_errors=True)
        if installed_target:
            shutil.rmtree(target_dir, ignore_errors=True)
        if moved_backup and not target_dir.exists() and backup_dir.exists():
            backup_dir.rename(target_dir)


def _seed_from_directory(
    registry: SessionRegistry,
    seed_dir: Path,
    *,
    seeded: list[str],
    skipped: list[str],
    failed: list[str],
    max_bundle_bytes: int,
    max_zip_members: int,
    max_uncompressed_bytes: int,
) -> str | None:
    last_error: str | None = None
    if not seed_dir.is_dir():
        msg = f"Demo seed directory not found: {seed_dir}"
        logger.warning(msg)
        failed.append("seed_dir")
        return msg
    for zip_path in sorted(seed_dir.glob("*.zip")):
        if not zip_path.is_file():
            continue
        label = zip_path.stem
        try:
            session_id = _sanitize_session_id(zip_path.stem)
            label = session_id
            if registry.has_session(session_id):
                skipped.append(session_id)
                continue
            if zip_path.stat().st_size > max_bundle_bytes:
                raise ValueError(
                    f"Local archive exceeds size limit ({max_bundle_bytes} bytes)"
                )
            installed = _install_archive(
                registry,
                session_id,
                zip_path,
                max_members=max_zip_members,
                max_uncompressed=max_uncompressed_bytes,
            )
            if installed:
                seeded.append(session_id)
            else:
                skipped.append(session_id)
        except Exception as exc:
            logger.warning("Failed to seed local demo archive %s: %s", zip_path.name, exc)
            failed.append(label)
            last_error = str(exc)[:300]
        finally:
            _set_status(
                enabled=True,
                status="running",
                seeded=seeded,
                skipped=skipped,
                failed=failed,
                last_error=last_error,
            )
    return last_error


def _seed_from_manifest(
    registry: SessionRegistry,
    manifest_url: str,
    *,
    seeded: list[str],
    skipped: list[str],
    failed: list[str],
    client: httpx.Client | None,
    max_manifest_bytes: int,
    max_bundle_bytes: int,
    max_zip_members: int,
    max_uncompressed_bytes: int,
    max_retries: int = DOWNLOAD_MAX_RETRIES,
    retry_backoff_seconds: float = DOWNLOAD_RETRY_BACKOFF_SECONDS,
) -> str | None:
    last_error: str | None = None
    owns_client = client is None
    http_client = client or httpx.Client(follow_redirects=False, timeout=HTTP_TIMEOUT)
    try:
        try:
            manifest_bytes = _download_bytes_with_retries(
                manifest_url,
                max_bytes=max_manifest_bytes,
                client=http_client,
                max_retries=max_retries,
                backoff_seconds=retry_backoff_seconds,
            )
            bundles = _parse_manifest(manifest_bytes)
        except Exception as exc:
            logger.warning("Failed to fetch/parse demo manifest %s: %s", manifest_url, exc)
            failed.append("manifest")
            return str(exc)[:300]

        for idx, entry in enumerate(bundles):
            label = (
                str(entry.get("session_id") or f"bundle_{idx}")
                if isinstance(entry, dict)
                else f"bundle_{idx}"
            )
            tmp_zip: Path | None = None
            try:
                session_id, bundle_url, expected_sha256, expected_size = _parse_bundle_entry(
                    entry, max_bundle_bytes=max_bundle_bytes
                )
                label = session_id
                already_exists = registry.has_session(session_id)
                should_upgrade = False
                if already_exists:
                    should_upgrade = _needs_demo_upgrade(registry, session_id, expected_sha256)
                    if not should_upgrade:
                        skipped.append(session_id)
                        continue
                else:
                    target_dir = (registry.runs_dir / session_id).resolve()
                    if target_dir.exists():
                        should_upgrade = _needs_demo_upgrade(
                            registry, session_id, expected_sha256
                        )
                        if not should_upgrade:
                            skipped.append(session_id)
                            continue
                registry.runs_dir.mkdir(parents=True, exist_ok=True)
                fd, tmp_name = tempfile.mkstemp(
                    prefix=f".demo_{session_id}_", suffix=".zip", dir=registry.runs_dir
                )
                os.close(fd)
                tmp_zip = Path(tmp_name)
                downloaded, actual_sha256 = _download_file_with_retries(
                    bundle_url,
                    max_bytes=max_bundle_bytes,
                    dest_path=tmp_zip,
                    client=http_client,
                    max_retries=max_retries,
                    backoff_seconds=retry_backoff_seconds,
                )
                if expected_size is not None and downloaded != expected_size:
                    raise ValueError(
                        f"Downloaded size mismatch for {session_id}: "
                        f"expected {expected_size}, got {downloaded}"
                    )
                if not hmac.compare_digest(actual_sha256, expected_sha256):
                    raise ValueError(f"SHA-256 checksum mismatch for {session_id}")
                installed = _install_archive(
                    registry,
                    session_id,
                    tmp_zip,
                    max_members=max_zip_members,
                    max_uncompressed=max_uncompressed_bytes,
                    expected_sha256=expected_sha256,
                    replace_existing=should_upgrade,
                )
                if installed:
                    seeded.append(session_id)
                else:
                    skipped.append(session_id)
            except Exception as exc:
                logger.warning("Failed to seed remote demo bundle %s: %s", label, exc)
                failed.append(label)
                last_error = str(exc)[:300]
            finally:
                if tmp_zip is not None:
                    tmp_zip.unlink(missing_ok=True)
                _set_status(
                    enabled=True,
                    status="running",
                    seeded=seeded,
                    skipped=skipped,
                    failed=failed,
                    last_error=last_error,
                )
    finally:
        if owns_client:
            http_client.close()
    return last_error


def seed_demo_sessions(
    registry: SessionRegistry,
    *,
    seed_dir: str | Path | None = None,
    manifest_url: str | None = None,
    client: httpx.Client | None = None,
    max_manifest_bytes: int = MAX_MANIFEST_BYTES,
    max_bundle_bytes: int = MAX_BUNDLE_BYTES,
    max_zip_members: int = MAX_ZIP_MEMBERS,
    max_uncompressed_bytes: int = MAX_UNCOMPRESSED_BYTES,
    max_retries: int = DOWNLOAD_MAX_RETRIES,
    retry_backoff_seconds: float = DOWNLOAD_RETRY_BACKOFF_SECONDS,
) -> dict[str, Any]:
    """执行演示会话自动导入并更新线程安全状态快照。"""
    resolved_dir = (
        str(seed_dir).strip()
        if seed_dir is not None
        else os.getenv(DEMO_SEED_DIR_ENV, "").strip()
    )
    resolved_url = (
        manifest_url.strip()
        if manifest_url is not None
        else os.getenv(DEMO_MANIFEST_URL_ENV, "").strip()
    )
    if not resolved_dir and not resolved_url:
        return _set_status(
            enabled=False,
            status="disabled",
            seeded=[],
            skipped=[],
            failed=[],
            last_error=None,
        )

    mark_demo_seed_running()
    seeded: list[str] = []
    skipped: list[str] = []
    failed: list[str] = []
    last_error: str | None = None

    if resolved_dir:
        err = _seed_from_directory(
            registry,
            Path(resolved_dir).expanduser(),
            seeded=seeded,
            skipped=skipped,
            failed=failed,
            max_bundle_bytes=max_bundle_bytes,
            max_zip_members=max_zip_members,
            max_uncompressed_bytes=max_uncompressed_bytes,
        )
        if err is not None:
            last_error = err

    if resolved_url:
        err = _seed_from_manifest(
            registry,
            resolved_url,
            seeded=seeded,
            skipped=skipped,
            failed=failed,
            client=client,
            max_manifest_bytes=max_manifest_bytes,
            max_bundle_bytes=max_bundle_bytes,
            max_zip_members=max_zip_members,
            max_uncompressed_bytes=max_uncompressed_bytes,
            max_retries=max_retries,
            retry_backoff_seconds=retry_backoff_seconds,
        )
        if err is not None:
            last_error = err

    if not failed:
        final_status = "ready"
    elif seeded or skipped:
        final_status = "partial"
    else:
        final_status = "error"

    return _set_status(
        enabled=True,
        status=final_status,
        seeded=seeded,
        skipped=skipped,
        failed=failed,
        last_error=last_error,
    )

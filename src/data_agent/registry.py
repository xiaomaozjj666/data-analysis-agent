"""会话注册表与共享状态。

本模块从 ``api.py`` 拆分而来，集中持有：

- ``SessionRecord`` / ``SessionRegistry``：会话内存状态与磁盘持久化。
- 进程级单例：``bootstrap_settings``、``session_storage``、``registry``、
  ``runtime_settings``、``analysis_slots`` 等，在 import 时初始化。
- 产物 / 会话载荷构造辅助函数：``_session_payload``、``_artifact_payload``、
  ``_elapsed_seconds``、``_result_payload``、``_history``、``_artifact_file``。
- 运行时配置：``_save_runtime_api_key``、``_effective_settings``。
- 请求模型与模块级常量（``API_VERSION`` 等）。

注意：``_artifact_file`` 通过延迟导入 ``data_agent.api`` 引用 ``api.registry``，
以便测试通过 ``monkeypatch.setattr(api, "registry", ...)`` 替换注册表时此处也能
感知到——其余单例同理（路由层均经 ``api.<name>`` 访问以兼容 monkeypatch）。
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import stat
import threading
import time
from pathlib import Path
from typing import Any
from uuid import uuid4

from fastapi import HTTPException
from pydantic import BaseModel, Field

from data_agent._runtime_config import (  # noqa: F401
    has_runtime_scope,
    runtime_settings,
    runtime_settings_lock,
    runtime_settings_snapshot,
    update_runtime_settings,
)
from data_agent.agent import AnalysisResult
from data_agent.config import AgentSettings
from data_agent.credentials import get_saved_api_key, save_api_key
from data_agent.serialization import to_jsonable
from data_agent.session_kernel import SessionKernel
from data_agent.storage import LocalSessionStorage, SessionStorage, build_session_storage
from data_agent.workspace import SUPPORTED_EXTENSIONS, DataWorkspace

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# API 版本管理：所有响应携带 X-API-Version 头，SSE 事件携带 v 字段，
# /api/version 端点返回当前版本与最低兼容客户端版本。URL 前缀保持 /api/...
# 不变，仅通过头部与载荷声明版本，便于前端做优雅降级与兼容性判断。
# ---------------------------------------------------------------------------
API_VERSION = "2"
API_VERSION_INT = 2
MIN_CLIENT_VERSION = "2"

# SSE 事件队列最大容量。worker 线程生产事件，事件循环消费推送给客户端。
# 客户端网络慢或浏览器卡顿时消费跟不上生产，无界队列会积累数万条事件（每条
# 携带 token 字符串），内存占用可达数百 MB。设 500 上限后，超限的
# thinking_chunk（过程信息，可丢）会被丢弃，report_chunk/tool_call（结果信息）保留。
SSE_QUEUE_MAXSIZE = 500


class SettingsUpdate(BaseModel):
    api_key: str | None = None
    thinking_enabled: bool = True
    reasoning_effort: str = Field(default="high", pattern="^(high|max)$")
    persist_key: bool = True


class AnalyzeRequest(BaseModel):
    task: str = Field(min_length=1, max_length=8000)
    # 断点续跑：提供 plan + completed_steps 时，跳过已完成步骤从中断处继续。
    resume_from: dict[str, Any] | None = None
    # 仅规划模式：为 True 时只执行到 plan_analysis 节点即停止，
    # 返回 plan/objective 等待用户审批。审批通过后前端用 resume_from
    # 注入已确认的计划重新发起 analyze/stream 启动执行阶段。
    plan_only: bool = False


class ChartEditRequest(BaseModel):
    """图表编辑请求：基于 .plotly.json 重新生成 HTML。

    支持的修改字段：
    - ``title``：新标题文本，写入 ``layout.title.text``。
    - ``color``：十六进制颜色（如 ``#245C55``），应用到所有 trace 的
      ``marker.color``。无 marker 的 trace 自动创建。
    至少提供一个字段；未提供的字段保持原值不变。
    """

    title: str | None = None
    color: str | None = None


def _save_runtime_api_key(value: str, persist_key: bool) -> bool:
    """Store the key in memory and try to persist it via the OS keyring.

    Returns True when persistence succeeded, was not requested, or was called
    from an isolated Web client scope (matching ``delete_key``: Web visitors
    must not write to the host OS keyring). Returns False only when a
    non-scoped desktop/CLI caller requested persistence and the OS keyring
    backend is unavailable.
    """
    update_runtime_settings(api_key=value)
    if not persist_key or has_runtime_scope():
        return True
    return save_api_key(value)


class SessionRecord:
    def __init__(self, workspace: DataWorkspace) -> None:
        self.workspace = workspace
        self.chat: list[dict[str, str]] = []
        self.last_result: AnalysisResult | None = None
        self.last_access = time.monotonic()
        self.run_lock = threading.Lock()
        self.cancel_event = threading.Event()
        self._status_lock = threading.Lock()
        self._analysis_status = "idle"
        # 轻量追问（/chat/stream）运行标记：与 _analysis_status 解耦，使 /cancel
        # 能取消进行中的追问，同时不把已完成的主分析状态覆盖为 cancelled。
        self._chat_active = False
        self.current_task = ""
        self.created_at = time.time()
        # 墙钟最后更新时间（Unix epoch），与磁盘 manifest 的 updated_at 同口径，
        # 供 list_recent 统一返回；TTL 淘汰仍使用单调时钟 last_access。
        self.updated_at = self.created_at
        # 分析开始/结束的墙钟时间，用于前端显示"已耗时 / 总耗时"。
        # 使用 _status_lock 与 status 一起更新，避免读到一个新 status
        # 但旧 started_at 的瞬间状态。
        self.analysis_started_at: float | None = None
        self.analysis_completed_at: float | None = None
        # plan_only 模式产出的待审批计划。前端展示给用户确认后，
        # 通过 resume_from 注入该计划启动执行阶段；为 None 表示当前
        # 没有待审批计划（已完成或从未进入 plan_only 模式）。
        self.pending_plan: list[dict[str, Any]] | None = None
        # 用户自定义会话标题（覆盖默认 filename 展示）。空串/None 视为
        # 未设置，前端回退到 filename。PATCH /api/sessions/{id} 写入。
        self.title: str | None = None
        # 分析启动前冻结的 metrics.json 摘要快照，供分析完成时写入溯源链。
        self.metrics_snapshot: dict[str, Any] | None = None
        # 会话级分析内核快照：objective/plan/步骤/当前节点/工具时间线。
        # worker 线程增量更新，读侧通过 kernel_payload() 加锁取快照。
        self.kernel = SessionKernel()

    @property
    def analysis_status(self) -> str:
        with self._status_lock:
            return self._analysis_status

    @analysis_status.setter
    def analysis_status(self, value: str) -> None:
        with self._status_lock:
            self._analysis_status = value

    def set_running(self) -> None:
        with self._status_lock:
            self._analysis_status = "running"
            self.analysis_started_at = time.time()
            self.analysis_completed_at = None

    def set_finished(self, status: str) -> None:
        with self._status_lock:
            self._analysis_status = status
            self.analysis_completed_at = time.time()

    def set_awaiting_approval(self) -> None:
        """标记会话进入"等待计划审批"状态。

        plan_only 模式下规划阶段产出计划后调用本方法：
        - 状态切到 ``awaiting_approval``，``is_running()`` 返回 False，
          释放 run_lock 让用户可以重新发起执行请求。
        - 记录完成时间用于前端显示"规划耗时"。
        - 前端据此渲染审批面板，用户确认后用 resume_from 注入
          ``pending_plan`` 发起 analyze/stream 进入执行阶段。
        """
        with self._status_lock:
            self._analysis_status = "awaiting_approval"
            self.analysis_completed_at = time.time()

    def is_running(self) -> bool:
        """Whether an analysis is currently active (running or being cancelled)."""
        with self._status_lock:
            return self._analysis_status in {"running", "cancelling"}

    # --- 会话级分析内核（并发安全读写） -----------------------------------
    def update_kernel(self, **changes: Any) -> None:
        with self._status_lock:
            self.kernel.update(**changes)

    def kernel_payload(self) -> dict[str, Any]:
        with self._status_lock:
            return self.kernel.to_dict()

    def append_kernel_tool(self, entry: dict[str, Any]) -> None:
        with self._status_lock:
            self.kernel.append_tool(entry)

    def update_kernel_tool(self, call_id: str, **fields: Any) -> None:
        with self._status_lock:
            self.kernel.update_tool(call_id, **fields)

    def record_kernel_phase(self, node: str, duration_ms: int) -> None:
        with self._status_lock:
            self.kernel.record_phase_timing(node, duration_ms)


def _robust_rmtree(path: Path) -> list[str]:
    """Windows 友好的递归删除：失败清单式回报，绝不静默。

    ``shutil.rmtree(..., ignore_errors=True)`` 在 Windows 上会把「文件被
    占用 / 只读」吞掉，删除接口返回成功但目录残留——2026-11-28 用户实测
    「垃圾删不掉」的直接原因。这里：
    - 只读文件先去掉只读位再删（Windows 常见：复制来的文件带只读位）；
    - 仍删不掉的路径收集进返回清单，由调用方决定报错方式；
    - 目录不存在视为已删除（幂等，返回空清单）。
    """
    failures: list[str] = []

    def _onerror(func, target, exc_info) -> None:  # noqa: ANN001
        try:
            os.chmod(target, stat.S_IWRITE)
            func(target)
        except OSError:
            failures.append(str(target))

    try:
        shutil.rmtree(path, onerror=_onerror)
    except FileNotFoundError:
        return []
    except OSError as exc:
        failures.append(f"{path}（{exc}）")
    return failures


def _is_protected_demo(session_id: str) -> bool:
    """内置自动预置的演示会话（``demo_*``）受 TTL 与容量淘汰保护。"""
    return session_id.startswith("demo_")


class SessionRegistry:
    def __init__(
        self,
        runs_dir: Path,
        max_sessions: int,
        ttl_hours: float,
        storage: SessionStorage | None = None,
    ) -> None:
        self._items: dict[str, SessionRecord] = {}
        # 正在删除的 session_id 集合：delete() 在锁内标记后，锁外执行 rmtree。
        # 期间若 get() 尝试 _restore_locked，会被这个集合拦住，防止恢复出
        # 指向即将被删除目录的 record（H9 竞态修复）。
        self._deleting: set[str] = set()
        self._lock = threading.RLock()
        # 对象存储网络 I/O 不持有全局注册表锁，但同一会话必须串行上传。
        self._storage_sync_locks: dict[str, threading.Lock] = {}
        # 会话级恢复/删除/替换互斥锁：磁盘 CSV/Parquet 读取与 S3 恢复在全局
        # _lock 外执行，避免单个大表恢复卡住所有其他会话的 list/get/预览；
        # 锁顺序严格固定为 restore_lock -> _lock（绝不反向），消除死锁可能。
        self._session_restore_locks: dict[str, threading.RLock] = {}
        self.runs_dir = runs_dir.resolve()
        self.max_sessions = max_sessions
        self.ttl_seconds = ttl_hours * 3600
        self.storage = storage or LocalSessionStorage()

    def _prune_locked(self, reserve: int = 0) -> list[str]:
        now = time.monotonic()
        removed_ids: list[str] = []
        expired = [
            (session_id, record)
            for session_id, record in self._items.items()
            if not _is_protected_demo(session_id)
            and now - record.last_access > self.ttl_seconds
            and not record.run_lock.locked()
        ]
        for session_id, record in expired:
            self._items.pop(session_id, None)
            removed_ids.append(session_id)
            try:
                record.workspace.cleanup()
            except OSError:
                pass
        allowed = max(self.max_sessions - reserve, 0)
        if len(self._items) <= allowed:
            return removed_ids
        candidates = sorted(
            (
                (
                    1 if _is_protected_demo(session_id) else 0,
                    record.last_access,
                    session_id,
                    record,
                )
                for session_id, record in self._items.items()
                if not record.run_lock.locked()
            ),
            key=lambda item: (item[0], item[1]),
        )
        for _, _, session_id, record in candidates[: max(0, len(self._items) - allowed)]:
            self._items.pop(session_id, None)
            if _is_protected_demo(session_id):
                # 演示会话仅从内存卸载以守住 max_sessions 上限，绝不删除磁盘目录与远端归档，
                # 侧栏与按需 get() 仍可透明从磁盘重新加载。
                continue
            removed_ids.append(session_id)
            try:
                record.workspace.cleanup()
            except OSError:
                pass
        return removed_ids

    def _cleanup_remote(self, session_ids: list[str]) -> None:
        for session_id in session_ids:
            try:
                self.storage.delete_session(session_id)
            except Exception:
                logger.exception("Session storage cleanup failed for %s", session_id)

    def _manifest_path(self, record: SessionRecord) -> Path:
        return record.workspace.root / "session.json"

    def _persist_locked(self, session_id: str, record: SessionRecord) -> None:
        record.workspace.save_checkpoint()
        last_result = None
        if record.last_result is not None:
            # trace 可能包含大段 LLM 输出和工具调用细节，多轮分析后会让
            # manifest 膨胀到 MB 级。只保留最近 20 条，足够恢复时展示上下文。
            trimmed_trace = list(record.last_result.trace or [])[-20:]
            last_result = to_jsonable(
                {
                    "response": record.last_result.response,
                    "trace": trimmed_trace,
                    "dataset_profile": record.last_result.dataset_profile,
                    "plan": record.last_result.plan,
                    "completed_steps": record.last_result.completed_steps,
                    "suggested_followups": list(record.last_result.suggested_followups or []),
                }
            )
        now = time.time()
        record.updated_at = now
        payload = {
            "id": session_id,
            "filename": record.workspace.source_path.name
            if record.workspace.source_path
            else "dataset",
            "chat": record.chat[-40:],
            "analysis_status": record.analysis_status,
            "analysis_started_at": record.analysis_started_at,
            "analysis_completed_at": record.analysis_completed_at,
            "last_result": last_result,
            "artifacts": [
                {
                    "name": item["name"],
                    "kind": item["kind"],
                    "description": item["description"],
                }
                for item in record.workspace.artifacts
            ],
            # 候选数据集登记：重启后"待采纳"横幅不丢，采纳状态跨进程一致。
            "candidates": record.workspace.candidate_datasets,
            "created_at": record.created_at,
            "updated_at": now,
            # plan_only 模式产出的待审批计划，恢复时回填到 record.pending_plan，
            # 让前端在服务重启后仍能展示待审批计划供用户确认。
            "pending_plan": record.pending_plan,
            # 用户自定义标题，恢复时回填到 record.title。
            "title": record.title,
            # 会话级内核快照：计划/步骤/当前节点/工具时间线，恢复时回填。
            "kernel": record.kernel_payload(),
        }
        target = self._manifest_path(record)
        temporary = target.with_suffix(".tmp")
        temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        temporary.replace(target)

    def _sync_storage(self, session_id: str, root: Path) -> None:
        # persist/create/import 都可能从并发线程进入；仅串行化同会话上传，
        # 不同会话仍可并行，且不在网络 I/O 期间持有注册表全局锁。
        with self._lock:
            sync_lock = self._storage_sync_locks.setdefault(session_id, threading.Lock())
        with sync_lock:
            try:
                self.storage.sync_session(session_id, root)
            except Exception:
                # Object storage is a durability layer; it must not turn a valid
                # upload or completed analysis into a 500 when the provider is down.
                logger.exception("Session storage sync failed for %s", session_id)

    def persist(self, session_id: str, record: SessionRecord) -> None:
        with self._lock:
            self._persist_locked(session_id, record)
        self._sync_storage(session_id, record.workspace.root)

    def _get_restore_lock(self, session_id: str) -> threading.RLock:
        """返回指定会话的可重入恢复锁（所有调用方必须先拿此锁，再拿 ``_lock``）。"""
        with self._lock:
            if len(self._session_restore_locks) > 2048:
                stale = [
                    sid
                    for sid in list(self._session_restore_locks)
                    if sid not in self._items and sid not in self._deleting
                ]
                for sid in stale[:1024]:
                    candidate = self._session_restore_locks.get(sid)
                    if candidate is not None and candidate.acquire(blocking=False):
                        try:
                            self._session_restore_locks.pop(sid, None)
                        finally:
                            candidate.release()
            return self._session_restore_locks.setdefault(session_id, threading.RLock())

    def _load_session_from_disk(self, session_id: str) -> SessionRecord | None:
        """从本地磁盘或持久化存储加载会话（纯 I/O，不持有全局 ``_lock``）。"""
        if not re.fullmatch(r"[a-zA-Z0-9_-]{1,80}", session_id):
            return None
        root = (self.runs_dir / session_id).resolve()
        if self.runs_dir not in root.parents:
            return None
        input_dir = root / "input"
        has_local_input = input_dir.is_dir() and any(
            path.is_file() and path.suffix.lower() in SUPPORTED_EXTENSIONS
            for path in input_dir.iterdir()
        )
        if not has_local_input:
            try:
                self.storage.restore_session(session_id, root)
            except Exception:
                logger.exception("Session storage restore failed for %s", session_id)
                return None
        if not root.is_dir():
            return None
        input_files = (
            [
                path
                for path in input_dir.iterdir()
                if path.is_file() and path.suffix.lower() in SUPPORTED_EXTENSIONS
            ]
            if input_dir.is_dir()
            else []
        )
        if not input_files:
            return None
        workspace = DataWorkspace(self.runs_dir, session_id=session_id)
        try:
            workspace.load(input_files[0])
        except (OSError, ValueError):
            return None
        manifest = root / "session.json"
        payload: dict[str, Any] = {}
        if manifest.is_file():
            try:
                payload = json.loads(manifest.read_text(encoding="utf-8"))
            except (OSError, ValueError, TypeError):
                payload = {}
        # 外部改动可能把 session.json 写成数组 / 字符串 / null；后面所有读取
        # 都假设是 dict，这里统一降级为空快照，避免整条恢复链路 500。
        if not isinstance(payload, dict):
            payload = {}
        try:
            workspace.restore_checkpoint()
        except (OSError, ValueError):
            logger.exception("Workspace checkpoint restore failed for %s", session_id)
        workspace.restore_artifacts(payload.get("artifacts"))
        workspace.restore_candidates(payload.get("candidates"))
        record = SessionRecord(workspace)
        chat_raw = payload.get("chat")
        record.chat = [
            item
            for item in (chat_raw if isinstance(chat_raw, list) else [])
            if isinstance(item, dict) and item.get("role") in {"user", "assistant"}
        ][-40:]
        # created_at 来自磁盘，可能是字符串或 null；坏值退回当前时间，
        # 不能因为一条脏字段让整个会话不可恢复。
        created_raw = payload.get("created_at")
        if isinstance(created_raw, (int, float)):
            record.created_at = float(created_raw)
        updated_raw = payload.get("updated_at")
        if isinstance(updated_raw, (int, float)):
            record.updated_at = float(updated_raw)
        else:
            record.updated_at = record.created_at
        saved_status = str(payload.get("analysis_status", "idle"))
        # awaiting_approval 是 plan_only 模式产出的待审批态，恢复后仍需保持，
        # 让前端继续展示待审批计划供用户确认；其他非终态统一回退到 idle。
        record.analysis_status = (
            saved_status
            if saved_status in {"completed", "cancelled", "failed", "awaiting_approval"}
            else "idle"
        )
        # 恢复墙钟时间；若 manifest 缺字段则基于 created_at 退化为 None，
        # 前端会判断没有 elapsed 数据时不显示。
        started_raw = payload.get("analysis_started_at")
        completed_raw = payload.get("analysis_completed_at")
        record.analysis_started_at = (
            float(started_raw) if isinstance(started_raw, (int, float)) else None
        )
        record.analysis_completed_at = (
            float(completed_raw) if isinstance(completed_raw, (int, float)) else None
        )
        # 恢复待审批计划，让前端在服务重启后仍能展示并让用户确认执行。
        pending_plan = payload.get("pending_plan")
        record.pending_plan = pending_plan if isinstance(pending_plan, list) else None
        # 恢复用户自定义标题（空串视为未设置）。
        saved_title = payload.get("title")
        record.title = saved_title if isinstance(saved_title, str) and saved_title.strip() else None
        # 恢复分析内核快照（坏数据由 from_dict 降级为默认值）。
        record.kernel = SessionKernel.from_dict(payload.get("kernel"))
        # 进程在分析途中退出时，manifest 里的 analysis_status 是 running /
        # cancelling，但进程内 worker 已不存在，恢复后统一降级为 idle。
        # 内核快照同样要降级，否则前端会一直显示"运行中"并轮询一个永远不会
        # 推进的节点。计划、已完成步骤与工具轨迹保留，方便用户看到中断位置。
        if saved_status not in {"completed", "cancelled", "failed", "awaiting_approval"}:
            if record.kernel.status in {"running", "cancelling"}:
                record.kernel.status = "idle"
                record.kernel.current_node = ""
        saved_result = payload.get("last_result")
        if isinstance(saved_result, dict) and isinstance(saved_result.get("response"), str):
            trace = saved_result.get("trace")
            plan = saved_result.get("plan")
            completed_steps = saved_result.get("completed_steps")
            profile = saved_result.get("dataset_profile")
            raw_followups = saved_result.get("suggested_followups")
            followups = (
                [str(item) for item in raw_followups if isinstance(item, str)][:4]
                if isinstance(raw_followups, list)
                else []
            )
            record.last_result = AnalysisResult(
                response=saved_result["response"],
                trace=trace if isinstance(trace, list) else [],
                artifacts=list(workspace.artifacts),
                dataset_profile=profile if isinstance(profile, dict) else workspace.profile(),
                plan=plan if isinstance(plan, list) else [],
                completed_steps=completed_steps if isinstance(completed_steps, list) else [],
                suggested_followups=followups,
            )
        return record

    def _restore_locked(self, session_id: str) -> SessionRecord | None:
        # 若 session 正在删除中（delete 已 pop 但 rmtree 尚未完成），
        # 拒绝恢复，防止返回指向已删目录的 record（H9 竞态修复）。
        if session_id in self._deleting:
            return None
        record = self._load_session_from_disk(session_id)
        if record is not None:
            self._items[session_id] = record
        return record

    def create(self, workspace: DataWorkspace) -> tuple[str, SessionRecord]:
        session_id = workspace.root.name
        record = SessionRecord(workspace)
        with self._lock:
            removed_ids = self._prune_locked(reserve=1)
            self._items[session_id] = record
            self._persist_locked(session_id, record)
        self._cleanup_remote(removed_ids)
        self._sync_storage(session_id, record.workspace.root)
        return session_id, record

    def get(self, session_id: str) -> SessionRecord:
        with self._lock:
            removed_ids = self._prune_locked()
            record = self._items.get(session_id)
            if record is not None:
                record.last_access = time.monotonic()
        if removed_ids:
            self._cleanup_remote(removed_ids)
        if record is None:
            # 未命中内存缓存时仅按 session_id 粒度加锁做磁盘/S3 恢复，绝不持全局
            # _lock 做慢 I/O，避免单个会话首次加载卡住 list_recent 或其他会话请求。
            with self._get_restore_lock(session_id):
                with self._lock:
                    record = self._items.get(session_id)
                    if record is not None:
                        record.last_access = time.monotonic()
                    blocked = record is None and session_id in self._deleting
                if record is None and not blocked:
                    loaded = self._load_session_from_disk(session_id)
                    if loaded is not None:
                        with self._lock:
                            if session_id not in self._deleting:
                                existing = self._items.get(session_id)
                                if existing is not None:
                                    record = existing
                                else:
                                    self._items[session_id] = loaded
                                    record = loaded
                                record.last_access = time.monotonic()
        if record is None:
            raise HTTPException(status_code=404, detail="分析会话不存在或服务已经重启。")
        return record

    def has_session(self, session_id: str) -> bool:
        """判断会话是否已存在于内存或本地磁盘（含有效 ``session.json``）。"""
        if not re.fullmatch(r"[a-zA-Z0-9_-]{1,80}", session_id):
            return False
        with self._lock:
            if session_id in self._items:
                return True
        root = (self.runs_dir / session_id).resolve()
        return self.runs_dir in root.parents and (root / "session.json").is_file()

    def restore_from_directory(
        self, session_id: str, *, sync: bool = True
    ) -> SessionRecord | None:
        """从磁盘目录恢复会话到内存（用于导入与启动恢复）。

        导入流程：ZIP 已解压到 ``self.runs_dir / session_id``，本方法
        读取 manifest 和工作区数据（在会话级恢复锁下、全局锁外执行），
        注册到 ``self._items`` 并在 ``sync=True`` 时同步到对象存储。返回恢复的
        SessionRecord，若目录无效或损坏返回 None 由调用方清理临时目录。

        与 ``get`` 的区别：``get`` 在 session 不存在时抛 404，本方法
        返回 None 让导入端点能区分"目录无效"与"会话不存在"两种情况，
        并给出更具体的 400 错误提示。
        """
        removed_ids: list[str] = []
        with self._get_restore_lock(session_id):
            with self._lock:
                existing = self._items.get(session_id)
                if existing is not None:
                    return existing
                if session_id in self._deleting:
                    return None
            loaded = self._load_session_from_disk(session_id)
            if loaded is None:
                return None
            with self._lock:
                if session_id in self._deleting:
                    return None
                existing = self._items.get(session_id)
                if existing is not None:
                    record = existing
                else:
                    removed_ids = self._prune_locked(reserve=1)
                    self._items[session_id] = loaded
                    record = loaded
                record.last_access = time.monotonic()
        if removed_ids:
            self._cleanup_remote(removed_ids)
        if sync:
            self._sync_storage(session_id, record.workspace.root)
        return record

    def restore_all_from_storage(self, limit: int = 100) -> int:
        """启动时从持久化对象存储批量恢复缺失的会话到本地。

        仅当 ``self.storage.persistent`` 为 True 时生效；已存在于内存或本地
        ``runs_dir/<sid>/session.json`` 的会话会被跳过；单个归档损坏或网络
        失败仅记录日志并清理残留目录，绝不阻断其余会话的恢复。
        """
        if limit <= 0 or not self.storage.persistent:
            return 0
        try:
            remote_ids = self.storage.list_sessions()
        except Exception:
            logger.exception("Failed to list sessions from persistent storage")
            return 0
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        restored = 0
        for sid in remote_ids[:limit]:
            with self._lock:
                if len(self._items) >= self.max_sessions:
                    break
            if not re.fullmatch(r"[a-zA-Z0-9_-]{1,80}", sid) or self.has_session(sid):
                continue
            root = (self.runs_dir / sid).resolve()
            if self.runs_dir not in root.parents or root.exists():
                continue
            staging = self.runs_dir / f".restore_{sid}_{uuid4().hex[:8]}"
            try:
                if not self.storage.restore_session(sid, staging):
                    shutil.rmtree(staging, ignore_errors=True)
                    continue
                staging.rename(root)
                record = self.restore_from_directory(sid, sync=False)
                if record is None:
                    shutil.rmtree(root, ignore_errors=True)
                    logger.warning("Discarded invalid restored session archive: %s", sid)
                    continue
                restored += 1
            except Exception:
                logger.exception("Failed to restore session %s from persistent storage", sid)
                shutil.rmtree(staging, ignore_errors=True)
                if root.exists() and not self.has_session(sid):
                    shutil.rmtree(root, ignore_errors=True)
        return restored

    def busy_workspace_paths(self) -> set[Path]:
        """返回正在分析 / 取消中的会话工作区，供 runs/ 清理策略避免误删。

        只在内存态里判断：进程重启后残留的 ``running`` 会在恢复时降级为
        ``idle``，不会被误认为"正在使用"，从而允许用户后续清理。
        """
        with self._lock:
            return {
                self.runs_dir / session_id
                for session_id, record in self._items.items()
                if record.analysis_status in {"running", "cancelling"}
            }

    def list_recent(self, limit: int = 30) -> list[dict[str, Any]]:
        """Return metadata of recent sessions for the history sidebar.

        扫描 runs_dir 下所有含 ``session.json`` 的子目录，按 created_at
        降序返回。**不能按目录名前缀过滤**（历史上只认 ``api_``，导致 CLI、
        MCP 与部署入口创建的会话在重启后从历史里消失）——会话的判据是
        manifest 存在，不是目录名。
        优先复用内存中已 restore 的 SessionRecord，避免每次都
        反序列化 manifest；对未在内存中的会话仅读取 manifest 字段，不
        恢复 DataFrame/checkpoint，保持列表接口轻量。

        锁策略：仅在取内存快照和目录列表时持锁，磁盘 manifest 读取在锁外
        执行——几十个会话 × 1-50KB manifest 的 I/O 若持 RLock 会阻塞所有
        get/create 调用。session 被并发 prune 删除时 manifest 读会失败，
        try/except 已兜底，下一次轮询自然消失。
        """
        if limit <= 0:
            return []
        with self._lock:
            removed_ids = self._prune_locked()
            # 内存中已有的会话先取一份快照，避免磁盘上的 manifest 与活动
            # 状态不一致（例如正在 running 的会话 manifest 还是 idle）。
            in_memory: dict[str, dict[str, Any]] = {}
            for session_id, record in self._items.items():
                in_memory[session_id] = {
                    "id": session_id,
                    "filename": record.workspace.source_path.name
                    if record.workspace.source_path
                    else "dataset",
                    "title": record.title,
                    "analysis_status": record.analysis_status,
                    "created_at": record.created_at,
                    "has_result": record.last_result is not None,
                    # 计数必须与产物中心看到的卡片数一致：workspace.artifacts
                    # 含 .plotly.json / .echarts.json 这类 chart_data 旁挂文件，
                    # 直接 len() 会把"11 个产物"显示成只有 5 张卡片（实测用户
                    # 会认为图表丢了）。统一走 _curate_artifacts 的口径。
                    "artifact_count": len(_curate_artifacts(record.workspace.artifacts)),
                    "updated_at": record.updated_at,
                    "in_memory": True,
                }
            # 锁内仅取目录名列表（iterdir 是 O(1) 系统调用），避免锁外
            # 再 iterdir 时遇到刚被 prune 的目录抛 FileNotFoundError。
            disk_session_ids: list[str] = []
            if self.runs_dir.is_dir():
                for entry in self.runs_dir.iterdir():
                    if entry.is_dir() and (entry / "session.json").is_file():
                        disk_session_ids.append(entry.name)
        # 锁外读 manifest：几十个 JSON 文件的 I/O 不再阻塞 get/create。
        seen_ids = set(in_memory.keys())
        disk_results: list[dict[str, Any]] = []
        for session_id in disk_session_ids:
            if session_id in seen_ids:
                continue
            manifest = self.runs_dir / session_id / "session.json"
            if not manifest.is_file():
                continue
            try:
                payload = json.loads(manifest.read_text(encoding="utf-8"))
            except (OSError, ValueError, TypeError):
                # 并发 prune 可能已删除 manifest；跳过，下次轮询不再列出。
                continue
            if not isinstance(payload, dict):
                continue
            artifacts = payload.get("artifacts") or []
            last_result = payload.get("last_result")
            disk_results.append(
                {
                    "id": session_id,
                    "filename": str(payload.get("filename") or "dataset"),
                    "title": payload.get("title"),
                    "analysis_status": str(payload.get("analysis_status") or "idle"),
                    "created_at": float(payload.get("created_at") or 0.0),
                    "has_result": isinstance(last_result, dict)
                    and isinstance(last_result.get("response"), str),
                    # 与内存分支同一口径：只数用户真正会看到的产物（过滤 chart_data、
                    # 按语义标题+引擎去重、按类别限量），否则历史徽章的数字会比
                    # 产物中心的卡片数大出一截。
                    "artifact_count": len(_curate_artifacts(artifacts))
                    if isinstance(artifacts, list)
                    else 0,
                    "updated_at": float(
                        payload.get("updated_at") or payload.get("created_at") or 0.0
                    ),
                    "in_memory": False,
                }
            )
        results: list[dict[str, Any]] = list(in_memory.values()) + disk_results
        results.sort(key=lambda item: item.get("created_at") or 0.0, reverse=True)
        # S3/R2 远端清理放在锁外执行（网络 I/O 不持锁），与 get/create 保持一致。
        # 之前丢弃 _prune_locked 返回值会导致被裁剪的会话在远端永久残留。
        if removed_ids:
            self._cleanup_remote(removed_ids)
        return results[:limit]

    def delete(self, session_id: str) -> None:
        """删除会话：移除内存记录、清理工作区目录与远端归档。

        运行中的会话（run_lock 锁定）拒绝删除并抛出 409，避免 worker
        正在写文件时清理目录导致状态不一致。调用方应先取消运行中的
        分析再发起删除。

        路径校验与 ``_restore_locked`` 一致：session_id 必须匹配
        ``[a-zA-Z0-9_-]{1,80}``，且 resolve 后的 root 必须在 runs_dir
        下，防止路径穿越删除任意目录。
        """
        if not re.fullmatch(r"[a-zA-Z0-9_-]{1,80}", session_id):
            raise HTTPException(status_code=404, detail="会话不存在。")
        root = (self.runs_dir / session_id).resolve()
        if self.runs_dir not in root.parents:
            raise HTTPException(status_code=404, detail="会话不存在。")
        with self._get_restore_lock(session_id):
            with self._lock:
                record = self._items.get(session_id)
                if record is not None and record.run_lock.locked():
                    raise HTTPException(
                        status_code=409, detail="会话正在运行，请先取消分析再删除。"
                    )
                self._items.pop(session_id, None)
                # 标记为删除中：锁外 rmtree 期间，get() 会检查此集合并拒绝恢复，
                # 防止竞态产生悬空 record（H9 修复）。
                self._deleting.add(session_id)
            # 锁外清理目录（I/O 密集，不持全局锁）。2026-11 修复：此前用
            # ``shutil.rmtree(root, ignore_errors=True)``——Windows 下文件被
            # 占用（服务进程持有 checkpoint 句柄、杀软扫描）时**静默失败**，
            # 接口返回 204 但目录还在，侧栏（扫描磁盘）继续显示，用户反复
            # 删都"删不掉"。现在 fail-loud：只读文件先 chmod 重试，仍删不掉
            # 的逐一回报给调用方（HTTP 500 带具体文件）。
            # 整个锁外阶段必须包在 try...finally 里，确保即使 rmtree 失败抛 500，
            # _deleting 标记也会被清除，会话不会永久卡死在 404 状态。
            try:
                failures = _robust_rmtree(root)
                if failures:
                    logger.error(
                        "Failed to remove session files for %s: %s", session_id, failures[:5]
                    )
                    raise HTTPException(
                        status_code=500,
                        detail=(
                            f"删除会话目录失败：{len(failures)} 个文件被占用。"
                            f"例如 {failures[0]}。请停止占用该目录的程序后重试。"
                        ),
                    )
                # 清理远端归档：与 _cleanup_remote 一致，失败仅记录不抛出
                try:
                    self.storage.delete_session(session_id)
                except Exception:
                    logger.exception("Session storage delete failed for %s", session_id)
            finally:
                with self._lock:
                    self._deleting.discard(session_id)

    def rename(self, session_id: str, title: str) -> str:
        """重命名会话：更新 title 字段并持久化到 session.json + 远端归档。

        title 经清洗去除首尾空白、限制 80 字符，空串视为清除自定义标题
        （回退显示 filename）。会话不存在抛 404。
        """
        if not re.fullmatch(r"[a-zA-Z0-9_-]{1,80}", session_id):
            raise HTTPException(status_code=404, detail="会话不存在。")
        cleaned = title.strip()[:80]
        with self._get_restore_lock(session_id):
            with self._lock:
                record = self._items.get(session_id)
                blocked = record is None and session_id in self._deleting
            if record is None and not blocked:
                # 内存没有则锁外从磁盘恢复（用户可能在另一进程重命名）
                loaded = self._load_session_from_disk(session_id)
                if loaded is not None:
                    with self._lock:
                        if session_id not in self._deleting:
                            record = self._items.setdefault(session_id, loaded)
            with self._lock:
                if record is None or session_id in self._deleting:
                    raise HTTPException(status_code=404, detail="会话不存在。")
                record.title = cleaned or None
                record.last_access = time.monotonic()
                self._persist_locked(session_id, record)
                root = record.workspace.root
        self._sync_storage(session_id, root)
        return cleaned


# ---------------------------------------------------------------------------
# 进程级单例：在 import 时初始化。bootstrap_settings 来自环境变量，
# registry 与 analysis_slots 依赖它。api.py 会 re-export 这些单例，路由层
# 通过 ``api.registry`` / ``api.analysis_slots`` 等访问以兼容测试 monkeypatch。
# ---------------------------------------------------------------------------
bootstrap_settings = AgentSettings.from_env(provider="deepseek")
# 启动时校验关键资源限制：max_concurrent_analyses <= 0 会导致
# BoundedSemaphore(0) 让所有 acquire() 永久阻塞，服务启动正常但无法
# 执行任何分析。不调用完整的 validate_for_model（需要 api_key），
# 仅校验不影响 LLM 连接但会导致服务假死的资源参数。
if bootstrap_settings.max_concurrent_analyses <= 0:
    # 已由 tests/test_coverage_fill.py::test_registry_import_rejects_zero_concurrency
    # 在子进程中验证（reload 会污染当前进程的单例，无法在主进程覆盖）。
    raise ValueError(  # pragma: no cover - 子进程验证
        "DATA_AGENT_MAX_CONCURRENT_ANALYSES 必须大于 0，"
        f"当前值 {bootstrap_settings.max_concurrent_analyses} 会导致服务无法执行分析。"
    )
session_storage = build_session_storage()
registry = SessionRegistry(
    bootstrap_settings.runs_dir,
    bootstrap_settings.max_active_sessions,
    bootstrap_settings.session_ttl_hours,
    storage=session_storage,
)
# runtime_settings / runtime_settings_lock 从 _runtime_config 导入并继续 re-export，
# 兼容旧调用方；HTTP 请求的实际覆盖项保存在其客户端作用域中。
analysis_slots = threading.BoundedSemaphore(bootstrap_settings.max_concurrent_analyses)


# ---------------------------------------------------------------------------
# 运行时设置合成：env 配置 + 进程内覆盖（runtime_settings）+ OS 凭据存储。
# ---------------------------------------------------------------------------
def _effective_settings() -> AgentSettings:
    settings = AgentSettings.from_env(provider="deepseek")
    overrides = runtime_settings_snapshot()
    # OS keyring 是单用户桌面时代的进程级存储，不能让一个 Web 客户端
    # 读到另一个客户端保存的 Key；无作用域的旧调用仍保持原回退行为。
    saved_key = "" if has_runtime_scope() else get_saved_api_key()
    settings.api_key = str(overrides["api_key"] or "") or settings.api_key or saved_key
    if overrides["thinking_enabled"] is not None:
        settings.thinking_enabled = bool(overrides["thinking_enabled"])
    if overrides["reasoning_effort"] is not None:
        settings.reasoning_effort = str(overrides["reasoning_effort"])
    return settings


# ---------------------------------------------------------------------------
# 产物 / 会话载荷构造：从 _registry_payloads 重新导出，保持导入路径不变。
# ---------------------------------------------------------------------------
from ._registry_payloads import (  # noqa: F401,E402
    _ARTIFACT_PATTERNS,
    _COUNT_ANNOTATION,
    _COUNT_ANNOTATION_WORDS,
    _HISTORY_MESSAGE_MAX_CHARS,
    _SAMPLE_SALES_CSV,
    _artifact_file,
    _artifact_payload,
    _ArtifactPriority,
    _curate_artifacts,
    _dataset_priority,
    _elapsed_seconds,
    _history,
    _is_count_annotation,
    _result_payload,
    _session_payload,
    _strip_count_annotations,
    _trim_history_content,
    _visualization_engine,
)

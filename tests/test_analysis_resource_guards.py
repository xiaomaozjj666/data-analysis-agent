"""分析资源释放与 finalize 取消语义回归。"""

from __future__ import annotations

import asyncio
import threading
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi import HTTPException

from data_agent import api
from data_agent.models import AnalysisCancelled
from data_agent.nodes.finalize import finalize
from data_agent.registry import AnalyzeRequest, SessionRecord
from data_agent.routers import analysis
from data_agent.workspace import DataWorkspace


def _session_record(tmp_path) -> SessionRecord:
    workspace = DataWorkspace(tmp_path / "runs", session_id="api_resource_guard")
    return SessionRecord(workspace)


def _install_fake_api(monkeypatch: pytest.MonkeyPatch, record: SessionRecord) -> None:
    class _Registry:
        def get(self, _session_id: str) -> SessionRecord:
            return record

        def persist(self, _session_id: str, _record: SessionRecord) -> None:
            return

    monkeypatch.setattr(api, "registry", _Registry())
    monkeypatch.setattr(api, "_effective_settings", lambda: SimpleNamespace(api_key="test"))
    monkeypatch.setattr(api, "analysis_slots", threading.BoundedSemaphore(1))


def _assert_resources_released(record: SessionRecord) -> None:
    assert record.run_lock.acquire(blocking=False)
    record.run_lock.release()
    assert api.analysis_slots.acquire(blocking=False)
    api.analysis_slots.release()


def test_analyze_releases_locks_when_metrics_snapshot_fails(tmp_path, monkeypatch) -> None:
    record = _session_record(tmp_path)
    _install_fake_api(monkeypatch, record)

    def _fail_snapshot(_root) -> None:
        raise OSError("metrics read failed")

    monkeypatch.setattr(analysis, "_snapshot_metrics", _fail_snapshot)
    with pytest.raises(HTTPException) as exc_info:
        analysis.analyze(record.workspace.root.name, AnalyzeRequest(task="分析数据"))

    assert exc_info.value.status_code == 502
    assert record.analysis_status == "failed"
    assert record.current_task == ""
    _assert_resources_released(record)


def test_analyze_stream_releases_locks_when_metrics_snapshot_fails(tmp_path, monkeypatch) -> None:
    record = _session_record(tmp_path)
    _install_fake_api(monkeypatch, record)

    def _fail_snapshot(_root) -> None:
        raise OSError("metrics read failed")

    monkeypatch.setattr(analysis, "_snapshot_metrics", _fail_snapshot)
    with pytest.raises(OSError, match="metrics read failed"):
        asyncio.run(
            analysis.analyze_stream(record.workspace.root.name, AnalyzeRequest(task="分析数据"))
        )

    assert record.analysis_status == "failed"
    assert record.current_task == ""
    _assert_resources_released(record)


def test_finalize_propagates_analysis_cancelled() -> None:
    model = Mock()
    model.invoke.side_effect = AnalysisCancelled("用户取消")
    agent = SimpleNamespace(
        _ensure_not_cancelled=lambda: None,
        _enter_node=lambda *_args: None,
        prompts={"finalize_template": "{query}\n{evidence}"},
        model=model,
        event_callback=None,
        _invoke_config=lambda *_args: {},
    )
    state = {"query": "分析数据", "completed_steps": [], "trace": []}

    with pytest.raises(AnalysisCancelled, match="用户取消"):
        finalize(agent, state)
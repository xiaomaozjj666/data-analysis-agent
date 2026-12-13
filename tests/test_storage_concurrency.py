"""对象存储同会话串行化与临时归档隔离回归。"""

from __future__ import annotations

import threading
import time
import zipfile

from data_agent.registry import SessionRegistry
from data_agent.storage import S3SessionStorage


def test_registry_serializes_same_session_storage_sync(tmp_path) -> None:
    first_entered = threading.Event()
    release_first = threading.Event()
    state_lock = threading.Lock()
    active = 0
    max_active = 0
    calls = 0

    class _Storage:
        def sync_session(self, _session_id, _root) -> None:
            nonlocal active, max_active, calls
            with state_lock:
                active += 1
                calls += 1
                max_active = max(max_active, active)
            first_entered.set()
            assert release_first.wait(timeout=3)
            with state_lock:
                active -= 1

    registry = SessionRegistry(tmp_path / "runs", 10, 24, storage=_Storage())
    second_started = threading.Event()

    def _first() -> None:
        registry._sync_storage("api_same", tmp_path)

    def _second() -> None:
        second_started.set()
        registry._sync_storage("api_same", tmp_path)

    first = threading.Thread(target=_first, daemon=True)
    second = threading.Thread(target=_second, daemon=True)
    first.start()
    assert first_entered.wait(timeout=2)
    second.start()
    assert second_started.wait(timeout=2)
    time.sleep(0.05)
    with state_lock:
        assert calls == 1
        assert max_active == 1
    release_first.set()
    first.join(timeout=3)
    second.join(timeout=3)
    assert not first.is_alive() and not second.is_alive()
    assert max_active == 1


def test_s3_sync_uses_distinct_temp_archives_for_concurrent_calls(tmp_path) -> None:
    source = tmp_path / "runs" / "api_same"
    source.mkdir(parents=True)
    (source / "session.json").write_text("{}", encoding="utf-8")
    both_uploading = threading.Barrier(2)
    paths: list[str] = []
    errors: list[Exception] = []
    state_lock = threading.Lock()

    class _Client:
        def upload_file(self, archive: str, _bucket: str, _key: str) -> None:
            with state_lock:
                paths.append(archive)
            both_uploading.wait(timeout=3)
            with zipfile.ZipFile(archive) as bundle:
                assert bundle.namelist() == ["session.json"]

    storage = object.__new__(S3SessionStorage)
    storage.bucket = "bucket"
    storage.endpoint_url = "https://example.invalid"
    storage.prefix = "sessions"
    storage.client = _Client()

    def _sync() -> None:
        try:
            storage.sync_session("api_same", source)
        except BaseException as exc:
            with state_lock:
                errors.append(exc)

    threads = [threading.Thread(target=_sync, daemon=True) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=5)
        assert not thread.is_alive()

    assert not errors
    assert len(paths) == 2
    assert len(set(paths)) == 2
    assert not list(source.parent.glob("*.upload.zip"))
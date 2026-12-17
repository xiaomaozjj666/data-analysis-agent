from __future__ import annotations

import shutil
import zipfile
from pathlib import Path
from typing import Any

import pytest

from data_agent.api import SessionRegistry
from data_agent.storage import LocalSessionStorage, S3SessionStorage, build_session_storage
from data_agent.workspace import DataWorkspace


class FakeS3Client:
    def __init__(self, root: Path, *, page_size: int = 100) -> None:
        self.root = root
        self.page_size = page_size
        self.upload_calls: list[str] = []

    def upload_file(self, source: str, bucket: str, key: str) -> None:
        self.upload_calls.append(key)
        destination = self.root / bucket / key
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, destination)

    def download_file(self, bucket: str, key: str, destination: str) -> None:
        Path(destination).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(self.root / bucket / key, destination)

    def head_bucket(self, Bucket: str) -> None:
        (self.root / Bucket).mkdir(parents=True, exist_ok=True)

    def delete_object(self, Bucket: str, Key: str) -> None:
        (self.root / Bucket / Key).unlink(missing_ok=True)

    def list_objects_v2(
        self, Bucket: str, Prefix: str = "", ContinuationToken: str | None = None
    ) -> dict[str, Any]:
        bucket_dir = self.root / Bucket
        if not bucket_dir.is_dir():
            return {"Contents": [], "IsTruncated": False}
        keys = sorted(
            p.relative_to(bucket_dir).as_posix()
            for p in bucket_dir.rglob("*")
            if p.is_file() and p.relative_to(bucket_dir).as_posix().startswith(Prefix)
        )
        start = int(ContinuationToken) if ContinuationToken is not None else 0
        chunk = keys[start : start + self.page_size]
        next_start = start + len(chunk)
        truncated = next_start < len(keys)
        result: dict[str, Any] = {
            "Contents": [{"Key": k} for k in chunk],
            "IsTruncated": truncated,
        }
        if truncated:
            result["NextContinuationToken"] = str(next_start)
        return result


class FailingStorage:
    backend = "s3"
    persistent = True

    def sync_session(self, session_id: str, source: Path) -> None:
        raise RuntimeError("provider unavailable")

    def restore_session(self, session_id: str, destination: Path) -> bool:
        raise RuntimeError("provider unavailable")

    def healthcheck(self) -> dict[str, str | bool]:
        return {"backend": self.backend, "persistent": self.persistent, "status": "error"}


def fake_storage(root: Path) -> S3SessionStorage:
    storage = object.__new__(S3SessionStorage)
    storage.bucket = "test-bucket"
    storage.endpoint_url = "https://example.invalid"
    storage.prefix = "sessions"
    storage.client = FakeS3Client(root)
    return storage


def test_s3_storage_round_trips_session_archive(tmp_path):
    storage = fake_storage(tmp_path / "remote")
    source = tmp_path / "runs" / "api_test"
    (source / "input").mkdir(parents=True)
    (source / "artifacts").mkdir()
    (source / "input" / "sales.csv").write_text("region,sales\nEast,100\n", encoding="utf-8")
    (source / "session.json").write_text('{"chat": []}', encoding="utf-8")

    storage.sync_session("api_test", source)
    shutil.rmtree(source)

    assert storage.restore_session("api_test", source) is True
    assert (source / "input" / "sales.csv").read_text(encoding="utf-8").endswith("East,100\n")
    assert storage.healthcheck()["status"] == "ok"


def test_storage_defaults_to_local(monkeypatch):
    monkeypatch.delenv("DATA_AGENT_STORAGE_BACKEND", raising=False)
    storage = build_session_storage()
    assert isinstance(storage, LocalSessionStorage)
    assert storage.persistent is False


def test_registry_restores_session_from_remote_archive(tmp_path):
    storage = fake_storage(tmp_path / "remote")
    workspace = DataWorkspace(tmp_path / "runs", session_id="api_remote")
    source = workspace.save_upload("sales.csv", b"region,sales\nEast,100\n")
    workspace.load(source)
    SessionRegistry(tmp_path / "runs", 10, 24, storage=storage).create(workspace)
    workspace.cleanup()

    restored = SessionRegistry(tmp_path / "runs", 10, 24, storage=storage).get("api_remote")
    assert restored.workspace.dataframe.iloc[0].to_dict() == {"region": "East", "sales": 100}


def test_registry_keeps_local_session_when_storage_sync_fails(tmp_path):
    workspace = DataWorkspace(tmp_path / "runs", session_id="api_degraded")
    source = workspace.save_upload("sales.csv", b"region,sales\nEast,100\n")
    workspace.load(source)
    registry = SessionRegistry(tmp_path / "runs", 10, 24, storage=FailingStorage())

    session_id, _ = registry.create(workspace)

    assert session_id == "api_degraded"
    assert registry.get(session_id).workspace.dataframe.iloc[0].to_dict() == {"region": "East", "sales": 100}


def test_registry_prunes_remote_session_archive(tmp_path):
    storage = fake_storage(tmp_path / "remote")
    runs = tmp_path / "runs"
    workspace = DataWorkspace(runs, session_id="api_old")
    source = workspace.save_upload("sales.csv", b"region,sales\nEast,100\n")
    workspace.load(source)
    registry = SessionRegistry(runs, max_sessions=1, ttl_hours=24, storage=storage)
    registry.create(workspace)
    assert (tmp_path / "remote" / "test-bucket" / "sessions" / "api_old.zip").is_file()

    newer = DataWorkspace(runs, session_id="api_new")
    source = newer.save_upload("sales.csv", b"region,sales\nWest,200\n")
    newer.load(source)
    registry.create(newer)

    assert not (tmp_path / "remote" / "test-bucket" / "sessions" / "api_old.zip").exists()


def test_local_storage_list_sessions_returns_empty() -> None:
    assert LocalSessionStorage().list_sessions() == []


def test_s3_storage_list_sessions_paginates_and_filters_invalid_keys(tmp_path: Path) -> None:
    storage = fake_storage(tmp_path / "remote")
    storage.client = FakeS3Client(tmp_path / "remote", page_size=2)
    base = tmp_path / "remote" / "test-bucket" / "sessions"
    base.mkdir(parents=True)
    for name in [
        "api_01.zip",
        "demo_02.zip",
        "api_03.zip",
        "not_a_zip.txt",
        "bad name.zip",
        "nested/api_nested.zip",
    ]:
        target = base / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"placeholder")

    assert storage.list_sessions() == ["api_01", "api_03", "demo_02"]

    # 处理：非目标前缀键、IsTruncated 但缺 NextContinuationToken、以及客户端抛错
    class _WeirdClient:
        def __init__(self, fail: bool = False) -> None:
            self.fail = fail

        def list_objects_v2(self, **_kwargs: Any) -> dict[str, Any]:
            if self.fail:
                raise OSError("s3 down")
            return {
                "Contents": [
                    {"Key": "other/api_wrong.zip"},
                    {"Key": "sessions/api_ok.zip"},
                ],
                "IsTruncated": True,
            }

    storage.client = _WeirdClient(fail=False)
    assert storage.list_sessions() == ["api_ok"]

    storage.client = _WeirdClient(fail=True)
    with pytest.raises(RuntimeError, match="会话列表获取失败"):
        storage.list_sessions()


def test_registry_has_session_and_restore_all_from_storage(tmp_path: Path) -> None:
    storage = fake_storage(tmp_path / "remote")
    runs = tmp_path / "runs"

    # 本地非持久化后端 & limit <= 0 直接返回 0
    local_reg = SessionRegistry(runs, max_sessions=10, ttl_hours=24, storage=LocalSessionStorage())
    assert local_reg.restore_all_from_storage() == 0
    assert local_reg.has_session("../evil") is False
    assert local_reg.has_session("missing_session") is False

    # 预先同步 3 个合法会话到远端 S3
    src_reg = SessionRegistry(runs, max_sessions=10, ttl_hours=24, storage=storage)
    for sid in ("api_s1", "api_s2", "demo_s3"):
        ws = DataWorkspace(runs, session_id=sid)
        csv = ws.save_upload("data.csv", f"k,v\n{sid},1\n".encode())
        ws.load(csv)
        src_reg.create(ws)
    assert src_reg.has_session("api_s1") is True

    # 额外放一个损坏归档（缺少 input/）到远端，验证单包失败隔离
    corrupt_zip = tmp_path / "remote" / "test-bucket" / "sessions" / "api_corrupt.zip"
    with zipfile.ZipFile(corrupt_zip, "w") as zf:
        zf.writestr("session.json", b'{"id": "api_corrupt"}')

    # 清空本地 runs/ 模拟容器重启
    shutil.rmtree(runs)
    storage.client.upload_calls.clear()

    # 预置一个已存在的本地目录（有 session.json）和另一个残余空目录，验证均被安全跳过
    (runs / "api_s1" / "input").mkdir(parents=True)
    (runs / "api_s1" / "input" / "data.csv").write_text("k,v\nlocal,9\n", encoding="utf-8")
    (runs / "api_s1" / "session.json").write_text('{"id":"api_s1"}', encoding="utf-8")
    (runs / "api_preexisting_dir").mkdir(parents=True)
    (tmp_path / "remote" / "test-bucket" / "sessions" / "api_preexisting_dir.zip").write_bytes(
        corrupt_zip.read_bytes()
    )

    fresh_reg = SessionRegistry(runs, max_sessions=10, ttl_hours=24, storage=storage)
    assert fresh_reg.has_session("api_s1") is True
    assert fresh_reg.restore_all_from_storage(limit=0) == 0

    restored = fresh_reg.restore_all_from_storage(limit=10)
    # api_s2 与 demo_s3 成功恢复；api_s1 已在本地跳过；api_corrupt 与 api_preexisting_dir 隔离跳过
    assert restored == 2
    assert storage.client.upload_calls == []  # 恢复过程绝不重复回传 S3
    assert fresh_reg.get("api_s2").workspace.dataframe.iloc[0]["k"] == "api_s2"
    assert fresh_reg.get("demo_s3").workspace.dataframe.iloc[0]["k"] == "demo_s3"
    assert not (runs / "api_corrupt").exists()
    assert not list(runs.glob(".restore_*"))


def test_restore_all_from_storage_isolates_errors_and_respects_max_sessions(
    tmp_path: Path,
) -> None:
    runs = tmp_path / "runs"

    class _FlakyStorage:
        backend = "s3"
        persistent = True

        def __init__(self, fail_list: bool = False) -> None:
            self.fail_list = fail_list
            self.deleted: list[str] = []

        def list_sessions(self) -> list[str]:
            if self.fail_list:
                raise RuntimeError("list boom")
            return ["../bad", "api_missing", "api_boom", "api_good1", "api_good2"]

        def restore_session(self, session_id: str, destination: Path) -> bool:
            if session_id == "api_missing":
                return False
            if session_id == "api_boom":
                raise RuntimeError("download boom")
            (destination / "input").mkdir(parents=True, exist_ok=True)
            (destination / "input" / "a.csv").write_text("x,y\n1,2\n", encoding="utf-8")
            (destination / "session.json").write_text(
                f'{{"id": "{session_id}"}}', encoding="utf-8"
            )
            return True

        def sync_session(self, session_id: str, source: Path) -> None:
            return

        def delete_session(self, session_id: str) -> None:
            self.deleted.append(session_id)

        def healthcheck(self) -> dict[str, str | bool]:
            return {"backend": "s3", "persistent": True, "status": "ok"}

    # list_sessions 失败不抛异常，返回 0
    reg_err = SessionRegistry(runs, max_sessions=5, ttl_hours=24, storage=_FlakyStorage(fail_list=True))
    assert reg_err.restore_all_from_storage() == 0

    # max_sessions=1：跳过非法 ID / False / 异常，恢复 api_good1 后达到上限立即停止，不删远端
    flaky = _FlakyStorage(fail_list=False)
    reg_cap = SessionRegistry(runs, max_sessions=1, ttl_hours=24, storage=flaky)
    assert reg_cap.restore_all_from_storage(limit=10) == 1
    assert "api_good1" in reg_cap._items
    assert "api_good2" not in reg_cap._items
    assert flaky.deleted == []

    # restore_from_directory 在满容量时应清理被淘汰会话的远端归档
    (runs / "api_extra" / "input").mkdir(parents=True)
    (runs / "api_extra" / "input" / "a.csv").write_text("x,y\n1,2\n", encoding="utf-8")
    (runs / "api_extra" / "session.json").write_text('{"id":"api_extra"}', encoding="utf-8")
    assert reg_cap.restore_from_directory("api_extra") is not None
    assert flaky.deleted == ["api_good1"]

    # rename 之后 restore_from_directory 抛异常时，应清理无 session.json 的残留目录
    runs2 = tmp_path / "runs_cleanup_after_rename"
    flaky2 = _FlakyStorage(fail_list=False)

    def _restore_no_manifest(session_id: str, destination: Path) -> bool:
        if session_id != "api_good1":
            return False
        (destination / "input").mkdir(parents=True, exist_ok=True)
        (destination / "input" / "a.csv").write_text("x,y\n1,2\n", encoding="utf-8")
        return True

    flaky2.restore_session = _restore_no_manifest  # type: ignore[method-assign]
    reg_fail = SessionRegistry(runs2, max_sessions=5, ttl_hours=24, storage=flaky2)

    def _boom_restore(_sid: str, *, sync: bool = True) -> Any:
        raise RuntimeError("corrupt restore")

    reg_fail.restore_from_directory = _boom_restore  # type: ignore[method-assign]
    assert reg_fail.restore_all_from_storage(limit=10) == 0
    assert not (runs2 / "api_good1").exists()


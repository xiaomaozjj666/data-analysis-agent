"""预置演示会话自动导入（demo_seed.py）与 demo_* 淘汰保护单元测试。"""

from __future__ import annotations

import hashlib
import io
import json
import socket
import stat
import threading
import time
import zipfile
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from data_agent import api, demo_seed
from data_agent.config import AgentSettings
from data_agent.registry import SessionRegistry
from data_agent.storage import LocalSessionStorage
from data_agent.workspace import DataWorkspace


def _make_session_zip_bytes(
    *,
    session_id: str = "demo_01_sales",
    csv_body: str = "region,sales\nEast,100\nWest,200\n",
    include_manifest: bool = True,
    title: str | None = "电商销售演示",
    extra_files: dict[str, bytes] | None = None,
) -> tuple[bytes, str]:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("input/sales.csv", csv_body.encode("utf-8"))
        if include_manifest:
            manifest = {
                "id": session_id,
                "filename": "sales.csv",
                "title": title,
                "chat": [],
                "analysis_status": "completed",
                "artifacts": [],
                "created_at": 1700000000.0,
                "updated_at": 1700000000.0,
            }
            zf.writestr("session.json", json.dumps(manifest, ensure_ascii=False).encode("utf-8"))
        for name, data in (extra_files or {}).items():
            zf.writestr(name, data)
    raw = buf.getvalue()
    return raw, hashlib.sha256(raw).hexdigest()


def _public_dns(_host: str, port: int, *_args: Any, **_kwargs: Any) -> list[Any]:
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]


@pytest.fixture(autouse=True)
def _reset_demo_seed_state(monkeypatch: pytest.MonkeyPatch) -> None:
    demo_seed.reset_demo_seed_status()
    monkeypatch.delenv(demo_seed.DEMO_SEED_DIR_ENV, raising=False)
    monkeypatch.delenv(demo_seed.DEMO_MANIFEST_URL_ENV, raising=False)
    yield
    demo_seed.reset_demo_seed_status()


# ---------------------------------------------------------------------------
# URL & SSRF 校验
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_url",
    [
        "",
        "   ",
        "http://example.com/manifest.json",
        "file:///etc/passwd",
        "ftp://example.com/manifest.json",
        "https://user:pass@example.com/manifest.json",
        "https:///no-host.json",
        "https://127.0.0.1/manifest.json",
        "https://[::1]/manifest.json",
        "https://10.0.0.5/manifest.json",
        "https://192.168.1.10/manifest.json",
        "https://172.16.0.1/manifest.json",
        "https://169.254.169.254/latest/meta-data/",
        "https://[fe80::1]/manifest.json",
        "https://224.0.0.1/manifest.json",
        "https://0.0.0.0/manifest.json",
        "https://240.0.0.1/manifest.json",
        "https://[::ffff:127.0.0.1]/manifest.json",
        "https://[::ffff:10.0.0.1]/manifest.json",
    ],
)
def test_validate_remote_url_rejects_unsafe_schemes_and_ips(bad_url: str) -> None:
    with pytest.raises(ValueError):
        demo_seed.validate_remote_url(bad_url)


@pytest.mark.parametrize(
    "resolved_ip",
    [
        "127.0.0.1",
        "10.1.2.3",
        "172.16.5.4",
        "192.168.0.1",
        "169.254.169.254",
        "224.0.0.1",
        "0.0.0.0",
        "240.0.0.1",
        "::1",
        "fe80::1",
        "::ffff:127.0.0.1",
    ],
)
def test_validate_remote_url_rejects_dns_resolving_to_non_public_ip(
    monkeypatch: pytest.MonkeyPatch, resolved_ip: str
) -> None:
    monkeypatch.setattr(
        demo_seed.socket,
        "getaddrinfo",
        lambda host, port: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (resolved_ip, port))],
    )
    with pytest.raises(ValueError, match="blocked IP"):
        demo_seed.validate_remote_url("https://evil.example/manifest.json")


def test_validate_remote_url_rejects_dns_failure_and_empty_results(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _boom(_host: str, _port: int) -> list[Any]:
        raise socket.gaierror("resolution failed")

    monkeypatch.setattr(demo_seed.socket, "getaddrinfo", _boom)
    with pytest.raises(ValueError, match="DNS resolution failed"):
        demo_seed.validate_remote_url("https://unresolvable.invalid/m.json")

    monkeypatch.setattr(demo_seed.socket, "getaddrinfo", lambda _h, _p: [])
    with pytest.raises(ValueError, match="no addresses"):
        demo_seed.validate_remote_url("https://empty.invalid/m.json")


def test_validate_remote_url_accepts_public_https_host_and_ipv6(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        demo_seed.socket,
        "getaddrinfo",
        lambda _h, port: [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port)),
            (socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("2606:2800:220:1:248:1893:25c8:1946", port, 0, 0)),
            (socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("::ffff:93.184.216.34", port, 0, 0)),
        ],
    )
    url = "https://github.com/org/repo/releases/download/v1/demo-manifest.json"
    assert demo_seed.validate_remote_url(url) == url


# ---------------------------------------------------------------------------
# 逐跳重定向、限额与流式下载
# ---------------------------------------------------------------------------


def test_download_follows_validated_https_redirects_up_to_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(demo_seed.socket, "getaddrinfo", _public_dns)
    visited: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        visited.append(str(request.url))
        if request.url.host == "github.com":
            return httpx.Response(
                302,
                headers={
                    "Location": "https://objects.githubusercontent.com/releases/demo.zip"
                },
            )
        return httpx.Response(200, content=b"payload-bytes")

    buf = io.BytesIO()
    hasher = hashlib.sha256()
    with httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=False) as client:
        n = demo_seed._download_with_validated_redirects(
            "https://github.com/org/repo/releases/download/v1/demo.zip",
            max_bytes=1024,
            sink=buf,
            client=client,
            hasher=hasher,
        )
    assert n == len(b"payload-bytes")
    assert buf.getvalue() == b"payload-bytes"
    assert hasher.hexdigest() == hashlib.sha256(b"payload-bytes").hexdigest()
    assert len(visited) == 2


def test_download_blocks_unsafe_redirect_target_and_missing_location_and_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_dns(host: str, port: int) -> list[Any]:
        if host == "internal.local":
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("169.254.169.254", port))]
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]

    monkeypatch.setattr(demo_seed.socket, "getaddrinfo", fake_dns)

    # 1. 重定向降级到 http://
    t_http = httpx.MockTransport(
        lambda _req: httpx.Response(302, headers={"Location": "http://example.com/a.zip"})
    )
    with httpx.Client(transport=t_http, follow_redirects=False) as client:
        with pytest.raises(ValueError, match="https://"):
            demo_seed._download_with_validated_redirects(
                "https://github.com/a.zip", max_bytes=1024, sink=io.BytesIO(), client=client
            )

    # 2. 重定向指向内网 IP
    t_ssrf = httpx.MockTransport(
        lambda _req: httpx.Response(302, headers={"Location": "https://internal.local/secret"})
    )
    with httpx.Client(transport=t_ssrf, follow_redirects=False) as client:
        with pytest.raises(ValueError, match="blocked IP"):
            demo_seed._download_with_validated_redirects(
                "https://github.com/a.zip", max_bytes=1024, sink=io.BytesIO(), client=client
            )

    # 3. 缺少 Location 头
    t_noloc = httpx.MockTransport(lambda _req: httpx.Response(302))
    with httpx.Client(transport=t_noloc, follow_redirects=False) as client:
        with pytest.raises(ValueError, match="missing Location"):
            demo_seed._download_with_validated_redirects(
                "https://github.com/a.zip", max_bytes=1024, sink=io.BytesIO(), client=client
            )

    # 4. 超过 5 跳重定向
    t_loop = httpx.MockTransport(
        lambda _req: httpx.Response(302, headers={"Location": "https://github.com/next"})
    )
    with httpx.Client(transport=t_loop, follow_redirects=False) as client:
        with pytest.raises(ValueError, match="Too many HTTP redirects"):
            demo_seed._download_with_validated_redirects(
                "https://github.com/start", max_bytes=1024, sink=io.BytesIO(), client=client
            )

    # 5. 非 200 状态码
    t_404 = httpx.MockTransport(lambda _req: httpx.Response(404))
    with httpx.Client(transport=t_404, follow_redirects=False) as client:
        with pytest.raises(RuntimeError, match="HTTP 404"):
            demo_seed._download_with_validated_redirects(
                "https://github.com/missing", max_bytes=1024, sink=io.BytesIO(), client=client
            )


def test_download_enforces_content_length_and_streamed_size_limits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(demo_seed.socket, "getaddrinfo", _public_dns)

    # 声明的 Content-Length 超限
    t_cl = httpx.MockTransport(
        lambda _req: httpx.Response(200, headers={"Content-Length": "999999"}, content=b"small")
    )
    with httpx.Client(transport=t_cl, follow_redirects=False) as client:
        with pytest.raises(ValueError, match="exceeds size limit"):
            demo_seed._download_with_validated_redirects(
                "https://github.com/big", max_bytes=100, sink=io.BytesIO(), client=client
            )

    # 非数字 Content-Length 被忽略，但实际流式字节超限时依然拦截
    class _ChunkedStream(httpx.SyncByteStream):
        def __iter__(self):
            yield b""
            yield b"a" * 60
            yield b"b" * 60

    t_stream = httpx.MockTransport(
        lambda _req: httpx.Response(
            200, headers={"Content-Length": "not-a-number"}, stream=_ChunkedStream()
        )
    )
    with httpx.Client(transport=t_stream, follow_redirects=False) as client:
        with pytest.raises(ValueError, match="exceeds size limit"):
            demo_seed._download_with_validated_redirects(
                "https://github.com/stream", max_bytes=100, sink=io.BytesIO(), client=client
            )


# ---------------------------------------------------------------------------
# Manifest 解析与 ZIP 安全护栏
# ---------------------------------------------------------------------------


def test_parse_manifest_and_bundle_entry_validation() -> None:
    with pytest.raises(ValueError, match="JSON object"):
        demo_seed._parse_manifest(b"[]")
    with pytest.raises(ValueError, match="version"):
        demo_seed._parse_manifest(json.dumps({"version": 2, "bundles": []}).encode())
    with pytest.raises(ValueError, match="version"):
        demo_seed._parse_manifest(json.dumps({"version": True, "bundles": []}).encode())
    with pytest.raises(ValueError, match="must be a list"):
        demo_seed._parse_manifest(json.dumps({"version": 1, "bundles": {}}).encode())
    with pytest.raises(ValueError, match="bundle limit"):
        demo_seed._parse_manifest(
            json.dumps({"version": 1, "bundles": [{}] * (demo_seed.MAX_BUNDLES_PER_MANIFEST + 1)}).encode()
        )

    valid_sha = "a" * 64
    with pytest.raises(ValueError, match="JSON object"):
        demo_seed._parse_bundle_entry("bad", max_bundle_bytes=1000)
    with pytest.raises(ValueError, match="session_id"):
        demo_seed._parse_bundle_entry(
            {"session_id": "../evil", "url": "https://e.com/a.zip", "sha256": valid_sha},
            max_bundle_bytes=1000,
        )
    with pytest.raises(ValueError, match="Missing bundle url"):
        demo_seed._parse_bundle_entry(
            {"session_id": "demo_1", "url": "   ", "sha256": valid_sha},
            max_bundle_bytes=1000,
        )
    with pytest.raises(ValueError, match="sha256"):
        demo_seed._parse_bundle_entry(
            {"session_id": "demo_1", "url": "https://e.com/a.zip", "sha256": "short"},
            max_bundle_bytes=1000,
        )
    with pytest.raises(ValueError, match="Invalid bundle size"):
        demo_seed._parse_bundle_entry(
            {"session_id": "demo_1", "url": "https://e.com/a.zip", "sha256": valid_sha, "size": True},
            max_bundle_bytes=1000,
        )
    with pytest.raises(ValueError, match="exceeds limit"):
        demo_seed._parse_bundle_entry(
            {"session_id": "demo_1", "url": "https://e.com/a.zip", "sha256": valid_sha, "size": 5000},
            max_bundle_bytes=1000,
        )


def test_safe_extract_zip_blocks_zip_slip_symlinks_member_limit_and_zip_bomb(
    tmp_path: Path,
) -> None:
    # 1. Zip-slip
    slip = tmp_path / "slip.zip"
    with zipfile.ZipFile(slip, "w") as zf:
        zf.writestr("../escape.txt", b"boom")
    with pytest.raises(ValueError, match="unsafe path"):
        demo_seed._safe_extract_zip(slip, tmp_path / "out1")

    # 2. Symlink in zip
    sym = tmp_path / "sym.zip"
    with zipfile.ZipFile(sym, "w") as zf:
        info = zipfile.ZipInfo("link.txt")
        info.external_attr = (stat.S_IFLNK | 0o777) << 16
        zf.writestr(info, "/etc/passwd")
    with pytest.raises(ValueError, match="symlink"):
        demo_seed._safe_extract_zip(sym, tmp_path / "out2")

    # 3. Member count limit
    many = tmp_path / "many.zip"
    with zipfile.ZipFile(many, "w") as zf:
        for i in range(5):
            zf.writestr(f"f{i}.txt", b"x")
    with pytest.raises(ValueError, match="member limit"):
        demo_seed._safe_extract_zip(many, tmp_path / "out3", max_members=3)

    # 4. Declared uncompressed size limit
    big = tmp_path / "big.zip"
    with zipfile.ZipFile(big, "w") as zf:
        zf.writestr("input/dir/", b"")
        zf.writestr("input/big.csv", b"0" * 500)
    with pytest.raises(ValueError, match="uncompressed size"):
        demo_seed._safe_extract_zip(big, tmp_path / "out4", max_uncompressed=200)

    # 5. Spoofed file_size header (actual stream exceeds max_uncompressed)
    spoof = tmp_path / "spoof.zip"
    with zipfile.ZipFile(spoof, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("input/sales.csv", b"a" * 10)

    monkeypatch = pytest.MonkeyPatch()
    try:
        monkeypatch.setattr(
            zipfile.ZipFile, "open", lambda _self, _member, _mode="r": io.BytesIO(b"a" * 400)
        )
        with pytest.raises(ValueError, match="uncompressed size"):
            demo_seed._safe_extract_zip(spoof, tmp_path / "out5", max_uncompressed=100)
    finally:
        monkeypatch.undo()

    # 6. Legitimate zip with explicit directory entry extracts cleanly
    good = tmp_path / "good.zip"
    with zipfile.ZipFile(good, "w") as zf:
        zf.writestr("input/", b"")
        zf.writestr("input/sales.csv", b"a,b\n1,2\n")
    dest = tmp_path / "out6"
    demo_seed._safe_extract_zip(good, dest)
    assert (dest / "input" / "sales.csv").read_text(encoding="utf-8") == "a,b\n1,2\n"


# ---------------------------------------------------------------------------
# 本地目录自动导入与幂等性
# ---------------------------------------------------------------------------


def test_seed_from_local_directory_is_idempotent_and_handles_edge_cases(tmp_path: Path) -> None:
    runs_dir = tmp_path / "runs"
    seed_dir = tmp_path / "demos"
    seed_dir.mkdir()

    # 1. 合法归档（文件名含空格/点，自动清洗）
    raw1, _ = _make_session_zip_bytes(session_id="demo_01_ecommerce", title="电商大促复盘")
    (seed_dir / "demo 01.ecommerce.zip").write_bytes(raw1)

    # 2. 不含 session.json 的极简归档（导入后应自动补写 session.json）
    raw2, _ = _make_session_zip_bytes(session_id="demo_02_minimal", include_manifest=False)
    (seed_dir / "demo_02_minimal.zip").write_bytes(raw2)

    # 3. 伪装成 *.zip 的目录应被忽略
    (seed_dir / "not_a_file.zip").mkdir()

    registry = SessionRegistry(runs_dir, max_sessions=20, ttl_hours=24)
    status = demo_seed.seed_demo_sessions(registry, seed_dir=seed_dir)
    assert status["enabled"] is True
    assert status["status"] == "ready"
    assert sorted(status["seeded"]) == ["demo_01_ecommerce", "demo_02_minimal"]
    assert status["skipped"] == []
    assert status["failed"] == []
    assert status["last_error"] is None
    assert (runs_dir / "demo_02_minimal" / "session.json").is_file()

    # 验证数据与标题均已恢复
    rec1 = registry.get("demo_01_ecommerce")
    assert rec1.title == "电商大促复盘"
    assert len(rec1.workspace.dataframe) == 2

    # 再次运行完全幂等：跳过且绝不覆盖已修改的 session.json
    marker = runs_dir / "demo_01_ecommerce" / "custom_marker.txt"
    marker.write_text("keep-me", encoding="utf-8")
    status2 = demo_seed.seed_demo_sessions(registry, seed_dir=seed_dir)
    assert status2["status"] == "ready"
    assert status2["seeded"] == []
    assert sorted(status2["skipped"]) == ["demo_01_ecommerce", "demo_02_minimal"]
    assert marker.read_text(encoding="utf-8") == "keep-me"

    # 新建空内存注册表（模拟进程重启但磁盘仍在），凭借磁盘 session.json 仍幂等跳过
    registry2 = SessionRegistry(runs_dir, max_sessions=20, ttl_hours=24)
    status3 = demo_seed.seed_demo_sessions(registry2, seed_dir=seed_dir)
    assert status3["seeded"] == []
    assert sorted(status3["skipped"]) == ["demo_01_ecommerce", "demo_02_minimal"]


def test_seed_from_local_directory_handles_missing_dir_oversized_invalid_and_partial(
    tmp_path: Path,
) -> None:
    runs_dir = tmp_path / "runs"
    registry = SessionRegistry(runs_dir, max_sessions=20, ttl_hours=24)

    # 不存在的目录 -> error
    missing_status = demo_seed.seed_demo_sessions(registry, seed_dir=tmp_path / "nope")
    assert missing_status["status"] == "error"
    assert missing_status["failed"] == ["seed_dir"]
    assert missing_status["last_error"] is not None

    # 混合目录：1 合法 + 1 损坏（无 input/）+ 1 无法清洗文件名 + 1 超大
    seed_dir = tmp_path / "mixed"
    seed_dir.mkdir()
    good_bytes, _ = _make_session_zip_bytes(session_id="demo_good")
    (seed_dir / "demo_good.zip").write_bytes(good_bytes)
    bad_buf = io.BytesIO()
    with zipfile.ZipFile(bad_buf, "w") as zf:
        zf.writestr("session.json", b'{"id": "demo_no_input"}')
    (seed_dir / "demo_no_input.zip").write_bytes(bad_buf.getvalue())
    (seed_dir / "!!!.zip").write_bytes(good_bytes)
    (seed_dir / "demo_too_big.zip").write_bytes(b"x" * 2000)

    # 预占一个无 session.json 的同名目录（测试 _install_archive 的并发非破坏跳过路径）
    (runs_dir / "demo_occupied").mkdir(parents=True)
    (seed_dir / "demo_occupied.zip").write_bytes(good_bytes)

    status = demo_seed.seed_demo_sessions(
        registry, seed_dir=seed_dir, max_bundle_bytes=1500
    )
    assert status["status"] == "partial"
    assert status["seeded"] == ["demo_good"]
    assert status["skipped"] == ["demo_occupied"]
    assert set(status["failed"]) == {"demo_no_input", "!!!", "demo_too_big"}
    # 失败归档不留残骸目录
    assert not (runs_dir / "demo_no_input").exists()
    assert not list(runs_dir.glob(".seed_*"))


def test_install_archive_rejects_path_traversal_session_id(tmp_path: Path) -> None:
    runs_dir = tmp_path / "runs"
    registry = SessionRegistry(runs_dir, max_sessions=10, ttl_hours=24)
    good_zip = tmp_path / "ok.zip"
    good_zip.write_bytes(_make_session_zip_bytes()[0])
    with pytest.raises(ValueError, match="Unsafe target"):
        demo_seed._install_archive(registry, "../escape", good_zip)
    assert demo_seed._install_archive(registry, "demo_direct", good_zip) is True
    assert demo_seed._install_archive(registry, "demo_direct", good_zip) is False


# ---------------------------------------------------------------------------
# 远端 HTTPS 清单自动导入（含重定向 + SHA-256 + 隔离容错）
# ---------------------------------------------------------------------------


def test_seed_from_remote_manifest_with_redirect_and_sha256(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(demo_seed.socket, "getaddrinfo", _public_dns)
    runs_dir = tmp_path / "runs"
    registry = SessionRegistry(runs_dir, max_sessions=20, ttl_hours=24)

    zip1, sha1 = _make_session_zip_bytes(session_id="demo_01_ecommerce", title="电商演示")
    zip2, sha2 = _make_session_zip_bytes(session_id="demo_02_finance", title="财务演示")
    manifest = {
        "version": 1,
        "bundles": [
            {
                "session_id": "demo_01_ecommerce",
                "url": "https://github.com/org/repo/releases/download/v1/demo_01.zip",
                "sha256": sha1,
                "size": len(zip1),
            },
            {
                "session_id": "demo_02_finance",
                "url": "https://github.com/org/repo/releases/download/v1/demo_02.zip",
                "sha256": sha2.upper(),
                "size": len(zip2),
            },
        ],
    }

    bundle_downloads = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal bundle_downloads
        url = str(request.url)
        if url.endswith("demo-manifest.json"):
            return httpx.Response(200, json=manifest)
        if url == "https://github.com/org/repo/releases/download/v1/demo_01.zip":
            return httpx.Response(
                302,
                headers={"Location": "https://objects.githubusercontent.com/b/demo_01.zip"},
            )
        if url == "https://objects.githubusercontent.com/b/demo_01.zip":
            bundle_downloads += 1
            return httpx.Response(200, content=zip1)
        if url == "https://github.com/org/repo/releases/download/v1/demo_02.zip":
            bundle_downloads += 1
            return httpx.Response(200, content=zip2)
        return httpx.Response(404)

    with httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=False) as client:
        status = demo_seed.seed_demo_sessions(
            registry,
            manifest_url="https://github.com/org/repo/releases/download/v1/demo-manifest.json",
            client=client,
        )
        assert status["enabled"] is True
        assert status["status"] == "ready"
        assert status["seeded"] == ["demo_01_ecommerce", "demo_02_finance"]
        assert status["skipped"] == []
        assert status["failed"] == []
        assert bundle_downloads == 2
        assert not list(runs_dir.glob(".demo_*.zip"))

        # 二次运行完全幂等：不重复下载任何 bundle，且磁盘已写入 .demo_sha256 标记
        assert (runs_dir / "demo_01_ecommerce" / demo_seed.DEMO_SHA256_MARKER).read_text(
            encoding="utf-8"
        ).strip() == sha1
        status2 = demo_seed.seed_demo_sessions(
            registry,
            manifest_url="https://github.com/org/repo/releases/download/v1/demo-manifest.json",
            client=client,
        )
        assert status2["status"] == "ready"
        assert status2["seeded"] == []
        assert status2["skipped"] == ["demo_01_ecommerce", "demo_02_finance"]
        assert bundle_downloads == 2


def test_seed_from_remote_manifest_auto_upgrades_stale_demo_and_rolls_back_on_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(demo_seed.socket, "getaddrinfo", _public_dns)
    runs_dir = tmp_path / "runs"
    registry = SessionRegistry(runs_dir, max_sessions=20, ttl_hours=24)

    # 1. 模拟旧版持久化磁盘中已存在的 demo_* 会话（无 .demo_sha256 标记 + 旧标题/旧产物）
    old_zip, _ = _make_session_zip_bytes(
        session_id="demo_01_ecommerce",
        title="旧版电商演示",
        extra_files={"artifacts/old_chart.html": b"<html>old</html>"},
    )
    old_archive = tmp_path / "old.zip"
    old_archive.write_bytes(old_zip)
    assert demo_seed._install_archive(registry, "demo_01_ecommerce", old_archive) is True
    assert not (runs_dir / "demo_01_ecommerce" / demo_seed.DEMO_SHA256_MARKER).exists()

    # 2. 同时准备一个非 demo_* 用户会话与一个运行中的 demo_* 会话，确认绝不被覆盖
    user_zip, _ = _make_session_zip_bytes(session_id="user_custom_01", title="用户真实会话")
    user_archive = tmp_path / "user.zip"
    user_archive.write_bytes(user_zip)
    assert demo_seed._install_archive(registry, "user_custom_01", user_archive) is True

    running_zip, _ = _make_session_zip_bytes(session_id="demo_02_busy", title="运行中旧演示")
    running_archive = tmp_path / "busy.zip"
    running_archive.write_bytes(running_zip)
    assert demo_seed._install_archive(registry, "demo_02_busy", running_archive) is True
    busy_rec = registry.get("demo_02_busy")
    busy_rec.run_lock.acquire()

    # 3. 远端发布新版 demo_01（SHA 变化）、尝试覆盖 user_custom_01 与 demo_02_busy
    new_zip, new_sha = _make_session_zip_bytes(
        session_id="demo_01_ecommerce",
        title="新版大厂配色演示",
        extra_files={"artifacts/new_chart.html": b"<html>new</html>"},
    )
    new_busy_zip, new_busy_sha = _make_session_zip_bytes(
        session_id="demo_02_busy", title="不应覆盖运行中会话"
    )
    manifest_v2 = {
        "version": 1,
        "bundles": [
            {
                "session_id": "demo_01_ecommerce",
                "url": "https://cdn.example/demo_01_v2.zip",
                "sha256": new_sha,
                "size": len(new_zip),
            },
            {
                "session_id": "user_custom_01",
                "url": "https://cdn.example/demo_01_v2.zip",
                "sha256": new_sha,
                "size": len(new_zip),
            },
            {
                "session_id": "demo_02_busy",
                "url": "https://cdn.example/demo_02_v2.zip",
                "sha256": new_busy_sha,
                "size": len(new_busy_zip),
            },
        ],
    }

    def handler_v2(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.endswith("manifest.json"):
            return httpx.Response(200, json=manifest_v2)
        if url.endswith("demo_01_v2.zip"):
            return httpx.Response(200, content=new_zip)
        if url.endswith("demo_02_v2.zip"):
            return httpx.Response(200, content=new_busy_zip)
        return httpx.Response(404)

    try:
        with httpx.Client(transport=httpx.MockTransport(handler_v2), follow_redirects=False) as client:
            status = demo_seed.seed_demo_sessions(
                registry, manifest_url="https://cdn.example/manifest.json", client=client
            )
    finally:
        busy_rec.run_lock.release()

    assert status["status"] == "ready"
    assert status["seeded"] == ["demo_01_ecommerce"]
    assert status["skipped"] == ["user_custom_01", "demo_02_busy"]
    assert registry.get("demo_01_ecommerce").title == "新版大厂配色演示"
    assert (runs_dir / "demo_01_ecommerce" / "artifacts" / "new_chart.html").is_file()
    assert not (runs_dir / "demo_01_ecommerce" / "artifacts" / "old_chart.html").exists()
    assert (runs_dir / "demo_01_ecommerce" / demo_seed.DEMO_SHA256_MARKER).read_text(
        encoding="utf-8"
    ).strip() == new_sha
    assert registry.get("user_custom_01").title == "用户真实会话"
    assert registry.get("demo_02_busy").title == "运行中旧演示"
    assert not list(runs_dir.glob(".seed_*"))

    # 4. 升级包损坏（缺少 input/）时自动回滚，已安装的 v2 演示保持完好无损
    broken_buf = io.BytesIO()
    with zipfile.ZipFile(broken_buf, "w") as zf:
        zf.writestr("session.json", b'{"id": "demo_01_ecommerce"}')
    broken_zip = broken_buf.getvalue()
    broken_sha = hashlib.sha256(broken_zip).hexdigest()
    manifest_v3_broken = {
        "version": 1,
        "bundles": [
            {
                "session_id": "demo_01_ecommerce",
                "url": "https://cdn.example/demo_01_broken.zip",
                "sha256": broken_sha,
                "size": len(broken_zip),
            }
        ],
    }

    def handler_v3(request: httpx.Request) -> httpx.Response:
        if str(request.url).endswith("manifest.json"):
            return httpx.Response(200, json=manifest_v3_broken)
        return httpx.Response(200, content=broken_zip)

    with httpx.Client(transport=httpx.MockTransport(handler_v3), follow_redirects=False) as client:
        status_broken = demo_seed.seed_demo_sessions(
            registry, manifest_url="https://cdn.example/manifest.json", client=client
        )

    assert status_broken["status"] == "error"
    assert status_broken["failed"] == ["demo_01_ecommerce"]
    assert registry.get("demo_01_ecommerce").title == "新版大厂配色演示"
    assert (runs_dir / "demo_01_ecommerce" / "artifacts" / "new_chart.html").is_file()
    assert (runs_dir / "demo_01_ecommerce" / demo_seed.DEMO_SHA256_MARKER).read_text(
        encoding="utf-8"
    ).strip() == new_sha
    assert not list(runs_dir.glob(".seed_*"))


def test_seed_from_remote_manifest_handles_sha256_mismatch_size_mismatch_and_manifest_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(demo_seed.socket, "getaddrinfo", _public_dns)
    runs_dir = tmp_path / "runs"
    registry = SessionRegistry(runs_dir, max_sessions=20, ttl_hours=24)

    good_zip, good_sha = _make_session_zip_bytes(session_id="demo_ok")
    manifest = {
        "version": 1,
        "bundles": [
            {
                "session_id": "demo_ok",
                "url": "https://cdn.example/demo_ok.zip",
                "sha256": good_sha,
                "size": len(good_zip),
            },
            {
                "session_id": "demo_bad_sha",
                "url": "https://cdn.example/demo_bad_sha.zip",
                "sha256": "0" * 64,
            },
            {
                "session_id": "demo_bad_size",
                "url": "https://cdn.example/demo_ok.zip",
                "sha256": good_sha,
                "size": len(good_zip) + 10,
            },
            "not-an-object",
            {
                "session_id": "demo_occupied_remote",
                "url": "https://cdn.example/demo_ok.zip",
                "sha256": good_sha,
            },
        ],
    }
    (runs_dir / "demo_occupied_remote").mkdir(parents=True)

    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url).endswith("manifest.json"):
            return httpx.Response(200, json=manifest)
        return httpx.Response(200, content=good_zip)

    with httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=False) as client:
        status = demo_seed.seed_demo_sessions(
            registry, manifest_url="https://cdn.example/manifest.json", client=client
        )
    assert status["status"] == "partial"
    assert status["seeded"] == ["demo_ok"]
    assert status["skipped"] == ["demo_occupied_remote"]
    assert set(status["failed"]) == {"demo_bad_sha", "demo_bad_size", "bundle_3"}
    # SHA-256 不匹配的临时压缩包必须被删除
    assert not list(runs_dir.glob(".demo_*.zip"))
    assert not (runs_dir / "demo_bad_sha").exists()

    # Manifest 获取失败 -> error（且自行创建并关闭默认 client 路径也被覆盖）
    status_err = demo_seed.seed_demo_sessions(
        registry, manifest_url="http://insecure.example/manifest.json"
    )
    assert status_err["status"] == "error"
    assert status_err["failed"] == ["manifest"]


def test_seed_disabled_when_neither_source_configured(tmp_path: Path) -> None:
    registry = SessionRegistry(tmp_path / "runs", max_sessions=10, ttl_hours=24)
    status = demo_seed.seed_demo_sessions(registry)
    assert status == {
        "enabled": False,
        "status": "disabled",
        "seeded": [],
        "skipped": [],
        "failed": [],
        "last_error": None,
    }


# ---------------------------------------------------------------------------
# /api/health 与 lifespan 启动钩子
# ---------------------------------------------------------------------------


def test_health_exposes_demo_seed_status_and_bootstrap_lifespan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runs_dir = tmp_path / "runs"
    settings = AgentSettings(
        api_key="test-key",
        runs_dir=runs_dir,
        rate_limit_per_minute=1000,
        session_ttl_hours=24,
        max_active_sessions=20,
    )
    reg = SessionRegistry(runs_dir, 20, 24, storage=LocalSessionStorage())
    monkeypatch.setattr(api, "bootstrap_settings", settings)
    monkeypatch.setattr(api, "registry", reg)
    monkeypatch.setattr(api, "session_storage", LocalSessionStorage())
    monkeypatch.setattr(api, "_warm_chart_bundles", lambda: None)
    api.request_buckets.clear()

    # 未配置时：lifespan 不启动后台线程，/api/health 返回 disabled
    with TestClient(api.app) as client:
        resp = client.get("/api/health")
        assert resp.status_code == 200
        body = resp.json()
        assert body["demo_seed"]["enabled"] is False
        assert body["demo_seed"]["status"] == "disabled"

    # 配置本地 seed_dir + 持久化存储时：先 restore_all_from_storage 再 seed_demo_sessions
    seed_dir = tmp_path / "seed_demos"
    seed_dir.mkdir()
    (seed_dir / "demo_startup.zip").write_bytes(
        _make_session_zip_bytes(session_id="demo_startup")[0]
    )
    order: list[str] = []
    done = threading.Event()

    class _FakePersistentStorage(LocalSessionStorage):
        backend = "s3"
        persistent = True

    monkeypatch.setattr(api, "session_storage", _FakePersistentStorage())
    monkeypatch.setenv(demo_seed.DEMO_SEED_DIR_ENV, str(seed_dir))

    orig_restore_all = reg.restore_all_from_storage
    orig_seed = demo_seed.seed_demo_sessions

    def _spy_restore_all(limit: int = 100) -> int:
        order.append("restore")
        return orig_restore_all(limit=limit)

    def _spy_seed(target_reg: SessionRegistry, **kwargs: Any) -> dict[str, Any]:
        order.append("seed")
        result = orig_seed(target_reg, **kwargs)
        done.set()
        return result

    monkeypatch.setattr(reg, "restore_all_from_storage", _spy_restore_all)
    monkeypatch.setattr(demo_seed, "seed_demo_sessions", _spy_seed)

    with TestClient(api.app) as client:
        assert done.wait(timeout=5.0)
        resp2 = client.get("/api/health")
        assert resp2.status_code == 200
        seed_info = resp2.json()["demo_seed"]
        assert seed_info["enabled"] is True
        assert seed_info["status"] == "ready"
        assert seed_info["seeded"] == ["demo_startup"]
    assert order == ["restore", "seed"]


# ---------------------------------------------------------------------------
# demo_* 会话的 TTL 与 LRU 容量淘汰保护
# ---------------------------------------------------------------------------


def test_demo_sessions_protected_from_ttl_and_lru_eviction(tmp_path: Path) -> None:
    runs_dir = tmp_path / "runs"
    registry = SessionRegistry(runs_dir, max_sessions=2, ttl_hours=24)

    def _add(sid: str) -> None:
        ws = DataWorkspace(runs_dir, session_id=sid)
        src = ws.save_upload("data.csv", b"a,b\n1,2\n")
        ws.load(src)
        registry.create(ws)

    _add("demo_01_protected")
    _add("api_user_01")

    # 1. TTL 过期：api_user_01 被淘汰并清理磁盘，demo_01_protected 保留在内存与磁盘
    registry.ttl_seconds = 0
    registry._items["demo_01_protected"].last_access -= 100
    registry._items["api_user_01"].last_access -= 100
    with registry._lock:
        removed = registry._prune_locked()
    assert removed == ["api_user_01"]
    assert "demo_01_protected" in registry._items
    assert (runs_dir / "demo_01_protected" / "session.json").is_file()
    assert not (runs_dir / "api_user_01").exists()

    # 2. 容量淘汰：demo 更早访问，但新建会话时优先淘汰非 demo 会话
    registry.ttl_seconds = 24 * 3600
    registry._items["demo_01_protected"].last_access = time.monotonic() - 1000
    _add("api_user_02")
    _add("api_user_03")
    assert "demo_01_protected" in registry._items
    assert "api_user_02" not in registry._items
    assert "api_user_03" in registry._items

    # 3. 极端情况：当 max_sessions 仅能容下 1 个会话且内存全是 demo 时，
    # 仅从内存卸载旧 demo，不删磁盘目录，仍可从 list_recent / get 透明恢复
    registry.max_sessions = 1
    _add("demo_02_protected")
    assert len(registry._items) == 1
    assert "demo_01_protected" not in registry._items
    assert (runs_dir / "demo_01_protected" / "session.json").is_file()
    listed_ids = {item["id"] for item in registry.list_recent(limit=10)}
    assert {"demo_01_protected", "demo_02_protected"} <= listed_ids
    restored = registry.get("demo_01_protected")
    assert len(restored.workspace.dataframe) == 1


# ---------------------------------------------------------------------------
# 重试、增量状态与并发无锁阻塞回归测试
# ---------------------------------------------------------------------------


def test_seed_from_remote_manifest_retries_transient_timeouts_and_502_and_reports_progress(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(demo_seed.socket, "getaddrinfo", _public_dns)
    runs_dir = tmp_path / "runs"
    registry = SessionRegistry(runs_dir, max_sessions=20, ttl_hours=24)

    zip1, sha1 = _make_session_zip_bytes(session_id="demo_retry_1", title="重试演示1")
    zip2, sha2 = _make_session_zip_bytes(session_id="demo_retry_2", title="重试演示2")
    manifest = {
        "version": 1,
        "bundles": [
            {
                "session_id": "demo_retry_1",
                "url": "https://cdn.example/demo_retry_1.zip",
                "sha256": sha1,
                "size": len(zip1),
            },
            {
                "session_id": "demo_retry_2",
                "url": "https://cdn.example/demo_retry_2.zip",
                "sha256": sha2,
                "size": len(zip2),
            },
        ],
    }

    counts = {"manifest": 0, "b1": 0, "b2": 0}
    mid_status: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.endswith("manifest.json"):
            counts["manifest"] += 1
            if counts["manifest"] == 1:
                raise httpx.ReadTimeout("timed out")
            if counts["manifest"] == 2:
                return httpx.Response(502, text="<html><body>502 Bad Gateway</body></html>")
            return httpx.Response(200, json=manifest)
        if url.endswith("demo_retry_1.zip"):
            counts["b1"] += 1
            if counts["b1"] == 1:
                return httpx.Response(503, text="Service Unavailable")
            return httpx.Response(200, content=zip1)
        if url.endswith("demo_retry_2.zip"):
            # 到第 2 个包时，/api/health 应已能观测到第 1 个包已完成（增量更新）
            if not mid_status:
                mid_status.update(demo_seed.get_demo_seed_status())
            counts["b2"] += 1
            return httpx.Response(200, content=zip2)
        return httpx.Response(404)

    with httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=False) as client:
        status = demo_seed.seed_demo_sessions(
            registry,
            manifest_url="https://cdn.example/manifest.json",
            client=client,
            max_retries=2,
            retry_backoff_seconds=0.0,
        )

    assert status["status"] == "ready"
    assert status["seeded"] == ["demo_retry_1", "demo_retry_2"]
    assert counts == {"manifest": 3, "b1": 2, "b2": 1}
    assert mid_status["status"] == "running"
    assert mid_status["seeded"] == ["demo_retry_1"]


def test_registry_get_does_not_hold_global_lock_during_disk_restore(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """慢会话首次从磁盘恢复时，不应阻塞其他会话的 get 或 list_recent。"""
    runs_dir = tmp_path / "runs"
    seed_reg = SessionRegistry(runs_dir, max_sessions=20, ttl_hours=24)
    for sid in ("demo_slow", "demo_fast"):
        ws = DataWorkspace(runs_dir, session_id=sid)
        src = ws.save_upload("data.csv", b"a,b\n1,2\n")
        ws.load(src)
        seed_reg.create(ws)

    # 新注册表模拟重启后冷加载
    reg = SessionRegistry(runs_dir, max_sessions=20, ttl_hours=24)
    entered = threading.Event()
    release = threading.Event()
    orig_load = reg._load_session_from_disk

    def _gated_load(session_id: str) -> Any:
        if session_id == "demo_slow":
            entered.set()
            assert release.wait(timeout=5.0)
        return orig_load(session_id)

    monkeypatch.setattr(reg, "_load_session_from_disk", _gated_load)

    slow_done = threading.Event()
    slow_errors: list[Exception] = []

    def _worker() -> None:
        try:
            reg.get("demo_slow")
        except Exception as exc:  # noqa: BLE001
            slow_errors.append(exc)
        finally:
            slow_done.set()

    thread = threading.Thread(target=_worker, daemon=True)
    thread.start()
    try:
        assert entered.wait(timeout=5.0)
        # 在 demo_slow 卡在磁盘恢复期间，demo_fast 与 list_recent 必须立即返回
        fast_record = reg.get("demo_fast")
        assert len(fast_record.workspace.dataframe) == 1
        listed = {item["id"] for item in reg.list_recent(limit=10)}
        assert {"demo_slow", "demo_fast"} <= listed
    finally:
        release.set()
        thread.join(timeout=5.0)
    assert slow_done.is_set()
    assert not slow_errors


def test_demo_upgrade_swap_never_returns_404_to_concurrent_get(tmp_path: Path) -> None:
    """demo_* 原子升级替换期间，并发 get() 不应撞见空目录返回 404。"""
    runs_dir = tmp_path / "runs"
    reg = SessionRegistry(runs_dir, max_sessions=20, ttl_hours=24)

    old_zip, old_sha = _make_session_zip_bytes(session_id="demo_race", title="旧版本")
    new_zip, new_sha = _make_session_zip_bytes(session_id="demo_race", title="新版本")
    old_path = tmp_path / "old.zip"
    new_path = tmp_path / "new.zip"
    old_path.write_bytes(old_zip)
    new_path.write_bytes(new_zip)

    assert demo_seed._install_archive(reg, "demo_race", old_path, expected_sha256=old_sha) is True

    stop = threading.Event()
    errors: list[Exception] = []

    def _reader() -> None:
        while not stop.is_set():
            try:
                rec = reg.get("demo_race")
                assert rec.title in {"旧版本", "新版本"}
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)
                return

    reader = threading.Thread(target=_reader, daemon=True)
    reader.start()
    try:
        for _ in range(5):
            assert (
                demo_seed._install_archive(
                    reg,
                    "demo_race",
                    new_path,
                    expected_sha256=new_sha,
                    replace_existing=True,
                )
                is True
            )
    finally:
        stop.set()
        reader.join(timeout=5.0)

    assert not errors
    assert reg.get("demo_race").title == "新版本"

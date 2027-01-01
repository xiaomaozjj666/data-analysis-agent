"""公共图表库缓存分发（/chart-bundles/）与预览 external_bundles=1 回归测试。"""

from __future__ import annotations

import gzip
from pathlib import Path

from fastapi.testclient import TestClient

from data_agent import api
from data_agent.routers._artifacts import bundle as bundle_mod
from data_agent.routers._artifacts.cache import _prepared_previews, _prepared_previews_gzip


def _make_session_with_html(client: TestClient, html_name: str, html_body: str) -> str:
    created = client.post(
        "/api/sessions",
        files={"file": ("demo.csv", b"a,b\n1,2\n3,4\n", "text/csv")},
    )
    assert created.status_code == 201
    sid = str(created.json()["id"])
    record = api.registry.get(sid)
    html_path = record.workspace.artifacts_dir / html_name
    html_path.write_text(html_body, encoding="utf-8")
    record.workspace.register_artifact(html_path, "visualization", "demo chart")
    return sid


def test_chart_bundle_endpoint_serves_allowlisted_plotly_and_rejects_others(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(api, "registry", api.SessionRegistry(tmp_path, max_sessions=20, ttl_hours=24))
    monkeypatch.setenv("APP_ACCESS_TOKEN", "secret-token-for-bundle-test")
    _prepared_previews.clear()
    _prepared_previews_gzip.clear()
    client = TestClient(api.app)

    # 非白名单与嵌套路径一律 404（绝不回退 SPA index.html，即便带合法令牌）
    for bad in ("secret.js", "sub/secret.js", "app.js"):
        res = client.get(
            f"/chart-bundles/{bad}",
            headers={"X-App-Token": "secret-token-for-bundle-test"},
        )
        assert res.status_code == 404

    # 白名单 plotly.min.js 无需令牌即可被 opaque-origin sandbox iframe 加载，并支持 ETag/immutable
    res = client.get("/chart-bundles/plotly.min.js", headers={"Accept-Encoding": "gzip"})
    assert res.status_code == 200
    assert "javascript" in res.headers["content-type"]
    assert res.headers["access-control-allow-origin"] == "*"
    assert res.headers["cross-origin-resource-policy"] == "cross-origin"
    assert "max-age=86400" in res.headers["cache-control"]
    etag = res.headers["etag"]
    assert etag and len(res.content) > 100_000

    ver = etag.strip('"')
    res_imm = client.get(
        f"/chart-bundles/plotly.min.js?v={ver}",
        headers={"Accept-Encoding": "identity"},
    )
    assert res_imm.status_code == 200
    assert "immutable" in res_imm.headers["cache-control"]
    assert "max-age=31536000" in res_imm.headers["cache-control"]
    assert "content-encoding" not in res_imm.headers

    res_304 = client.get(
        f"/chart-bundles/plotly.min.js?v={ver}",
        headers={"If-None-Match": etag},
    )
    assert res_304.status_code == 304

    # 找不到目标 bundle 文件时返回 404
    monkeypatch.setattr(api.artifacts_router if hasattr(api, "artifacts_router") else bundle_mod, "_resolve_chart_bundle_path", lambda *_a, **_kw: None)
    monkeypatch.setattr(
        "data_agent.routers.artifacts._resolve_chart_bundle_path",
        lambda *_a, **_kw: None,
    )
    assert client.get("/chart-bundles/echarts.min.js").status_code == 404


def test_preview_external_bundles_rewrites_plotly_echarts_and_gl_with_csp(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(api, "registry", api.SessionRegistry(tmp_path, max_sessions=20, ttl_hours=24))
    monkeypatch.delenv("APP_ACCESS_TOKEN", raising=False)
    monkeypatch.delenv("APP_VIEWER_TOKEN", raising=False)
    monkeypatch.delenv("DATA_AGENT_BUNDLE_CACHE_DIR", raising=False)
    _prepared_previews.clear()
    _prepared_previews_gzip.clear()
    client = TestClient(api.app)

    # 在共享缓存预置 echarts 与 echarts-gl 模拟库（> 1024 B）
    shared_dir = tmp_path / "_bundles"
    shared_dir.mkdir(parents=True, exist_ok=True)
    (shared_dir / "echarts.min.js").write_text("/*echarts*/" + "a" * 2048, encoding="utf-8")
    (shared_dir / "echarts-gl.min.js").write_text("/*echarts-gl*/" + "b" * 2048, encoding="utf-8")

    plotly_html = (
        "<!doctype html><html><head><title>t</title>"
        '<script src="plotly.min.js"></script></head>'
        '<body><div class="plotly-graph-div"></div><script>Plotly.newPlot();</script></body></html>'
    )
    sid = _make_session_with_html(client, "01_test.html", plotly_html)
    record = api.registry.get(sid)
    record.workspace.ensure_plotly_bundle()

    # 默认 preview 保持 100% 内联自包含（向后兼容）
    res_inline = client.get(f"/api/sessions/{sid}/artifacts/01_test.html/preview")
    assert res_inline.status_code == 200
    assert len(res_inline.text) > 1_000_000
    assert "/chart-bundles/plotly.min.js" not in res_inline.text

    # external_bundles=1 返回轻量 HTML（< 20KB），自动识别反代 HTTPS + 放行对应 CSP script-src
    res_ext = client.get(
        f"/api/sessions/{sid}/artifacts/01_test.html/preview?external_bundles=1",
        headers={"Host": "jjz68.cn", "X-Forwarded-Proto": "https", "Accept-Encoding": "gzip"},
    )
    assert res_ext.status_code == 200
    assert len(res_ext.text) < 20_000
    assert 'src="https://jjz68.cn/chart-bundles/plotly.min.js?v=' in res_ext.text
    assert "script-src 'unsafe-inline' 'unsafe-eval' https://jjz68.cn/chart-bundles/" in res_ext.text
    assert "connect-src 'none'" in res_ext.text
    assert res_ext.headers["etag"] != res_inline.headers["etag"]

    # 第二次带 ETag 命中 304；不带 ETag 命中预压缩缓存
    res_ext_cached = client.get(
        f"/api/sessions/{sid}/artifacts/01_test.html/preview?external_bundles=1",
        headers={"Host": "jjz68.cn", "X-Forwarded-Proto": "https", "Accept-Encoding": "gzip"},
    )
    assert res_ext_cached.status_code == 200
    assert res_ext_cached.text == res_ext.text
    res_ext_304 = client.get(
        f"/api/sessions/{sid}/artifacts/01_test.html/preview?external_bundles=1",
        headers={
            "Host": "jjz68.cn",
            "X-Forwarded-Proto": "https",
            "If-None-Match": res_ext.headers["etag"],
        },
    )
    assert res_ext_304.status_code == 304

    # ECharts + ECharts-GL 3D 图同时改写为可缓存 /chart-bundles/ 地址
    ec_html = (
        "<!doctype html><html><head><title>3d</title>"
        '<script src="echarts.min.js"></script>'
        '<script src="echarts-gl.min.js"></script></head>'
        '<body><div id="chart"></div><script>echarts.init(chart);</script></body></html>'
    )
    ec_path = record.workspace.artifacts_dir / "02_gl.html"
    ec_path.write_text(ec_html, encoding="utf-8")
    record.workspace.register_artifact(ec_path, "visualization", "3d chart")
    res_ec = client.get(
        f"/api/sessions/{sid}/artifacts/02_gl.html/preview?external_bundles=1",
        headers={"Host": "127.0.0.1:8000"},
    )
    assert res_ec.status_code == 200
    assert 'src="http://127.0.0.1:8000/chart-bundles/echarts.min.js?v=' in res_ec.text
    assert 'src="http://127.0.0.1:8000/chart-bundles/echarts-gl.min.js?v=' in res_ec.text

    # 恶意 Host 头（含空白/分号注入尝试）被拒绝，自动安全回退内联模式
    res_bad_host = client.get(
        f"/api/sessions/{sid}/artifacts/01_test.html/preview?external_bundles=1",
        headers={"X-Forwarded-Host": "evil.com; script-src *"},
    )
    assert res_bad_host.status_code == 200
    assert "evil.com" not in res_bad_host.text
    assert len(res_bad_host.text) > 1_000_000


def test_bundle_helpers_fallback_cache_eviction_and_oserror(
    tmp_path: Path, monkeypatch
) -> None:
    # 非白名单直接返回 None
    assert bundle_mod._resolve_chart_bundle_path("unknown.js", tmp_path) is None

    # 共享缓存命中 echarts / echarts-gl；缺少本地文件且无 node_modules 时返回 None
    shared = tmp_path / "_bundles"
    shared.mkdir()
    ec_file = shared / "echarts.min.js"
    ec_file.write_text("x" * 2048, encoding="utf-8")
    monkeypatch.delenv("DATA_AGENT_BUNDLE_CACHE_DIR", raising=False)
    assert bundle_mod._resolve_chart_bundle_path("echarts.min.js", tmp_path) == ec_file
    monkeypatch.setattr(bundle_mod, "_REPO_ROOT", tmp_path / "empty_repo")
    assert bundle_mod._resolve_chart_bundle_path("echarts-gl.min.js", tmp_path) is None

    # gzip 缓存命中、缺失文件 OSError 兜底、LRU 淘汰与版本缓存清理
    bundle_mod._BUNDLE_GZIP_CACHE.clear()
    bundle_mod._BUNDLE_VERSION_CACHE.clear()
    missing = tmp_path / "missing.js"
    assert bundle_mod._read_bundle_gzip_cached(missing) is None
    gz1 = bundle_mod._read_bundle_gzip_cached(ec_file)
    assert gz1 is not None and gzip.decompress(gz1) == b"x" * 2048
    assert bundle_mod._read_bundle_gzip_cached(ec_file) == gz1

    # 触发版本缓存与 gzip 缓存淘汰上限
    for idx in range(bundle_mod._BUNDLE_CACHE_MAX * 2 + 2):
        f = tmp_path / f"b_{idx}.js"
        f.write_text(f"/*{idx}*/" + "z" * 1200, encoding="utf-8")
        assert len(bundle_mod._bundle_version_tag(f)) == 12
        assert bundle_mod._read_bundle_gzip_cached(f) is not None
    assert len(bundle_mod._BUNDLE_GZIP_CACHE) <= bundle_mod._BUNDLE_CACHE_MAX

    # _rewrite_bundles_to_external 在 bundle 不可解析时安全回退内联路径
    from data_agent.registry import SessionRecord
    from data_agent.workspace import DataWorkspace

    ws = DataWorkspace(tmp_path / "runs", session_id="s_fb")
    (ws.artifacts_dir / "plotly.min.js").write_text("/*inline-plotly*/", encoding="utf-8")
    (ws.artifacts_dir / "echarts.min.js").write_text("/*inline-ec*/", encoding="utf-8")
    (ws.artifacts_dir / "echarts-gl.min.js").write_text("/*inline-gl*/", encoding="utf-8")
    rec = SessionRecord(ws)
    monkeypatch.setattr(bundle_mod, "_resolve_chart_bundle_path", lambda *_a, **_kw: None)
    combined = (
        '<script src="plotly.min.js"></script>'
        '<script src="echarts.min.js"></script>'
        '<script src="echarts-gl.min.js"></script>'
    )
    out = bundle_mod._rewrite_bundles_to_external(
        rec, combined, bundle_origin="https://jjz68.cn", runs_root=tmp_path
    )
    assert "/*inline-plotly*/" in out
    assert "/*inline-ec*/" in out
    assert "/*inline-gl*/" in out

    # 覆盖 cache.py 惰性 gzip 压缩与 LRU 淘汰路径
    from data_agent.routers._artifacts import cache as cache_mod

    _prepared_previews.clear()
    _prepared_previews_gzip.clear()
    for i in range(cache_mod._PREVIEW_PREPARED_CACHE_MAX + 2):
        p = tmp_path / f"p_{i}.html"
        p.write_text(f"<html><body>chart {i}</body></html>", encoding="utf-8")
        cache_mod._put_prepared_preview(p, p.read_text(encoding="utf-8"), variant="v1")
        gz_lazy = cache_mod._get_prepared_preview_gzip(p, variant="v1")
        assert gz_lazy is not None and gzip.decompress(gz_lazy).decode("utf-8").endswith("</html>")
    assert len(_prepared_previews) <= cache_mod._PREVIEW_PREPARED_CACHE_MAX
    assert len(_prepared_previews_gzip) <= cache_mod._PREVIEW_PREPARED_CACHE_MAX

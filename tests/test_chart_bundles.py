"""公共图表库缓存分发（/chart-bundles/）与预览 external_bundles=1 回归测试。"""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from data_agent import api
from data_agent.routers._artifacts.cache import _prepared_previews, _prepared_previews_gzip


def _make_session_with_html(
    client: TestClient, html_name: str, html_body: str
) -> str:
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
        res = client.get(f"/chart-bundles/{bad}", headers={"X-App-Token": "secret-token-for-bundle-test"})
        assert res.status_code == 404

    # 白名单 plotly.min.js 无需令牌即可被 opaque-origin sandbox iframe 加载，并支持 ETag/immutable
    res = client.get("/chart-bundles/plotly.min.js")
    assert res.status_code == 200
    assert "javascript" in res.headers["content-type"]
    assert res.headers["access-control-allow-origin"] == "*"
    assert res.headers["cross-origin-resource-policy"] == "cross-origin"
    assert "max-age=86400" in res.headers["cache-control"]
    etag = res.headers["etag"]
    assert etag and len(res.content) > 100_000

    ver = etag.strip('"')
    res_imm = client.get(f"/chart-bundles/plotly.min.js?v={ver}")
    assert res_imm.status_code == 200
    assert "immutable" in res_imm.headers["cache-control"]
    assert "max-age=31536000" in res_imm.headers["cache-control"]

    res_304 = client.get(f"/chart-bundles/plotly.min.js?v={ver}", headers={"If-None-Match": etag})
    assert res_304.status_code == 304


def test_preview_external_bundles_rewrites_script_and_hardens_csp(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(api, "registry", api.SessionRegistry(tmp_path, max_sessions=20, ttl_hours=24))
    monkeypatch.delenv("APP_ACCESS_TOKEN", raising=False)
    monkeypatch.delenv("APP_VIEWER_TOKEN", raising=False)
    _prepared_previews.clear()
    _prepared_previews_gzip.clear()
    client = TestClient(api.app)

    html = (
        "<!doctype html><html><head><title>t</title>"
        '<script src="plotly.min.js"></script></head>'
        '<body><div class="plotly-graph-div"></div><script>Plotly.newPlot();</script></body></html>'
    )
    sid = _make_session_with_html(client, "01_test.html", html)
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
        headers={"Host": "jjz68.cn", "X-Forwarded-Proto": "https"},
    )
    assert res_ext.status_code == 200
    assert len(res_ext.text) < 20_000
    assert 'src="https://jjz68.cn/chart-bundles/plotly.min.js?v=' in res_ext.text
    assert "script-src 'unsafe-inline' 'unsafe-eval' https://jjz68.cn/chart-bundles/" in res_ext.text
    assert "connect-src 'none'" in res_ext.text
    assert res_ext.headers["etag"] != res_inline.headers["etag"]

    # 恶意 Host 头（含空白/分号注入尝试）被拒绝，自动安全回退内联模式
    res_bad_host = client.get(
        f"/api/sessions/{sid}/artifacts/01_test.html/preview?external_bundles=1",
        headers={"X-Forwarded-Host": "evil.com; script-src *"},
    )
    assert res_bad_host.status_code == 200
    assert "evil.com" not in res_bad_host.text
    assert len(res_bad_host.text) > 1_000_000

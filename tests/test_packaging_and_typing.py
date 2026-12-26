"""打包锁文件、显式 PDF 依赖与 mypy 边界门禁的静态回归守护。"""

from __future__ import annotations

import tomllib
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]


def test_pdf_extra_declared_and_consumed_from_uv_lock() -> None:
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    extras = pyproject["project"]["optional-dependencies"]
    assert "pdf" in extras
    assert any(dep.startswith("reportlab") for dep in extras["pdf"])

    uv_lock = ROOT / "uv.lock"
    assert uv_lock.is_file() and uv_lock.stat().st_size > 0

    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert "uv.lock" in dockerfile
    assert "uv export --frozen --no-dev --extra pdf" in dockerfile
    assert "--no-deps ." in dockerfile
    assert "reportlab>=" not in dockerfile

    render_yaml = (ROOT / "render.yaml").read_text(encoding="utf-8")
    assert "uv export --frozen --no-dev --extra pdf" in render_yaml
    assert "--no-deps ." in render_yaml
    assert "reportlab>=" not in render_yaml

    ci_text = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    assert "uv lock --check" in ci_text
    assert "uv export --frozen" in ci_text
    assert "--extra pdf" in ci_text

    dependabot = yaml.safe_load((ROOT / ".github" / "dependabot.yml").read_text(encoding="utf-8"))
    ecosystems = {entry["package-ecosystem"] for entry in dependabot["updates"]}
    assert "uv" in ecosystems
    assert "pip" not in ecosystems


def test_mypy_boundary_modules_re_enable_critical_codes() -> None:
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    mypy_cfg = pyproject["tool"]["mypy"]
    disabled = set(mypy_cfg.get("disable_error_code", []))

    globally_restored = {
        "import-untyped",
        "var-annotated",
        "call-overload",
        "no-redef",
        "has-type",
        "dict-item",
        "index",
        "operator",
    }
    assert disabled.isdisjoint(globally_restored)

    overrides = mypy_cfg.get("overrides", [])
    expected_modules = {
        "data_agent.workspace",
        "data_agent.density",
        "data_agent.storage",
        "data_agent.demo_seed",
        "data_agent.data_sources",
        "data_agent.metrics",
        "data_agent.api",
        "data_agent.middleware",
        "data_agent.registry",
        "data_agent._registry_payloads",
        "data_agent.deployment",
        "data_agent.routers",
        "data_agent.routers.*",
    }
    matched = [
        ov
        for ov in overrides
        if expected_modules.issubset(set(ov.get("module", [])))
        and disabled.issubset(set(ov.get("enable_error_code", [])))
    ]
    assert matched, "数据工作区与 API 边界模块必须重新启用全部剩余 mypy 错误码"


def test_session_record_declares_metrics_snapshot_attribute(tmp_path: Path) -> None:
    from data_agent.registry import SessionRecord
    from data_agent.workspace import DataWorkspace

    workspace = DataWorkspace(tmp_path / "runs", session_id="typing-check")
    record = SessionRecord(workspace)
    assert record.metrics_snapshot is None

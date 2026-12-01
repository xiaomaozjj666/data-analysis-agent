from __future__ import annotations

import os
import shutil
import sys
import tempfile
from pathlib import Path

import pandas as pd
import pytest

from data_agent.workspace import DataWorkspace

_REPO_RUNS_DIR = (Path(__file__).resolve().parent.parent / "runs").resolve()
_ISOLATED_RUNS_TEMP: Path | None = None
_PREV_RUNS_DIR_ENV: str | None = None
_DID_OVERRIDE_RUNS_DIR = False


def _points_to_repo_runs(raw: str | None) -> bool:
    """判断 DATA_AGENT_RUNS_DIR 是否未设置或指向仓库真实 ``runs/`` 目录。"""
    if not raw or not raw.strip():
        return True
    try:
        return Path(raw).resolve() == _REPO_RUNS_DIR
    except OSError:
        return False


def pytest_configure(config: pytest.Config) -> None:  # noqa: ARG001
    """在测试模块收集与 import ``data_agent.registry`` 之前隔离 ``DATA_AGENT_RUNS_DIR``。

    注意：仓库根目录的 ``.env`` 可能配置了 ``DATA_AGENT_RUNS_DIR=./runs``；
    ``data_agent.registry`` 在首次 import 时就会调用 ``AgentSettings.from_env()``
    （内部 ``load_dotenv(override=False)``），因此必须在收集阶段之前把
    ``DATA_AGENT_RUNS_DIR`` 设为独立临时目录，才能确保：
    1. ``load_dotenv()`` 不会把 ``./runs`` 写回 ``os.environ``；
    2. ``bootstrap_settings.runs_dir``、``registry.runs_dir`` 以及 CLI 子命令默认
       工作目录都落在临时目录，绝不污染仓库真实 ``runs/``；
    3. ``pytest -n`` 多 worker 模式下每个 worker 拥有各自独立的临时目录。
    """
    global _ISOLATED_RUNS_TEMP, _PREV_RUNS_DIR_ENV, _DID_OVERRIDE_RUNS_DIR

    current = os.environ.get("DATA_AGENT_RUNS_DIR")
    if not _points_to_repo_runs(current):
        return

    _PREV_RUNS_DIR_ENV = current
    _ISOLATED_RUNS_TEMP = Path(tempfile.mkdtemp(prefix="daa_pytest_runs_")).resolve()
    _DID_OVERRIDE_RUNS_DIR = True
    os.environ["DATA_AGENT_RUNS_DIR"] = str(_ISOLATED_RUNS_TEMP)

    reg_mod = sys.modules.get("data_agent.registry")
    if reg_mod is not None:
        reg_mod.bootstrap_settings.runs_dir = _ISOLATED_RUNS_TEMP
        reg_mod.registry.runs_dir = _ISOLATED_RUNS_TEMP
    api_mod = sys.modules.get("data_agent.api")
    if api_mod is not None and hasattr(api_mod, "registry"):
        api_mod.registry.runs_dir = _ISOLATED_RUNS_TEMP


def pytest_unconfigure(config: pytest.Config) -> None:  # noqa: ARG001
    """测试进程结束时清理临时运行目录并恢复环境变量。"""
    global _ISOLATED_RUNS_TEMP, _PREV_RUNS_DIR_ENV, _DID_OVERRIDE_RUNS_DIR

    if _DID_OVERRIDE_RUNS_DIR:
        if _PREV_RUNS_DIR_ENV is None:
            os.environ.pop("DATA_AGENT_RUNS_DIR", None)
        else:
            os.environ["DATA_AGENT_RUNS_DIR"] = _PREV_RUNS_DIR_ENV
        _DID_OVERRIDE_RUNS_DIR = False
        _PREV_RUNS_DIR_ENV = None

    if _ISOLATED_RUNS_TEMP is not None:
        shutil.rmtree(_ISOLATED_RUNS_TEMP, ignore_errors=True)
        _ISOLATED_RUNS_TEMP = None


def _skip_kaleido() -> bool:
    """是否跳过依赖 kaleido 真实无头渲染的测试。

    kaleido 的 PNG 渲染会拉起无头 Chrome，偶发挂起且无法被 pytest-timeout
    的信号中断（实测全量本地跑 16 分钟未结束）。以下任一条件成立即跳过：

    - 设置了 ``DATA_AGENT_SKIP_KALEIDO=1``（本地/CI 均可显式禁用）；
    - 运行在 CI 环境（``CI`` 已设置）——保留 503/500 降级分支测试覆盖异常路径，
      仅跳过需要真实渲染出 PNG 的那一个。

    未设置且非 CI 时（本地已安装 kaleido 并希望真实验证 PNG 通道），不跳过。

    说明：kaleido 1.5.1 存在"页面脚本尚未执行完就调用 kaleido_scopes"的竞态，
    生产代码已通过 ``data_agent._kaleido_compat.install()`` 做就绪等待，本地真实
    渲染稳定可用（见 ``tests/test_kaleido_compat.py``）。CI 仍然跳过真实渲染，
    原因是无头 Chrome 偶发挂起，与该竞态无关，因此这里的判定逻辑保持不变。
    """
    return bool(os.environ.get("DATA_AGENT_SKIP_KALEIDO")) or bool(os.environ.get("CI"))


@pytest.fixture(scope="session", autouse=True)
def _sanitize_proxy_environment():
    """清掉 NO_PROXY 里非法的 ``[::1]`` 条目，否则本机测试会假红。

    某些启动器会把 ``[::1]`` 追加进 ``NO_PROXY``；httpx 解析它会抛
    ``InvalidURL: Invalid port: ':1]'``，于是所有"真实构造 httpx 客户端"的
    测试（ChatOpenAI / ChatDeepSeek）都会失败，而 CI 上并不存在这个环境变量。
    与运行时代码共用同一个清理函数，避免测试和线上行为分叉。
    """
    from data_agent.config import sanitize_no_proxy_env

    sanitize_no_proxy_env()


@pytest.fixture()
def workspace(tmp_path):
    data = pd.DataFrame(
        {
            "region": ["East", "West", "East", "West", "East", "East"],
            "sales": [100.0, 200.0, 120.0, 230.0, None, 100.0],
            "profit": [10.0, 32.0, 14.0, 40.0, 12.0, 10.0],
            "category": [" A ", "B", "A", "B", "A", " A "],
        }
    )
    source = tmp_path / "dirty.csv"
    data.to_csv(source, index=False)
    result = DataWorkspace(tmp_path / "runs", session_id="test")
    result.load(source, copy_into_workspace=True)
    return result


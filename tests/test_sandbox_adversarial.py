"""沙箱对抗性回归测试：验证 env 白名单 + 桥接属性链防护。

覆盖原 PoC：
- 子进程不再透传 DEEPSEEK_API_KEY / APP_ACCESS_TOKEN 等敏感环境变量。
- AST 校验拒绝通过 ``pd.io.common.os`` / ``pandas.compat.os`` / ``np.core`` 等
  桥接属性链逃逸 import 白名单的代码。
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

# 让测试可以独立 import data_agent（不依赖 conftest 的 sys.path 注入顺序）。
PROJECT_SRC = Path(__file__).resolve().parents[1] / "src"
if str(PROJECT_SRC) not in sys.path:
    sys.path.insert(0, str(PROJECT_SRC))

from data_agent.sandbox_runtime import _validate_code  # noqa: E402
from data_agent.tools._sandbox import (  # noqa: E402
    _ENV_ALLOWED_EXACT,
    _ENV_FORBIDDEN_SUBSTRINGS,
    _build_child_env,
)

# ---------------------------------------------------------------------------
# 子进程环境变量白名单
# ---------------------------------------------------------------------------


def test_child_env_drops_deepseek_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-leak-me")
    monkeypatch.setenv("APP_ACCESS_TOKEN", "app-token-leak")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "aws-secret")
    monkeypatch.setenv("OPENAI_API_KEY", "openai-secret")
    monkeypatch.setenv("PATH", "C:/Windows")
    env = _build_child_env("/tmp/pkg")
    assert "DEEPSEEK_API_KEY" not in env
    assert "APP_ACCESS_TOKEN" not in env
    assert "AWS_SECRET_ACCESS_KEY" not in env
    assert "OPENAI_API_KEY" not in env
    # 白名单中的无害变量保留
    assert env.get("PATH") == "C:/Windows"


def test_child_env_whitelist_is_exact_match() -> None:
    """白名单本身不能包含任何敏感前缀。"""
    for name in _ENV_ALLOWED_EXACT:
        upper = name.upper()
        for tag in _ENV_FORBIDDEN_SUBSTRINGS:
            assert tag not in upper, f"白名单 {name} 命中敏感前缀 {tag}"


def test_child_env_filters_pythonpath_with_sensitive_segments(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PATH", "/usr/bin")
    monkeypatch.setenv(
        "PYTHONPATH",
        os.pathsep.join(["/safe/path", "/secret/DEEPSEEK_API_KEY_stuff", "/another"]),
    )
    env = _build_child_env("/pkg")
    pypath = env.get("PYTHONPATH", "")
    assert "/safe/path" in pypath
    assert "/another" in pypath
    assert "DEEPSEEK_API_KEY_stuff" not in pypath


def test_child_env_injects_package_root(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PYTHONPATH", raising=False)
    monkeypatch.setenv("PATH", "/usr/bin")
    env = _build_child_env("/pkg/root")
    assert env["PYTHONPATH"].split(os.pathsep)[0] == "/pkg/root"


# ---------------------------------------------------------------------------
# AST 桥接属性链防护（原 PoC：pd.io.common.os.environ 可访问 os.environ）
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "code",
    [
        # 原 PoC：通过 pandas 内部模块桥接到 os
        "result = pd.io.common.os.environ",
        "result = pd.io.common.os",
        "result = pd.io.common",
        "result = pd.io",
        "result = pd.compat.os",
        "result = pd._libs",
        "result = pd.core",
        # numpy 桥接
        "result = np.core",
        "result = np.compat",
        "result = np.io",
        # 通过 import 白名单模块的属性链
        "import pandas as p\nresult = p.io.common.os.system('echo 1')",
        "import pandas\nresult = pandas.io.common.os",
        # 任意表达式访问危险属性名
        "x = df\nresult = x.os",
        "result = some_module.environ",
        "result = some_module.system",
        "result = some_module.subprocess",
        "result = some_module.importlib",
        "result = some_module.builtins",
        "result = some_module.eval",
        "result = some_module.exec",
        "result = some_module.open",
        "result = some_module.__import__",
    ],
)
def test_validate_code_rejects_bridge_chains(code: str) -> None:
    with pytest.raises(ValueError):
        _validate_code(code)


@pytest.mark.parametrize(
    "code",
    [
        # 常见合法 pandas / numpy 用法应当放行
        "result = pd.DataFrame({'a': [1, 2]})",
        "result = pd.concat([df, df])",
        "result = np.mean([1, 2, 3])",
        "result = np.array([1, 2, 3]).sum()",
        "result = df.groupby('a').sum()",
        "result = df['a'].mean()",
        "import math\nresult = math.sqrt(4)",
        "import statistics\nresult = statistics.median([1, 2, 3])",
        "import json\nresult = json.dumps({'a': 1})",
        "result = pd.Series([1, 2, 3]).rolling(2).mean()",
    ],
)
def test_validate_code_allows_safe_usage(code: str) -> None:
    _validate_code(code)  # 不应抛异常


def test_validate_code_rejects_underscore_attrs() -> None:
    """下划线属性仍然禁止（保留原有护栏）。"""
    with pytest.raises(ValueError):
        _validate_code("result = df.__class__")


def test_validate_code_rejects_forbidden_import() -> None:
    with pytest.raises(ValueError):
        _validate_code("import os\nresult = os.environ")


def test_validate_code_rejects_forbidden_names() -> None:
    for code in (
        "result = eval('1')",
        "result = exec('1')",
        "result = open('x').read()",
        "result = getattr(df, 'shape')",
    ):
        with pytest.raises(ValueError):
            _validate_code(code)


@pytest.mark.parametrize(
    "code",
    [
        "result = df.query(\"@pd.io.common.os.path.exists('x')\")",
        "result = df.query(\"@pd.io.common.os.system('echo pwned') == 0\")",
        "result = df.query(\"@pd.io.common.os.popen('whoami').read() == '')\")",
        "result = df.query(\"@np.load('secret.npy') == 1\")",
        "result = df.query(expr=\"@pd.compat.os.system('echo pwned')\")",
        "result = df.query('a.__class__ == 1')",
        "result = df.query('a.str.len() > 1')",
        "result = df.query('abs(a) > 1')",
        "expression = 'a > 1'\nresult = df.query(expression)",
        "result = df.query(f'a > {1}')",
        "query = df.query\nresult = query('a > 1')",
        "result = pd.DataFrame.query(df, 'a > 1')",
        "result = df.eval('a + 1')",
    ],
)
def test_validate_code_rejects_unaudited_secondary_evaluation(code: str) -> None:
    with pytest.raises(ValueError, match="query|eval|危险属性"):
        _validate_code(code)


def test_query_expression_allows_static_column_operations() -> None:
    import pandas as pd

    from data_agent.sandbox_runtime import run_user_code

    code = "result = df.query('a > 1 and b in [2, 3]')"
    _validate_code(code)
    payload = run_user_code(code, pd.DataFrame({"a": [1, 2, 3], "b": [2, 3, 1]}))
    records = payload["result"]["records"].to_dict("records")
    assert records == [{"a": 2, "b": 3}]

def test_process_tree_rss_includes_root_and_recursive_children(monkeypatch) -> None:
    from types import SimpleNamespace

    from data_agent.tools import _sandbox

    child = SimpleNamespace(pid=2, memory_info=lambda: SimpleNamespace(rss=200))
    recursive_flags: list[bool] = []

    def _children(*, recursive: bool):
        recursive_flags.append(recursive)
        return [child]

    root = SimpleNamespace(
        pid=1,
        children=_children,
        memory_info=lambda: SimpleNamespace(rss=100),
    )
    monkeypatch.setattr(_sandbox.psutil, "Process", lambda _pid: root)

    processes = _sandbox._snapshot_process_tree(SimpleNamespace(pid=1))

    assert recursive_flags == [True]
    assert _sandbox._process_tree_rss(processes) == 300


def test_kill_process_still_kills_tracked_worker_after_launcher_exit(monkeypatch) -> None:
    from unittest.mock import Mock

    from data_agent.tools import _sandbox

    launcher = Mock()
    launcher.pid = 1
    launcher.poll.return_value = 0
    worker = Mock()
    worker.pid = 2
    wait_procs = Mock()
    monkeypatch.setattr(
        _sandbox.psutil,
        "Process",
        Mock(side_effect=_sandbox.psutil.NoSuchProcess(1)),
    )
    monkeypatch.setattr(_sandbox.psutil, "wait_procs", wait_procs)

    _sandbox._kill_process(launcher, {2: worker})

    launcher.kill.assert_not_called()
    worker.kill.assert_called_once_with()
    wait_procs.assert_called_once_with([worker], timeout=5)

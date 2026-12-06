"""受限 Python 沙箱：``run_python_code`` 工具的实现。

覆盖预定义工具无法表达的长尾分析。用户代码在**独立子进程**里跑：超时或内存
超限时父进程可以杀掉子进程（线程版做不到，C 扩展死循环会把分析线程占死）。

护栏：
1. AST 静态审查（父进程，失败则不启动子进程）
2. 子进程内受限 builtins + import 白名单
3. 子进程超时 ``kill``
4. 子进程 RSS 超限 ``kill``
5. 输出截断
"""

from __future__ import annotations

import difflib
import json
import os
import pickle
import re
import subprocess
import sys
import tempfile
import time
from contextlib import suppress
from pathlib import Path
from typing import Any

import psutil
from langchain_core.tools import BaseTool, tool

import data_agent as _data_agent_pkg
from data_agent.sandbox_runtime import (
    _safe_import,
    _summarize_result,
    _validate_code,
)
from data_agent.serialization import json_text
from data_agent.tool_compress import compress_tool_output
from data_agent.workspace import DataWorkspace

# 测试通过 monkeypatch 本模块上的这两个常量控制超时/内存。
_SANDBOX_TIMEOUT_SECONDS = 15.0
_SANDBOX_MEMORY_LIMIT_MB = 2048
_SANDBOX_MEMORY_LIMIT_BYTES = _SANDBOX_MEMORY_LIMIT_MB * 1024 * 1024
_SANDBOX_STDOUT_MAX_CHARS = 4_000
_SANDBOX_CODE_MAX_CHARS = 6_000

_CHILD_EXCEPTIONS: dict[str, type[BaseException]] = {
    "TimeoutError": TimeoutError,
    "MemoryError": MemoryError,
    "ValueError": ValueError,
    "KeyError": KeyError,
    "TypeError": TypeError,
    "IndexError": IndexError,
    "AttributeError": AttributeError,
    "ImportError": ImportError,
    "RuntimeError": RuntimeError,
    "ZeroDivisionError": ZeroDivisionError,
    "ArithmeticError": ArithmeticError,
}


def _kill_process(proc: subprocess.Popen[bytes]) -> None:
    if proc.poll() is not None:
        return
    workers = []
    if sys.platform == "win32":
        # venv 的启动器可能先退出，真正的解释器还持有临时工作目录。
        with suppress(psutil.NoSuchProcess, psutil.AccessDenied):
            workers = psutil.Process(proc.pid).children()
    proc.kill()
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        proc.wait()
    if workers:
        psutil.wait_procs(workers, timeout=5)


_QUOTED_TOKEN_RE = re.compile(r"['\"]([^'\"]+)['\"]")
_COLUMN_MISS_HINTS = ("not in index", "不存在", "no such column", "unknown column", "missing")
_NUMERIC_CAST_HINTS = (
    "could not convert",
    "cannot convert",
    "invalid literal",
    "unsupported operand",
    "can only concatenate",
    "cannot convert float nan",
    "non-finite",
    "na",
    "nan",
    "numeric",
    "float",
    "int",
)


def _extract_missing_key(exc_name: str, message: str) -> str:
    stripped = message.strip()
    if exc_name == "KeyError" and len(stripped) >= 2 and stripped[0] == stripped[-1] and stripped[0] in {"'", '"'}:
        return stripped[1:-1]
    match = _QUOTED_TOKEN_RE.search(stripped)
    return match.group(1) if match else stripped


def _build_sandbox_fix_hint(
    exc_name: str,
    raw_message: str,
    *,
    is_col_miss: bool,
    cols: list[str],
    matches: list[str],
    missing_key: str,
) -> str:
    """Return a concise, deterministic ``Fix: ...`` remediation directive for the LLM."""
    lower = raw_message.lower()
    if is_col_miss:
        if matches:
            return f"Fix: replace '{missing_key}' with '{matches[0]}' (closest column matches: {matches})."
        if cols:
            return f"Fix: use an existing column from {cols[:10]} (verify exact spelling via df.columns)."
        return "Fix: guard missing keys with .get() or inspect df.columns before indexing."
    if exc_name == "ZeroDivisionError":
        return (
            "Fix: guard zero/null denominators using np.where(denom != 0, num / denom, np.nan) "
            "or denom.replace(0, np.nan)."
        )
    if exc_name in {"TypeError", "ValueError"} and any(hint in lower for hint in _NUMERIC_CAST_HINTS):
        return (
            "Fix: safely cast values with pd.to_numeric(series, errors='coerce').dropna() "
            "(or .fillna(0)) before numeric operations."
        )
    if exc_name == "IndexError":
        return "Fix: check len(df) > 0 and sequence bounds before positional .iloc[...] indexing."
    if exc_name == "AttributeError":
        return "Fix: verify the object type (DataFrame vs Series vs scalar) and avoid private/underscore attributes."
    if exc_name in {"ImportError", "ModuleNotFoundError"}:
        return (
            "Fix: use pre-imported df/pd/np or allowed modules "
            "(math, statistics, datetime, re, json, collections, itertools, functools, scipy, sklearn, statsmodels)."
        )
    if exc_name == "SyntaxError":
        return "Fix: correct the Python syntax at the indicated line and assign the final output to 'result'."
    return (
        "Fix: inspect df.dtypes and missing values (df.isna().sum()), handle nulls explicitly, "
        "and assign a compact output to 'result'."
    )


def _raise_child_error(
    payload: dict[str, Any], available_columns: list[str] | None = None
) -> None:
    name = str(payload.get("exc_type") or "RuntimeError")
    raw_message = str(payload.get("message") or "沙箱子进程失败。")
    line_no = payload.get("line_no")
    code_line = str(payload.get("code_line") or "").strip()

    parts = [raw_message]
    if isinstance(line_no, int) and line_no > 0:
        if code_line:
            parts.append(f"第 {line_no} 行出错: {code_line}")
        else:
            parts.append(f"第 {line_no} 行出错")

    is_col_miss = name == "KeyError" or (
        name == "ValueError" and any(hint in raw_message.lower() for hint in _COLUMN_MISS_HINTS)
    )
    cols = [str(col) for col in (available_columns or [])]
    missing_key = ""
    matches: list[str] = []
    if is_col_miss and cols:
        missing_key = _extract_missing_key(name, raw_message)
        matches = (
            difflib.get_close_matches(missing_key, cols, n=3, cutoff=0.45) if missing_key else []
        )
        if matches:
            parts.append(f"相近列名建议: {matches}")
        parts.append(f"可用列前 20 个: {cols[:20]}")

    parts.append(
        _build_sandbox_fix_hint(
            name,
            raw_message,
            is_col_miss=is_col_miss,
            cols=cols,
            matches=matches,
            missing_key=missing_key,
        )
    )

    enriched = "；".join(parts)
    exc_type = _CHILD_EXCEPTIONS.get(name, RuntimeError)
    raise exc_type(enriched)


# 子进程环境变量白名单：仅传递 Python/操作系统运行所必需的、明确无害的变量。
# 任何 KEY / TOKEN / SECRET / PASSWORD / CREDENTIAL 一律不透传（防沙箱逃逸窃取）。
_ENV_ALLOWED_EXACT = frozenset(
    {
        "PATH",
        "PATHEXT",
        "SYSTEMROOT",
        "SYSTEMDRIVE",
        "WINDIR",
        "COMSPEC",
        "TEMP",
        "TMP",
        "TMPDIR",
        "HOME",
        "USERPROFILE",
        "HOMEDRIVE",
        "HOMEPATH",
        "LANG",
        "LC_ALL",
        "LC_CTYPE",
        "TZ",
        "PYTHONIOENCODING",
        "PYTHONUTF8",
        "PYTHONUNBUFFERED",
        "PYTHONDONTWRITEBYTECODE",
        "VIRTUAL_ENV",
        "NUMBER_OF_PROCESSORS",
        "OS",
    }
)

# 这些前缀开头的环境变量绝不允许进入子进程（即使意外命中白名单）。
_ENV_FORBIDDEN_SUBSTRINGS = (
    "KEY",
    "TOKEN",
    "SECRET",
    "PASSWORD",
    "PASSWD",
    "CREDENTIAL",
    "CRED",
    "AUTH",
    "API",
    "PRIVATE",
    "CERT",
    "SESSION",
    "COOKIE",
    "BEARER",
    "AWS_",
    "AZURE_",
    "GCP_",
    "OPENAI",
    "DEEPSEEK",
    "ANTHROPIC",
    "GITHUB",
    "HF_",
    "HUGGING",
)


def _build_child_env(package_root: str) -> dict[str, str]:
    """构造子进程环境变量白名单副本：仅放行运行必需 + 明确无害变量。"""
    env: dict[str, str] = {}
    for name in _ENV_ALLOWED_EXACT:
        value = os.environ.get(name)
        if value is None:
            continue
        # 双保险：白名单变量若名字含敏感子串（例如 NUMBER_OF_PROCESSORS 不会命中，
        # 但防止将来误加白名单）也直接跳过。
        if any(tag in name.upper() for tag in _ENV_FORBIDDEN_SUBSTRINGS):
            continue
        env[name] = value
    # 把包路径显式注入 PYTHONPATH（不沿用父进程 PYTHONPATH，避免携带敏感路径）。
    existing = os.environ.get("PYTHONPATH", "")
    parts = [package_root]
    if existing:
        # PYTHONPATH 只允许纯路径，不允许任何带敏感前缀的条目。
        for chunk in existing.split(os.pathsep):
            if not chunk:
                continue
            upper = chunk.upper()
            if any(tag in upper for tag in _ENV_FORBIDDEN_SUBSTRINGS):
                continue
            parts.append(chunk)
    env["PYTHONPATH"] = os.pathsep.join(parts)
    return env


def _execute_in_subprocess(code: str, frame: Any) -> dict[str, Any]:
    """把代码和 DataFrame 副本交给子进程，超时或超内存则杀掉。"""
    with tempfile.TemporaryDirectory(prefix="data-agent-sandbox-") as tmp:
        tmp_path = Path(tmp)
        code_path = tmp_path / "code.py"
        frame_path = tmp_path / "frame.pkl"
        out_path = tmp_path / "out.json"
        code_path.write_text(code, encoding="utf-8")
        with frame_path.open("wb") as handle:
            pickle.dump(frame, handle, protocol=4)

        package_root = str(Path(_data_agent_pkg.__file__).resolve().parents[1])
        # 不再 os.environ.copy()：改用白名单，杜绝 DEEPSEEK_API_KEY / APP_ACCESS_TOKEN 泄漏。
        child_env = _build_child_env(package_root)
        proc = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "data_agent.sandbox_worker",
                str(code_path),
                str(frame_path),
                str(out_path),
            ],
            cwd=tmp,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=child_env,
        )
        deadline = time.monotonic() + float(_SANDBOX_TIMEOUT_SECONDS)
        child_ps = None
        try:
            child_ps = psutil.Process(proc.pid)
        except Exception:
            child_ps = None

        timed_out = False
        memory_exceeded = False
        while proc.poll() is None:
            if child_ps is not None:
                try:
                    if child_ps.memory_info().rss > _SANDBOX_MEMORY_LIMIT_BYTES:
                        memory_exceeded = True
                        _kill_process(proc)
                        break
                except Exception:
                    child_ps = None
            if time.monotonic() >= deadline:
                timed_out = True
                _kill_process(proc)
                break
            time.sleep(0.05)

        if memory_exceeded:
            raise MemoryError(
                f"代码执行内存超过 {_SANDBOX_MEMORY_LIMIT_MB}MB 限制。"
                "请减少数据量或避免一次性创建大数组（如用分块处理替代全量复制）。"
                " Fix: aggregate or sample df first (e.g., df.groupby(...).agg(...)) "
                "and avoid materializing full Cartesian products."
            )
        if timed_out or proc.returncode is None:
            raise TimeoutError(
                f"代码执行超过 {_SANDBOX_TIMEOUT_SECONDS:g} 秒被熔断。"
                "请减少数据量或简化计算（如先聚合再循环）。"
                " Fix: replace Python row loops with vectorized pandas/numpy operations "
                "or pre-aggregate df before computing."
            )
        if not out_path.is_file():
            stderr = (proc.stderr.read() if proc.stderr else b"").decode("utf-8", "replace")
            raise RuntimeError(f"沙箱子进程异常退出（code={proc.returncode}）。{stderr[-500:]}")
        payload = json.loads(out_path.read_text(encoding="utf-8"))
        if payload.get("status") == "error":
            cols = [str(c) for c in getattr(frame, "columns", [])]
            _raise_child_error(payload, available_columns=cols)
        stdout_text = payload.get("stdout") or ""
        if isinstance(stdout_text, str) and len(stdout_text) > _SANDBOX_STDOUT_MAX_CHARS:
            compressed = compress_tool_output(stdout_text, max_chars=_SANDBOX_STDOUT_MAX_CHARS)
            payload["stdout"] = (
                compressed.text
                + f"\n…（print 输出过长，已截断至 {_SANDBOX_STDOUT_MAX_CHARS} 字符，"
                f"压缩策略：{compressed.strategy}）"
            )
        return payload


def build_run_python_code(workspace: DataWorkspace) -> BaseTool:
    """创建绑定到指定工作区的 run_python_code 沙箱工具。"""

    @tool
    def run_python_code(code: str) -> str:
        """Run a short Python snippet against a COPY of the active dataset, for analyses the other tools cannot express.

        Use this only as a fallback for long-tail computations such as period-over-period
        change, rolling windows, multi-level pivots, or combined custom-metric filtering
        that transform_data / statistical_analysis cannot express. Inside the snippet,
        `df` is a pandas DataFrame COPY of the active dataset and `pd` / `np` are
        pre-imported; assign the final output to a variable named `result`
        (DataFrame / Series / scalar / dict) and keep it small — DataFrame results are
        truncated to 50 rows. print() output is captured. Only pandas / numpy / math /
        statistics / datetime / re / json / collections / itertools / functools, plus
        scipy / scikit-learn / statsmodels when installed (pip install
        "data-analysis-agent[stats]"), may be imported; file and network access,
        underscore attributes and dynamic execution are blocked; execution times out
        after 15 seconds and is killed in a child process. Changes to `df` never affect
        the active dataset — use clean_data / transform_data for real changes.
        """
        _validate_code(code)
        payload = _execute_in_subprocess(code, workspace.dataframe.copy())
        return json_text(payload)

    return run_python_code


__all__ = [
    "build_run_python_code",
    "_safe_import",
    "_summarize_result",
    "_validate_code",
]

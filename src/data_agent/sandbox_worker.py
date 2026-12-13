"""沙箱子进程入口：读入 DataFrame 副本，执行已审查代码，把结果写成 JSON。"""

from __future__ import annotations

import pickle
import sys
import traceback
from pathlib import Path
from typing import Any

from data_agent.sandbox_runtime import run_user_code
from data_agent.serialization import json_text

_SANDBOX_FILENAME = "<sandbox>"
_CODE_LINE_MAX_CHARS = 200
_ERROR_MESSAGE_MAX_CHARS = 4_000
_SANDBOX_RESULT_MAX_BYTES = 64 * 1024


def _write_payload(out_path: Path, payload: dict[str, Any]) -> None:
    """序列化后执行 UTF-8 字节硬限额，绝不把截断 JSON 写给父进程。"""
    raw = json_text(payload).encode("utf-8")
    if len(raw) > _SANDBOX_RESULT_MAX_BYTES:
        raise ValueError(
            f"沙箱结果超过 {_SANDBOX_RESULT_MAX_BYTES} 字节限制。"
            "请先聚合、筛选或减少字符串与嵌套结果。"
        )
    out_path.write_bytes(raw)


def _extract_sandbox_location(exc: BaseException, code: str) -> tuple[int | None, str]:
    """仅从 ``<sandbox>`` 栈帧提取出错行号与源码行，绝不暴露宿主机文件路径。"""
    lines = code.splitlines()
    line_no: int | None = None
    if isinstance(exc, SyntaxError) and exc.lineno:
        line_no = int(exc.lineno)
    else:
        tb = exc.__traceback__
        if tb is not None:
            for frame in reversed(traceback.extract_tb(tb)):
                if frame.filename == _SANDBOX_FILENAME and frame.lineno is not None:
                    line_no = int(frame.lineno)
                    break
    code_line = ""
    if line_no is not None and 1 <= line_no <= len(lines):
        code_line = lines[line_no - 1].strip()[:_CODE_LINE_MAX_CHARS]
    return line_no, code_line


def _sanitize_error_message(message: str, *paths: Path) -> str:
    """剔除异常消息中可能携带的临时宿主机目录或文件路径。"""
    cleaned = message
    for path in paths:
        for candidate in (str(path), str(path.resolve()), str(path.parent), str(path.parent.resolve())):
            if candidate and candidate in cleaned:
                cleaned = cleaned.replace(candidate, _SANDBOX_FILENAME)
    return cleaned


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 3:
        print("usage: sandbox_worker CODE_PATH FRAME_PATH OUT_PATH", file=sys.stderr)
        return 2
    code_path, frame_path, out_path = (Path(item) for item in args)
    code = ""
    try:
        code = code_path.read_text(encoding="utf-8")
        with frame_path.open("rb") as handle:
            frame = pickle.load(handle)  # noqa: S301 — 只读父进程刚写入的 DataFrame 副本
        payload = run_user_code(code, frame)
        _write_payload(out_path, payload)
        return 0
    except BaseException as exc:  # noqa: BLE001 — 原样交给父进程翻译
        line_no, code_line = _extract_sandbox_location(exc, code)
        err_payload: dict[str, Any] = {
            "status": "error",
            "exc_type": type(exc).__name__,
            "message": _sanitize_error_message(str(exc), code_path, frame_path, out_path)[
                :_ERROR_MESSAGE_MAX_CHARS
            ],
        }
        if line_no is not None:
            err_payload["line_no"] = line_no
        if code_line:
            err_payload["code_line"] = code_line
        _write_payload(out_path, err_payload)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

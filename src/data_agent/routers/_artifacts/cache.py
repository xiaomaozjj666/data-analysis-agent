"""预览文档加固与准备结果缓存。

从 ``artifacts.py`` 拆分而来。CSP 沙箱策略、预览文档加固、ETag 生成，
以及预览准备结果的 LRU 缓存（避免热路径上重复读文件 + 注入 + 内联 bundle）。
"""

from __future__ import annotations

import gzip
import re
import threading
from collections import OrderedDict
from pathlib import Path

_PREVIEW_CSP = (
    "default-src 'none'; "
    # ECharts 离线 fallback 时需引用 jsdelivr CDN，加入白名单。
    # 'unsafe-eval'：echarts-gl（claygl 内核）用 new Function 求值渲染目标
    # 尺寸表达式，缺它时 3D 图初始化直接报 Invalid expression 空白。
    "script-src 'unsafe-inline' 'unsafe-eval' https://cdn.jsdelivr.net; "
    "style-src 'unsafe-inline'; "
    "img-src data: blob:; "
    "font-src data:; "
    "connect-src 'none'; "
    "object-src 'none'; "
    "base-uri 'none'; "
    "form-action 'none'; "
    "frame-src 'none'; "
    "manifest-src 'none'"
)


def _build_preview_csp(extra_script_src: str | None = None) -> str:
    if not extra_script_src:
        return _PREVIEW_CSP
    return _PREVIEW_CSP.replace(
        "script-src 'unsafe-inline' 'unsafe-eval' https://cdn.jsdelivr.net;",
        f"script-src 'unsafe-inline' 'unsafe-eval' {extra_script_src} https://cdn.jsdelivr.net;",
        1,
    )


def _harden_preview_document(html_text: str, *, extra_script_src: str | None = None) -> str:
    """Confine generated chart HTML to a script-only, offline document."""
    csp = _build_preview_csp(extra_script_src)
    meta = f'<meta http-equiv="Content-Security-Policy" content="{csp}">'
    head_pattern = re.compile(r"<head(?:\s[^>]*)?>", flags=re.IGNORECASE)
    if head_pattern.search(html_text):
        return head_pattern.sub(lambda match: f"{match.group(0)}{meta}", html_text, count=1)
    # 如果原文已是完整文档但缺少 <head>（罕见），直接在 <html> 后注入 <head>。
    html_tag_pattern = re.compile(r"<html(?:\s[^>]*)?>", flags=re.IGNORECASE)
    if html_tag_pattern.search(html_text):
        return html_tag_pattern.sub(
            lambda match: f"{match.group(0)}<head>{meta}</head>", html_text, count=1
        )
    # 原文是 body 片段，包一层完整文档。先检测是否已带 doctype，避免重复声明
    # 导致浏览器进入怪异模式。
    if re.match(r"\s*<!doctype", html_text, flags=re.IGNORECASE):
        return html_text
    return f"<!doctype html><html><head>{meta}</head><body>{html_text}</body></html>"


def _preview_etag(path: Path, *, variant: str = "") -> str:
    """基于文件纳秒级 mtime + size（及可选变体）生成 ETag，1 秒内改写同样立即失效。"""
    st = path.stat()
    suffix = f":{variant}" if variant else ""
    return f'"{st.st_mtime_ns}:{st.st_size}{suffix}"'


#: 预览文档准备结果缓存：preview 每次命中 200 都要重读产物文件、跑三段
#: 注入修复链、内联 ~4.8MB 图表库（几十 MB 字符串拼接），热路径上纯属
#: 重复劳动。按（路径, mtime_ns, size, variant）缓存准备完成的文档，文件重写即
#: 自然失配。只缓存中小文档（大数据图表的嵌入降采样后本就 ≤ 数 MB），
#: 防止内存膨胀；ETag 仍基于磁盘文件，缓存不影响新鲜度语义。
_PREVIEW_PREPARED_CACHE_MAX = 8
_PREVIEW_PREPARED_CACHE_SKIP_BYTES = 24 * 1024 * 1024
_PREVIEW_GZIP_LEVEL = 5
_prepared_previews: OrderedDict[tuple[str, int, int, str], str] = OrderedDict()
_prepared_previews_gzip: OrderedDict[tuple[str, int, int, str], bytes] = OrderedDict()
_prepared_previews_lock = threading.Lock()


def _get_prepared_preview(path: Path, *, variant: str = "") -> str | None:
    """命中返回准备好的文档文本，未命中返回 None。"""
    st = path.stat()
    key = (str(path), st.st_mtime_ns, st.st_size, variant)
    with _prepared_previews_lock:
        cached = _prepared_previews.get(key)
        if cached is not None:
            _prepared_previews.move_to_end(key)
        return cached


def _get_prepared_preview_gzip(path: Path, *, variant: str = "") -> bytes | None:
    """命中返回已预压缩的 gzip 字节，避免 GZipMiddleware 在热路径反复压缩 ~4.8MB 文档。"""
    st = path.stat()
    key = (str(path), st.st_mtime_ns, st.st_size, variant)
    with _prepared_previews_lock:
        gz = _prepared_previews_gzip.get(key)
        if gz is not None:
            _prepared_previews_gzip.move_to_end(key)
            if key in _prepared_previews:
                _prepared_previews.move_to_end(key)
            return gz
        html_text = _prepared_previews.get(key)
    if html_text is None:
        return None
    gz_bytes = gzip.compress(html_text.encode("utf-8"), compresslevel=_PREVIEW_GZIP_LEVEL)
    with _prepared_previews_lock:
        _prepared_previews_gzip[key] = gz_bytes
        _prepared_previews_gzip.move_to_end(key)
        while len(_prepared_previews_gzip) > _PREVIEW_PREPARED_CACHE_MAX:
            _prepared_previews_gzip.popitem(last=False)
    return gz_bytes


def _put_prepared_preview(
    path: Path, html_text: str, *, gzipped: bytes | None = None, variant: str = ""
) -> None:
    st = path.stat()
    if st.st_size > _PREVIEW_PREPARED_CACHE_SKIP_BYTES:
        return
    key = (str(path), st.st_mtime_ns, st.st_size, variant)
    with _prepared_previews_lock:
        _prepared_previews[key] = html_text
        _prepared_previews.move_to_end(key)
        while len(_prepared_previews) > _PREVIEW_PREPARED_CACHE_MAX:
            evicted, _ = _prepared_previews.popitem(last=False)
            _prepared_previews_gzip.pop(evicted, None)
        if gzipped is not None:
            _prepared_previews_gzip[key] = gzipped
            _prepared_previews_gzip.move_to_end(key)
            while len(_prepared_previews_gzip) > _PREVIEW_PREPARED_CACHE_MAX:
                _prepared_previews_gzip.popitem(last=False)

"""数据工作区管理：为每个分析会话提供隔离的文件系统和 DataFrame 生命周期管理。

核心职责：
- 文件加载：支持 CSV/TSV/Excel/JSON/JSONL/Parquet，自动探测编码和分隔符。
- 产物管理：图表、清洗数据、导出文件统一注册在 artifacts 目录。
- 状态快照/回滚：每步执行前 snapshot，失败时 restore，保证数据一致性。
- 持久化：checkpoint 保存活动 DataFrame，重启后可恢复。
- Profile 缓存：避免 finalize 等节点重复计算开销显著的概况统计。

线程安全：
    DataWorkspace 不是线程安全的。API 层通过 SessionRecord.run_lock
    保证同一会话同一时刻只有一个分析线程在操作 workspace。
    例外：同一分析线程内 ToolNode 会并行执行同一轮的多个工具调用，
    图表序号分配因此必须原子化（见 ``allocate_chart_index``），否则并行
    生成的同类型图表会算出相同文件名互相覆盖。
"""

from __future__ import annotations

import csv as _csv
import logging
import math
import os
import re
import shutil
import threading
import xml.etree.ElementTree as ET
import zipfile
from collections import OrderedDict
from collections.abc import Sequence
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any
from uuid import uuid4

import numpy as np
import pandas as pd

from data_agent._workspace_bundles import (
    ECHARTS_BUNDLE_NAME,
    ECHARTS_CDN_URL,
    ECHARTS_GL_BUNDLE_NAME,
    ECHARTS_GL_CDN_URL,
    MIN_BUNDLE_BYTES,
    PLOTLY_BUNDLE_NAME,
    Artifact,
    WorkspaceSnapshot,
    _atomic_write_text,  # noqa: F401
    _downcast_dtypes,
    _download_bundle,
    shared_bundle_path,
    warm_bundles,  # noqa: F401
)
from data_agent.privacy import mask_cell, mask_sample_records
from data_agent.serialization import to_jsonable
from data_agent.sqlite_source import SQLITE_EXTENSIONS, read_default_table

if TYPE_CHECKING:
    from data_agent.metrics import MetricDefinition
    from data_agent.schema_graph import SchemaGraph

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# 命名常量
# ---------------------------------------------------------------------------

#: 支持的数据文件扩展名集合。
#: 结构化表格：CSV/TSV/Excel/JSON/JSONL/Parquet
#: 非结构化/半结构化：PDF（表格提取）、TXT（行式文本）、DOCX（Word 表格）
#: 数据库：SQLite（默认载入行数最多的表，其余表由 query_database 工具查询）
SUPPORTED_EXTENSIONS = {
    ".csv",
    ".tsv",
    ".xlsx",
    ".xls",
    ".json",
    ".jsonl",
    ".parquet",
    ".pdf",
    ".txt",
    ".docx",
} | set(SQLITE_EXTENSIONS)

#: 活动 DataFrame 的 checkpoint 文件名，用于重启后恢复。
WORKSPACE_STATE_NAME = "workspace_state.parquet"

#: 流式上传时的分块大小（1 MB），平衡内存占用和 I/O 次数。
_UPLOAD_CHUNK_SIZE = 1024 * 1024

#: 拒绝加载的最大列数，防止意外资源耗尽。
_MAX_COLUMNS = 1000

#: 超过此大小（字节）的 CSV/TSV 使用分块读取，避免 pandas 解析时
#: 在内存中构建中间数据结构导致瞬时内存尖峰（可达文件大小的 3-5 倍）。
#: 分块读取用 TextFileReader 流式解析，每块读入后立即 append，峰值内存
#: 降为约 1.5 倍最终 DataFrame 大小。50MB 阈值覆盖大多数业务 CSV。
_LARGE_DELIMITED_THRESHOLD = 50 * 1024 * 1024

#: 分块读取的块大小（行数）。太小则 I/O 次数多，太大则峰值内存高。
#: 5 万行/块在 10 列场景下约 5-10MB/块，平衡两者。
_CHUNK_SIZE = 50_000

#: Profile 缓存最大条目数，超过后按 LRU 策略淘汰最旧条目。
#: 值为 4：覆盖常见场景（validate_dataset 用 sample_rows=5，finalize 用
#: sample_rows=5，inspect_data 工具可能用不同 sample_rows），留余量避免
#: 频繁淘汰导致缓存命中率下降。
_PROFILE_CACHE_MAX_ENTRIES = 4

#: CSV 编码探测顺序：UTF-8 BOM → UTF-8 → GB18030（覆盖中文 Windows 场景）。
_CSV_ENCODING_CANDIDATES = ("utf-8-sig", "utf-8", "gb18030")

#: profile() 中深度内存统计（memory_usage(deep=True)）的单元格上限。
#: deep=True 需要逐个遍历 Python 对象（object 列每个字符串都要 sizeof），
#: 大表（如 50 万行 × 30 列）会卡住上传接口数秒生成首次 profile。
#: 超过阈值时降级为 deep=False 估算（object 列按指针大小计，偏小但秒回）；
#: nunique / duplicated 保持全量——它们是 C 层哈希实现且图表语义防护
#: （标识符列/常量列判定）依赖精确的 unique 计数，不能采样。
_PROFILE_DEEP_MEMORY_MAX_CELLS = 5_000_000

#: 仅对前 N 列计算分布直方图 / 高频值等扩展画像，避免超宽表拖慢上传响应。
_PROFILE_SUMMARY_MAX_COLS = 60

#: 超过该行数时，直方图 / 分位数 / 偏态 / 高频值基于确定性 5 万行采样计算，
#: 保证 20 万行大表扩展画像仍控制在 <200ms 内；缺失数与唯一值仍保持全表精确。
_PROFILE_SAMPLE_MAX_ROWS = 50_000
_HISTOGRAM_BINS = 10
_TOP_VALUES_LIMIT = 5
_TOP_VALUE_MAX_CHARS = 60
_ID_COLUMN_RE = re.compile(r"(^|_)id$|uuid|order_?no|编号|单号|流水号|序号", re.IGNORECASE)
_DATE_STRING_RE = re.compile(
    r"^\d{4}[-/]\d{1,2}[-/]\d{1,2}(?:[ T]\d{1,2}:\d{2}(?::\d{2})?(?:\.\d+)?)?$"
)


def _round_finite(value: float, digits: int = 4) -> float | None:
    if not math.isfinite(value):
        return None
    return round(float(value), digits)


def _looks_like_date_strings(series: pd.Series) -> bool:
    sample = series.dropna().head(20)
    if sample.empty:
        return False
    texts = [str(item).strip() for item in sample]
    return all(bool(_DATE_STRING_RE.match(text)) for text in texts)


def _detect_column_role(
    series: pd.Series,
    non_null: int,
    unique_count: int,
    cardinality_ratio: float,
) -> str:
    """将列归类为 id / constant / numeric / datetime / categorical 五种语义角色。"""
    if non_null == 0 or unique_count <= 1:
        return "constant"
    if pd.api.types.is_datetime64_any_dtype(series) or isinstance(series.dtype, pd.PeriodDtype):
        return "datetime"
    if pd.api.types.is_bool_dtype(series):
        return "categorical"
    col_name = str(series.name or "")
    if pd.api.types.is_numeric_dtype(series):
        if pd.api.types.is_integer_dtype(series) and non_null >= 5 and cardinality_ratio >= 0.95:
            if _ID_COLUMN_RE.search(col_name):
                return "id"
            if (
                cardinality_ratio == 1.0
                and non_null >= 20
                and bool(series.dropna().is_monotonic_increasing)
            ):
                return "id"
        return "numeric"
    if _looks_like_date_strings(series):
        return "datetime"
    if non_null >= 5 and cardinality_ratio >= 0.95:
        if _ID_COLUMN_RE.search(col_name) or (cardinality_ratio >= 0.98 and non_null >= 20):
            return "id"
    return "categorical"


def _column_summary(
    series: pd.Series,
    total_rows: int,
    *,
    unique_count: int | None = None,
    missing_count: int | None = None,
    sampled: pd.Series | None = None,
) -> dict[str, Any]:
    """计算单列即时画像：语义角色、基数比、数值分布/直方图或分类高频值。

    对超过 50,000 行的列使用固定种子 (42) 采样计算直方图/分位数/偏态/高频值，
    兼顾 20 万行大表延迟 (<200ms) 与确定性可复现。分类高频值通过 ``mask_cell``
    做 PII 脱敏，避免原始手机号/邮箱/身份证进入 profile 或提示词。
    """
    missing = int(series.isna().sum()) if missing_count is None else int(missing_count)
    unique = int(series.nunique(dropna=True)) if unique_count is None else int(unique_count)
    non_null = max(int(total_rows) - missing, 0)
    cardinality_ratio = round(unique / max(non_null, 1), 4)
    role = _detect_column_role(series, non_null, unique, cardinality_ratio)

    summary: dict[str, Any] = {
        "cardinality_ratio": cardinality_ratio,
        "role": role,
    }

    if sampled is not None:
        work = sampled
    elif len(series) > _PROFILE_SAMPLE_MAX_ROWS:
        work = series.sample(n=_PROFILE_SAMPLE_MAX_ROWS, random_state=42)
    else:
        work = series

    if pd.api.types.is_numeric_dtype(series) and not pd.api.types.is_bool_dtype(series):
        vals = pd.to_numeric(work, errors="coerce").to_numpy(dtype=np.float64, copy=False)
        vals = vals[np.isfinite(vals)]
        if vals.size > 0:
            v_min = float(np.min(vals))
            v_max = float(np.max(vals))
            v_mean = float(np.mean(vals))
            q25, v_median, q75 = (float(item) for item in np.percentile(vals, [25, 50, 75]))
            v_std = float(np.std(vals, ddof=1)) if vals.size > 1 else 0.0
            skew_val = 0.0
            if vals.size >= 3 and v_std > 0:
                centered = vals - v_mean
                m2 = float(np.mean(centered * centered))
                if m2 > 0:
                    raw_skew = float(np.mean(centered**3)) / (m2**1.5)
                    if math.isfinite(raw_skew):
                        skew_val = round(raw_skew, 2)
            iqr = q75 - q25
            if iqr > 0:
                lower = q25 - 3.0 * iqr
                upper = q75 + 3.0 * iqr
                outliers = int(np.sum((vals < lower) | (vals > upper)))
                outlier_pct = round(outliers / vals.size * 100.0, 2)
            else:
                outlier_pct = 0.0

            for key, raw_num in (
                ("min", v_min),
                ("max", v_max),
                ("mean", v_mean),
                ("median", v_median),
                ("std", v_std),
            ):
                rounded = _round_finite(raw_num, 4)
                if rounded is not None:
                    summary[key] = rounded
            summary["skew"] = skew_val
            summary["outlier_pct"] = outlier_pct
            if v_max > v_min:
                counts, _ = np.histogram(vals, bins=_HISTOGRAM_BINS)
                summary["histogram"] = [int(c) for c in counts.tolist()]
    else:
        non_na = work.dropna()
        if not non_na.empty:
            counts = non_na.value_counts().head(_TOP_VALUES_LIMIT)
            col_name = str(series.name or "")
            top_values: list[dict[str, Any]] = []
            for raw_val, count in counts.items():
                masked = str(mask_cell(col_name, raw_val))
                if len(masked) > _TOP_VALUE_MAX_CHARS:
                    masked = masked[: _TOP_VALUE_MAX_CHARS - 1] + "…"
                top_values.append({"value": masked, "count": int(count)})
            summary["top_values"] = top_values

    return summary


class DataWorkspace:
    """单个分析会话的数据工作区，管理活动 DataFrame 和生成的产物文件。

    目录结构::

        <root>/<session_id>/
        ├── input/          # 上传的原始数据文件
        ├── artifacts/      # 图表、清洗数据、导出文件等产物
        └── workspace_state.parquet  # 活动 DataFrame 的 checkpoint

    生命周期：
        1. 构造时创建目录结构。
        2. load() 加载数据文件到内存。
        3. Agent 工具通过 dataframe 属性读写数据。
        4. save_checkpoint() / restore_checkpoint() 支持重启恢复。
        5. cleanup() 在会话过期时删除整个目录。
    """

    def __init__(self, root: str | Path, session_id: str | None = None) -> None:
        safe_id = re.sub(r"[^a-zA-Z0-9_-]", "_", session_id or uuid4().hex)
        self.root = Path(root).expanduser().resolve() / safe_id
        self.input_dir = self.root / "input"
        self.artifacts_dir = self.root / "artifacts"
        self.input_dir.mkdir(parents=True, exist_ok=True)
        self.artifacts_dir.mkdir(parents=True, exist_ok=True)
        self._df: pd.DataFrame | None = None
        self._source_row_count = 0
        self.source_path: Path | None = None
        self._artifacts: list[Artifact] = []
        # 候选数据集：分析工具（join/SQL 等）产出的派生表先落盘为候选，
        # 不直接接管主数据；用户（或模型显式调用 adopt 工具）确认后才采纳。
        # 结构：{文件名: {"rows": int, "note": str, "created_at": iso}}
        self._candidate_datasets: dict[str, dict[str, Any]] = {}
        self.load_warnings: list[str] = []
        # Profile 缓存：避免 finalize 等节点重复计算 profile（对大 DataFrame
        # 的 duplicated().sum() 和 nunique() 开销显著）。数据变更时自动失效。
        # 用 OrderedDict 实现 LRU：命中时 move_to_end，超容量时 popitem(last=False)。
        self._profile_cache: OrderedDict[int, dict[str, Any]] = OrderedDict()
        # 全量统计缓存：nunique()、duplicated().sum()、memory_usage() 等昂贵
        # 全表扫描独立于 sample_rows，单独缓存一份供不同 sample_rows 的
        # profile() 调用复用，避免 upload（sample_rows=5）和 GET session
        # （sample_rows=8）各扫一遍全表。
        self._cached_full_stats: dict[str, Any] | None = None
        self._cached_full_stats_version: int = -1
        self._df_version = 0  # 每次 setter 递增，避免 id() 复用导致过期缓存
        # 图表序号分配：ToolNode 并行执行同一轮多个 create_visualization 时，
        # 先读 count_artifacts 再拼文件名会竞态出重号（同类型图相互覆盖）。
        # 用锁 + 进程内高水位保证序号单调递增；磁盘扫描兼顾重启后延续。
        self._chart_index_lock = threading.Lock()
        self._chart_index_high_water = 0

    @property
    def dataframe(self) -> pd.DataFrame:
        if self._df is None:
            raise RuntimeError("尚未加载数据集。")
        return self._df

    @dataframe.setter
    def dataframe(self, value: pd.DataFrame) -> None:
        if not isinstance(value, pd.DataFrame):
            raise TypeError("工作区数据必须是 pandas DataFrame。")
        self._df = value
        self._df_version += 1
        # 数据变更时清除 profile 缓存，确保下次 profile() 反映最新数据。
        self._profile_cache.clear()
        self._cached_full_stats = None

    @property
    def artifacts(self) -> list[dict[str, str]]:
        return [item.as_dict() for item in self._artifacts]

    def count_artifacts(self, kind: str | None = None) -> int:
        """Count registered artifacts, optionally filtered by kind.

        Public accessor so tools and API code don't need to reach into the
        private ``_artifacts`` list. Filtering by kind lets callers answer
        "how many charts exist?" without materialising the full dict list.
        """
        if kind is None:
            return len(self._artifacts)
        return sum(1 for item in self._artifacts if item.kind == kind)

    def allocate_chart_index(self) -> int:
        """线程安全地分配全局递增的图表序号（从 1 开始）。

        首次调用时会扫描 artifacts 目录中现有 HTML 文件的尾号以校准
        高水位（支持服务重启后序号延续），后续分配仅在进程内递增计数器，
        不再重复扫描目录——即 O(1) 而非 O(n)。
        """
        with self._chart_index_lock:
            if self._chart_index_high_water == 0:
                # First allocation after init or restore: seed from disk.
                highest = 0
                try:
                    children = list(self.artifacts_dir.iterdir())
                except FileNotFoundError:
                    children = []
                for path in children:
                    if path.suffix.lower() != ".html":
                        continue
                    match = re.search(r"_(\d+)$", path.stem)
                    if match:
                        highest = max(highest, int(match.group(1)))
                self._chart_index_high_water = highest
            self._chart_index_high_water += 1
            return self._chart_index_high_water

    def register_artifact(self, path: str | Path, kind: str, description: str) -> Artifact:
        resolved = Path(path).resolve()
        if self.artifacts_dir.resolve() not in resolved.parents:
            raise ValueError("产物文件必须位于当前工作区 artifacts 目录内。")
        artifact = Artifact(resolved.name, kind, resolved, description)
        if all(existing.path != resolved for existing in self._artifacts):
            self._artifacts.append(artifact)
        return artifact

    def update_artifact_description(self, path: str | Path, description: str) -> None:
        """更新已注册产物的描述。

        图表编辑（改标题）后同步 description，让产物卡片标题、预览模态
        头部与导出的会话归档立即一致，而不是停留在编辑前的旧值。
        Artifact 是 frozen dataclass，用 replace 重建后原位替换。
        """
        from dataclasses import replace

        resolved = Path(path).resolve()
        for index, item in enumerate(self._artifacts):
            if item.path == resolved:
                self._artifacts[index] = replace(item, description=description)
                return

    def save_upload(self, filename: str, content: bytes) -> Path:
        safe_name = re.sub(r"[^\w.\-()\u4e00-\u9fff]", "_", Path(filename).name)
        if Path(safe_name).suffix.lower() not in SUPPORTED_EXTENSIONS:
            raise ValueError(f"不支持的文件类型。支持：{', '.join(sorted(SUPPORTED_EXTENSIONS))}")
        destination = (self.input_dir / safe_name).resolve()
        # 大文件写入被中断时不要把半截数据留在 input 目录里冒充完整上传；
        # 唯一后缀避免两个并发上传同名文件时互相截断对方的 .part。
        temporary = destination.with_name(f"{destination.name}.{uuid4().hex[:8]}.part")
        try:
            temporary.write_bytes(content)
            temporary.replace(destination)
        finally:
            temporary.unlink(missing_ok=True)
        return destination

    def save_upload_stream(self, filename: str, stream: Any, max_bytes: int) -> Path:
        """流式写入上传文件，避免在内存中复制整个文件。

        以 _UPLOAD_CHUNK_SIZE 分块读取，超过 max_bytes 时立即报错并清理
        已写入的部分文件。

        Args:
            filename: 原始文件名。
            stream: 文件类对象（支持 read(size)）。
            max_bytes: 允许的最大字节数。

        Returns:
            写入的目标文件路径。

        Raises:
            ValueError: 文件类型不支持或超过大小限制。
        """
        safe_name = re.sub(r"[^\w.\-()\u4e00-\u9fff]", "_", Path(filename).name)
        if Path(safe_name).suffix.lower() not in SUPPORTED_EXTENSIONS:
            raise ValueError(f"不支持的文件类型。支持：{', '.join(sorted(SUPPORTED_EXTENSIONS))}")
        destination = (self.input_dir / safe_name).resolve()
        temporary = destination.with_name(f"{destination.name}.{uuid4().hex[:8]}.part")
        total = 0
        try:
            with temporary.open("wb") as target:
                while True:
                    chunk = stream.read(_UPLOAD_CHUNK_SIZE)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > max_bytes:
                        raise ValueError(f"文件不能超过 {max_bytes // (1024 * 1024)}MB。")
                    target.write(chunk)
            temporary.replace(destination)
        except Exception:
            temporary.unlink(missing_ok=True)
            raise
        return destination

    @staticmethod
    def _check_upload_dimensions(rows: int, columns: int, max_rows: int, max_cells: int) -> None:
        if columns > _MAX_COLUMNS:
            raise ValueError(f"列数超过 {_MAX_COLUMNS}，拒绝加载以防止意外资源耗尽。")
        if rows > max_rows or rows * columns > max_cells:
            raise ValueError(
                f"数据规模超过限制：最多 {max_rows:,} 行或 {max_cells:,} 个单元格。"
            )

    def check_source_limits(self, source: str | Path, *, max_rows: int, max_cells: int) -> None:
        """在完整 DataFrame 解析前检查高危格式的规模。

        Excel/Parquet 先读元数据或只读行流；PDF 逐页累计；DOCX 直接流式读取
        XML，绝不先构造完整 DOM。XLSX/DOCX 还限制 ZIP 解压后总字节数，避免
        压缩炸弹在主进程展开。通过后 ``load`` 再执行原有解析与最终规模复核。
        """
        path = Path(source).expanduser().resolve()
        suffix = path.suffix.lower()
        check = self._check_upload_dimensions

        if suffix in {".xlsx", ".docx"}:
            # 小配置对应更严格的解压预算；默认配置最高 512 MiB。
            archive_budget = min(
                512 * 1024 * 1024,
                max(16 * 1024 * 1024, int(max_cells) * 64),
            )
            with zipfile.ZipFile(path) as archive:
                uncompressed = 0
                for member in archive.infolist():
                    uncompressed += member.file_size
                    if uncompressed > archive_budget:
                        raise ValueError(
                            "Office 文件解压后规模超过限制，拒绝解析可能的压缩炸弹。"
                        )

        if suffix == ".parquet":
            import pyarrow.parquet as pq

            # 仅读取 footer，不把列块解压进主进程。
            metadata = pq.ParquetFile(path).metadata
            check(metadata.num_rows, metadata.num_columns, max_rows, max_cells)
            return

        if suffix == ".xlsx":
            from openpyxl import load_workbook

            workbook = load_workbook(path, read_only=True, data_only=True)
            try:
                if not workbook.worksheets:
                    return
                # pandas 默认只读第一张表；read_only 行流不会创建完整单元格矩阵。
                sheet = workbook.worksheets[0]
                rows = 0
                columns = 0
                for index, row in enumerate(sheet.iter_rows()):
                    columns = max(columns, len(row))
                    if index > 0:
                        rows += 1
                    check(rows, columns, max_rows, max_cells)
            finally:
                workbook.close()
            return

        if suffix == ".xls":
            import xlrd

            # BIFF 工作簿由 xlrd 按需读取；在 pandas 构造 DataFrame 前检查维度。
            workbook = xlrd.open_workbook(str(path), on_demand=True)
            try:
                if workbook.nsheets:
                    sheet = workbook.sheet_by_index(0)
                    check(max(0, sheet.nrows - 1), sheet.ncols, max_rows, max_cells)
            finally:
                workbook.release_resources()
            return

        if suffix == ".pdf":
            import pdfplumber

            table_rows = 0
            columns = 0
            with pdfplumber.open(path) as pdf:
                for page in pdf.pages:
                    for table in page.extract_tables():
                        if not table or len(table) < 2:
                            continue
                        table_rows += len(table) - 1
                        columns = max(columns, len(table[0]))
                        check(table_rows, columns, max_rows, max_cells)
            if table_rows == 0:
                # 与 _read_pdf 一致：完全没有表格时才按文本行统计。
                text_rows = 0
                with pdfplumber.open(path) as pdf:
                    for page in pdf.pages:
                        text = page.extract_text()
                        if text:
                            text_rows += len(text.splitlines())
                            check(text_rows, 1, max_rows, max_cells)
            return

        if suffix != ".docx":
            return

        # 只保留计数器，不把 python-docx 的完整 XML DOM 建到主进程里。
        table_rows = 0
        paragraph_rows = 0
        columns = 0
        table_depth = 0
        current_table_rows = 0
        current_row_cells = 0
        paragraph_has_text = False
        with zipfile.ZipFile(path) as archive:
            with archive.open("word/document.xml") as document_xml:
                events = ("start", "end")
                for event, element in ET.iterparse(document_xml, events=events):
                    tag = element.tag.rsplit("}", 1)[-1]
                    if event == "start":
                        if tag == "tbl":
                            if table_depth == 0:
                                current_table_rows = 0
                            table_depth += 1
                        elif tag == "tr" and table_depth == 1:
                            current_row_cells = 0
                        elif tag == "p":
                            paragraph_has_text = False
                        continue

                    if tag == "t" and element.text and element.text.strip():
                        paragraph_has_text = True
                    elif tag == "tc" and table_depth == 1:
                        current_row_cells += 1
                    elif tag == "tr" and table_depth == 1:
                        current_table_rows += 1
                        columns = max(columns, current_row_cells)
                        if current_table_rows > 1:
                            table_rows += 1
                            check(table_rows, columns, max_rows, max_cells)
                    elif tag == "p" and table_depth == 0 and paragraph_has_text:
                        paragraph_rows += 1
                    elif tag == "tbl":
                        table_depth -= 1
                    element.clear()
        if table_rows == 0:
            check(paragraph_rows, 1, max_rows, max_cells)

    def load(self, source: str | Path, copy_into_workspace: bool = False) -> dict[str, Any]:
        """加载数据文件到工作区并返回数据概况。

        支持结构化表格（CSV/TSV/Excel/Parquet/JSON/JSONL）与非结构化数据
        （PDF 表格提取、TXT 行式文本、DOCX Word 表格）。
        加载失败时抛出 ValueError 或 FileNotFoundError，不会留下部分状态。

        Args:
            source: 数据文件路径。
            copy_into_workspace: 是否将文件复制到 input/ 目录（部署场景用）。

        Returns:
            数据概况字典（同 profile() 返回值）。

        Raises:
            FileNotFoundError: 文件不存在。
            ValueError: 格式不支持、解析失败、列数超限。
        """
        path = Path(source).expanduser().resolve()
        if not path.is_file():
            raise FileNotFoundError(f"数据文件不存在：{path}")
        suffix = path.suffix.lower()
        if suffix not in SUPPORTED_EXTENSIONS:
            raise ValueError(
                f"不支持 {suffix} 文件。支持：{', '.join(sorted(SUPPORTED_EXTENSIONS))}"
            )
        if copy_into_workspace and self.input_dir.resolve() not in path.parents:
            target = self.input_dir / path.name
            shutil.copy2(path, target)
            path = target.resolve()

        self.load_warnings = []
        df, warnings = self._read_table(path)
        self.load_warnings.extend(warnings)
        # 通过 setter 赋值，确保 _profile_cache 被清除（虽然 load 是首次设置，
        # 缓存此时为空，但走 setter 保持一致性，避免未来重构引入缓存失效 bug）。
        self.dataframe = df
        self._source_row_count = len(df)
        self.source_path = path
        return self.profile(sample_rows=5)

    def _read_table(self, path: Path) -> tuple[pd.DataFrame, list[str]]:
        """把数据文件解析为 DataFrame，不产生任何工作区状态变更。

        ``load`` 与 ``read_source`` 共用此入口：前者把结果设为活动数据集，
        后者只返回副本——跨源合并需要在不触碰主数据的前提下读取第二张表。

        Args:
            path: 已确认存在的文件路径。

        Returns:
            ``(DataFrame, 加载警告列表)``。警告由调用方决定记录还是忽略，
            避免读取第二张表时把它的列名问题写进主数据的加载警告。

        Raises:
            ValueError: 扩展名不支持、解析失败、无有效列或列数超限。
        """
        suffix = path.suffix.lower()
        if suffix not in SUPPORTED_EXTENSIONS:
            raise ValueError(
                f"不支持 {suffix} 文件。支持：{', '.join(sorted(SUPPORTED_EXTENSIONS))}"
            )
        warnings: list[str] = []
        try:
            if suffix in {".csv", ".tsv"}:
                df = self._read_delimited(path, suffix)
            elif suffix in {".xlsx", ".xls"}:
                df = pd.read_excel(path)
            elif suffix == ".parquet":
                df = pd.read_parquet(path)
            elif suffix == ".jsonl":
                df = pd.read_json(path, lines=True)
            elif suffix == ".json":
                try:
                    df = pd.read_json(path)
                except ValueError:
                    df = pd.read_json(path, lines=True)
            elif suffix == ".pdf":
                df = self._read_pdf(path)
            elif suffix == ".txt":
                df = self._read_text(path)
            elif suffix == ".docx":
                df = self._read_docx(path)
            elif suffix in SQLITE_EXTENSIONS:
                # SQLite 走专门的只读通道，默认载入行数最多的表；选中了哪张表、
                # 库中一共几张表都写进警告，避免用户误以为载入的是另一张主表。
                df, sqlite_warnings = read_default_table(path)
                warnings.extend(sqlite_warnings)
            else:  # pragma: no cover - 已被 SUPPORTED_EXTENSIONS 守护
                raise ValueError(f"未实现的格式：{suffix}")
        except (pd.errors.ParserError, UnicodeDecodeError, ValueError) as exc:
            raise ValueError(f"文件格式无法解析：{exc}") from exc

        if df.empty and len(df.columns) == 0:
            raise ValueError("数据文件为空或无法识别出列。")
        if len(df.columns) > _MAX_COLUMNS:
            raise ValueError(f"列数超过 {_MAX_COLUMNS}，拒绝加载以防止意外资源耗尽。")
        if not df.columns.is_unique:
            # PDF/DOCX 表格提取或 JSON 数据可能产生重复列名：重复列在
            # to_dict(orient="records") 序列化时会被 pandas 静默丢弃，
            # profile 的 column_info 也会错位。加载时统一加序号去重。
            seen: dict[str, int] = {}
            normalized: list[str] = []
            for value in df.columns:
                base = str(value).strip() or "column"
                seen[base] = seen.get(base, 0) + 1
                normalized.append(base if seen[base] == 1 else f"{base}_{seen[base]}")
            df.columns = normalized
            warnings.append("检测到重复列名，已自动加序号区分。")
        return df, warnings

    def read_source(self, path: str | Path) -> pd.DataFrame:
        """读取一张数据表并返回，不改变活动数据集或其他工作区状态。

        Args:
            path: 数据文件路径。

        Returns:
            解析后的 DataFrame。

        Raises:
            FileNotFoundError: 文件不存在。
            ValueError: 扩展名不支持或解析失败。
        """
        resolved = Path(path).expanduser().resolve()
        if not resolved.is_file():
            raise FileNotFoundError(f"数据文件不存在：{resolved}")
        df, _warnings = self._read_table(resolved)
        return df

    def adopt_dataset(
        self, dataframe: pd.DataFrame, *, reset_source_baseline: bool = False
    ) -> None:
        """把一张新表设为活动数据集。
        Args:
            dataframe: 新的活动数据集。
            reset_source_baseline: 是否同时重置 ``source_row_count`` 基线。

        基线重置的必要性：跨源合并会显著改变行数规模。若沿用原始上传行数，
        合并后行数远小于原始行数时，clean_data 的 20% 安全下限会基于旧基数
        计算，连去重都会被拒绝；反之合并放大行数时下限又失去约束意义。
        因此合并工具在护栏校验通过后显式重置基线，让后续清洗以合并结果为
        新基准；调用方需自行保证重置发生在护栏之后。
        """
        self.dataframe = dataframe
        if reset_source_baseline:
            self._source_row_count = len(dataframe)

    # ------------------------------------------------------------------
    # 候选数据集（派生表显式采纳）
    # ------------------------------------------------------------------

    @property
    def candidate_datasets(self) -> list[dict[str, Any]]:
        """当前待采纳的候选数据集列表（按登记顺序）。"""
        return [
            {"name": name, **info} for name, info in self._candidate_datasets.items()
        ]

    def register_candidate_dataset(self, name: str, rows: int, note: str = "") -> None:
        """登记一个候选数据集（不改变活动数据集）。"""
        self._candidate_datasets[name] = {
            "rows": int(rows),
            "note": note,
            "created_at": datetime.now().isoformat(timespec="seconds"),
        }

    def clear_candidate_dataset(self, name: str) -> None:
        self._candidate_datasets.pop(name, None)

    def restore_candidates(self, candidates: Any) -> None:
        """从 session.json 恢复候选数据集登记（服务重启后仍可见）。

        兼容两种落盘形态：list[dict]（含 name 键）与 dict[name, info]。
        """
        if isinstance(candidates, dict):
            candidates = [
                {"name": name, **(info if isinstance(info, dict) else {})}
                for name, info in candidates.items()
            ]
        if not isinstance(candidates, list):
            return
        for item in candidates:
            if isinstance(item, dict) and isinstance(item.get("name"), str):
                name = item["name"]
                self._candidate_datasets[name] = {
                    "rows": int(item.get("rows", 0)),
                    "note": str(item.get("note", "")),
                    "created_at": str(item.get("created_at", "")),
                }

    def adopt_candidate(self, name: str) -> dict[str, Any]:
        """把候选数据集（或产物中的任意数据文件）采纳为活动数据集。

        Returns:
            {"name": ..., "before_rows": ..., "after_rows": ...}。

        Raises:
            FileNotFoundError: 候选文件不在产物目录中。
            ValueError: 文件解析失败。
        """
        path = self.artifacts_dir / Path(name).name
        if not path.is_file():
            raise FileNotFoundError(f"候选数据集不存在：{name}")
        before_rows = len(self.dataframe)
        frame = self.read_source(path)
        self.adopt_dataset(frame.reset_index(drop=True), reset_source_baseline=True)
        self.clear_candidate_dataset(path.name)
        # 采纳后立即落 checkpoint，避免"界面显示已采纳、重启又回滚"。
        self.save_checkpoint()
        return {
            "name": path.name,
            "before_rows": before_rows,
            "after_rows": len(frame),
        }

    def sync_artifacts_from_disk(self) -> int:
        """把产物目录里未被注册的文件补登记进内存注册表。

        修复"文件已落盘但产物页为 0"：任何写盘方（手工放文件、外部脚本、
        旧版本进程）都不该依赖服务端内存是否记得它。restore_artifacts 对
        已注册路径是幂等的（register_artifact 按路径去重），因此反复调用安全。

        Returns:
            本次新登记的文件数。
        """
        before = len(self._artifacts)
        self.restore_artifacts()
        return len(self._artifacts) - before

    @staticmethod
    def _sniff_encoding(path: Path) -> str:
        """Read the first 8 KB to determine the file encoding.

        Returns the first encoding from ``_CSV_ENCODING_CANDIDATES`` that
        successfully decodes the sample, or ``'utf-8'`` as a fallback.
        """
        with open(path, "rb") as fh:
            raw = fh.read(8192)
        for enc in _CSV_ENCODING_CANDIDATES:
            try:
                raw.decode(enc)
                return enc
            except UnicodeDecodeError:
                continue
        return "utf-8"

    @staticmethod
    def _sniff_delimiter(path: Path, encoding: str) -> str:
        """Sniff CSV delimiter from the first 8 KB of text.

        Uses ``csv.Sniffer`` to detect the separator. Falls back to ``','``
        when sniffing fails (single-column CSV, empty files, etc.).
        """
        with open(path, encoding=encoding) as fh:
            sample = fh.read(8192)
        try:
            dialect = _csv.Sniffer().sniff(sample, delimiters=",\t|;")
            return dialect.delimiter
        except _csv.Error:
            return ","

    def _read_delimited(self, path: Path, suffix: str) -> pd.DataFrame:
        """读取分隔符文件，嗅探编码和分隔符后一次解析。

        - 从文件前 8 KB 嗅探编码，避免按 3 种候选编码各读一遍文件。
        - CSV 文件（suffix 不是 .tsv）从首 8 KB 嗅探分隔符，直接用 C 引擎
          （速度约为 Python 引擎的 3-5 倍）解析，避免 sep=None 的 auto-detect
          走 Python 引擎。
        - 大文件（超 ``_LARGE_DELIMITED_THRESHOLD``）使用分块流式读取。
        - 首次尝试严格模式（on_bad_lines='error'），失败后回退到跳过坏行
          并记录警告。
        """
        encoding = self._sniff_encoding(path)
        if suffix == ".tsv":
            sep: str = "\t"
        else:
            sep = self._sniff_delimiter(path, encoding)
        file_size = path.stat().st_size
        use_chunks = file_size > _LARGE_DELIMITED_THRESHOLD
        kwargs: dict[str, Any] = {"encoding": encoding, "on_bad_lines": "error"}
        # Use C engine with explicit sep — it is 3-5× faster than the Python
        # engine used by sep=None auto-detection.
        if not use_chunks:
            kwargs["engine"] = "c"
            kwargs["sep"] = sep
        try:
            if use_chunks:
                reader_kwargs = {**kwargs, "chunksize": _CHUNK_SIZE}
                chunks: list[pd.DataFrame] = []
                for chunk in pd.read_csv(path, sep=sep, engine="python", **reader_kwargs):  # type: ignore[arg-type]
                    chunks.append(chunk)
                df: pd.DataFrame = (
                    pd.concat(chunks, ignore_index=True) if chunks else pd.DataFrame()
                )
            else:
                df = pd.read_csv(path, **kwargs)  # type: ignore[arg-type]
            return _downcast_dtypes(df)
        except pd.errors.ParserError:
            try:
                if use_chunks:
                    reader_kwargs["on_bad_lines"] = "skip"
                    chunks = []
                    for chunk in pd.read_csv(path, sep=sep, engine="python", **reader_kwargs):  # type: ignore[arg-type]
                        chunks.append(chunk)
                    repaired = pd.concat(chunks, ignore_index=True) if chunks else pd.DataFrame()
                else:
                    kwargs["on_bad_lines"] = "skip"
                    kwargs["engine"] = "c"
                    repaired = pd.read_csv(path, **kwargs)  # type: ignore[arg-type]
                repaired = _downcast_dtypes(repaired)
            except pd.errors.ParserError:
                raise ValueError("文件格式无法解析，请检查数据格式。") from None
            self.load_warnings.append("文件包含格式异常行，已跳过无法解析的记录。")
            return repaired
        except UnicodeDecodeError:
            raise ValueError(
                "无法识别文件编码：已尝试 UTF-8、GB18030 等常见编码均失败。"
                "请用 Excel 或文本编辑器将文件另存为 UTF-8 编码的 CSV 后重新上传。"
            ) from None

    def _read_pdf(self, path: Path) -> pd.DataFrame:
        """从 PDF 文件提取表格数据。

        使用 pdfplumber 逐页提取表格，多页表格自动拼接。
        若 PDF 中无表格（纯文本 PDF），回退为按行提取文本到单列 DataFrame。
        """
        import pdfplumber

        tables: list[pd.DataFrame] = []
        with pdfplumber.open(path) as pdf:
            for page in pdf.pages:
                page_tables = page.extract_tables()
                for table in page_tables:
                    if not table or len(table) < 2:
                        continue
                    # 首行作为表头，其余为数据行
                    header = [str(c or f"列{i + 1}").strip() for i, c in enumerate(table[0])]
                    data = table[1:]
                    df_page = pd.DataFrame(data, columns=header)
                    tables.append(df_page)

        if tables:
            # 多表格拼接：列名对齐取并集，缺失列填 NaN
            df = pd.concat(tables, ignore_index=True)
            self.load_warnings.append(f"从 PDF 提取了 {len(tables)} 个表格，共 {len(df)} 行。")
            return df

        # 回退：PDF 无表格，按行提取纯文本
        lines: list[str] = []
        with pdfplumber.open(path) as pdf:
            for page in pdf.pages:
                text = page.extract_text()
                if text:
                    lines.extend(text.splitlines())
        if not lines:
            raise ValueError("PDF 文件中未找到表格或文本内容。")
        self.load_warnings.append("PDF 中未检测到表格，已按行提取文本内容。")
        return pd.DataFrame({"文本": lines})

    def _read_text(self, path: Path, max_lines: int = 500_000) -> pd.DataFrame:
        """读取纯文本文件，按行解析为单列 DataFrame。

        自动探测编码（与 CSV 相同的候选列表）。超长文件截断到 max_lines 行
        并记录警告，防止日志类文件撑爆内存。
        """
        last_error: Exception | None = None
        for encoding in _CSV_ENCODING_CANDIDATES:
            try:
                with open(path, encoding=encoding) as f:
                    # 逐行读取并计数：readlines(hint) 的 hint 是字节数而非行数，
                    # 用它做行数上限会按字节截断（中文 UTF-8 下实际行数远小于上限）。
                    lines: list[str] = []
                    for _line in f:
                        lines.append(_line)
                        if len(lines) > max_lines:
                            break
                truncated = len(lines) > max_lines
                if truncated:
                    lines = lines[:max_lines]
                    self.load_warnings.append(
                        f"文本文件超过 {max_lines} 行，已截断。请使用更专业的日志分析工具处理超大文件。"
                    )
                # 去除行尾换行符，空行保留为空字符串
                content = [line.rstrip("\n\r") for line in lines]
                if not content:
                    raise ValueError("文本文件为空。")
                return pd.DataFrame({"文本": content})
            except UnicodeDecodeError as exc:
                last_error = exc
        raise ValueError(
            "无法识别文本文件编码：已尝试 UTF-8、GB18030 等常见编码均失败。"
            f"（技术详情：{last_error}）"
        )

    def _read_docx(self, path: Path) -> pd.DataFrame:
        """从 Word 文档提取表格数据。

        使用 python-docx 读取文档中的所有表格，多表格自动拼接。
        若文档中无表格，回退为按段落提取文本到单列 DataFrame。
        """
        import docx

        doc = docx.Document(str(path))
        tables: list[pd.DataFrame] = []

        for table in doc.tables:
            if len(table.rows) < 2:
                continue
            # 首行作为表头
            header = [
                cell.text.strip() or f"列{i + 1}" for i, cell in enumerate(table.rows[0].cells)
            ]
            data = [[cell.text.strip() for cell in row.cells] for row in table.rows[1:]]
            tables.append(pd.DataFrame(data, columns=header))

        if tables:
            df = pd.concat(tables, ignore_index=True)
            self.load_warnings.append(f"从 Word 文档提取了 {len(tables)} 个表格，共 {len(df)} 行。")
            return df

        # 回退：文档无表格，按段落提取文本
        paragraphs = [p.text.strip() for p in doc.paragraphs if p.text.strip()]
        if not paragraphs:
            raise ValueError("Word 文档中未找到表格或文本内容。")
        self.load_warnings.append("Word 文档中未检测到表格，已按段落提取文本内容。")
        return pd.DataFrame({"文本": paragraphs})

    def repair_format(
        self,
        *,
        normalize_missing: bool = True,
        trim_strings: bool = True,
        parse_numeric: bool = True,
        parse_dates: bool = True,
        normalize_column_names: bool = False,
    ) -> dict[str, Any]:
        """Apply conservative, auditable repairs for unambiguous formatting issues."""
        df = self.dataframe.copy()
        before = {
            "rows": len(df),
            "columns": len(df.columns),
            "missing": int(df.isna().sum().sum()),
        }
        changes: list[str] = []
        warnings: list[str] = []

        if normalize_column_names:
            original = list(df.columns)
            normalized: list[str] = []
            seen: dict[str, int] = {}
            for value in original:
                base = (
                    re.sub(r"[^\w\u4e00-\u9fff]+", "_", str(value).strip().lower()).strip("_")
                    or "column"
                )
                seen[base] = seen.get(base, 0) + 1
                normalized.append(base if seen[base] == 1 else f"{base}_{seen[base]}")
            if normalized != original:
                df.columns = normalized
                changes.append("规范化列名并处理重复列名")

        if trim_strings:
            string_columns = list(df.select_dtypes(include=["object", "string"]).columns)
            trimmed = 0
            for column in string_columns:
                original_values = df[column].copy()
                df[column] = df[column].map(
                    lambda value: value.strip() if isinstance(value, str) else value
                )
                if not df[column].equals(original_values):
                    trimmed += 1
            if trimmed:
                changes.append(f"清理 {trimmed} 个文本列首尾空格")

        if normalize_missing:
            missing_tokens = {"", "na", "n/a", "null", "none", "nan", "<na>"}
            normalized_missing = 0
            for column in df.select_dtypes(include=["object", "string"]).columns:
                values = df[column].astype("string")
                mask = values.str.strip().str.lower().isin(missing_tokens)
                normalized_missing += int(mask.sum())
                df.loc[mask, column] = pd.NA
            if normalized_missing:
                changes.append(f"将 {normalized_missing} 个明确缺失标记统一为空值")

        if parse_numeric:
            # Skip columns that carry semantic suffixes (units like kg, 元,
            # °C, km/h, ...) since converting them would silently drop the
            # unit and corrupt the data. Only currency prefixes and thousands
            # separators are considered unambiguous and get stripped.
            unit_residual_pattern = re.compile(r"^[\s¥￥$€]*[+-]?[\d.,]+(?:[eE][+-]?\d+)?")
            for column in list(df.select_dtypes(include=["object", "string"]).columns):
                series = df[column]
                non_empty = series.dropna()
                if non_empty.empty:
                    continue
                text = non_empty.astype("string").str.strip()
                if text.str.contains("%", regex=False).any() or text.str.match(r"^0\d+$").any():
                    continue
                stripped = text.str.replace(",", "", regex=False).str.replace(
                    r"^[¥￥$€]\s*", "", regex=True
                )
                # After removing the leading number, anything non-empty that
                # remains is a unit suffix -> skip the column.
                residual = stripped.str.replace(unit_residual_pattern, "", regex=True).str.strip()
                if (residual.str.len() > 0).any():
                    continue
                candidate = pd.to_numeric(stripped, errors="coerce")
                if candidate.notna().all():
                    df[column] = pd.to_numeric(
                        df[column]
                        .astype("string")
                        .str.strip()
                        .str.replace(",", "", regex=False)
                        .str.replace(r"^[¥￥$€]\s*", "", regex=True),
                        errors="coerce",
                    )
                    changes.append(f"将格式明确的数值列 {column} 转为数值类型")

        if parse_dates:
            for column in list(df.select_dtypes(include=["object", "string"]).columns):
                if not re.search(r"date|time|日期|时间", str(column), flags=re.IGNORECASE):
                    continue
                non_empty = df[column].dropna()
                if non_empty.empty:
                    continue
                try:
                    parsed = pd.to_datetime(non_empty, errors="coerce", format="mixed")
                except (TypeError, ValueError):
                    parsed = pd.to_datetime(non_empty, errors="coerce")
                if parsed.notna().all():
                    df[column] = pd.to_datetime(df[column], errors="coerce", format="mixed")
                    changes.append(f"将日期列 {column} 转为日期时间类型")
                else:
                    warnings.append(f"日期列 {column} 存在无法确认的值，未自动转换。")

        changed = bool(changes)
        output: Path | None = None
        if changed:
            self.dataframe = df.reset_index(drop=True)
            output = self.save_dataframe("format_repaired.csv")
        after = {
            "rows": len(self.dataframe),
            "columns": len(self.dataframe.columns),
            "missing": int(self.dataframe.isna().sum().sum()),
        }
        return {
            "status": "ok",
            "changed": changed,
            "before": before,
            "after": after,
            "changes": changes,
            "warnings": warnings,
            "output": str(output) if output else None,
        }

    def _compute_full_stats(self) -> dict[str, Any]:
        """Compute expensive full-table stats once and cache across sample_rows.

        ``nunique()`` and ``duplicated().sum()`` both do full-table scans.
        When ``profile(sample_rows=5)`` and ``profile(sample_rows=8)`` are
        called in succession (upload + session GET), caching these avoids
        scanning the table twice.
        """
        if (
            self._cached_full_stats is not None
            and self._cached_full_stats_version == self._df_version
        ):
            return self._cached_full_stats
        df = self.dataframe
        missing = df.isna().sum()
        unique = df.nunique(dropna=True)
        deep_memory = len(df) * max(len(df.columns), 1) <= _PROFILE_DEEP_MEMORY_MAX_CELLS
        missing_values = list(missing)
        unique_values = list(unique)
        dtype_values = list(df.dtypes)
        total_rows = len(df)
        sample_df = (
            df.sample(n=_PROFILE_SAMPLE_MAX_ROWS, random_state=42)
            if total_rows > _PROFILE_SAMPLE_MAX_ROWS
            else None
        )
        column_info: list[dict[str, Any]] = []
        for i, column in enumerate(df.columns):
            col_missing = int(missing_values[i])
            col_unique = int(unique_values[i])
            entry: dict[str, Any] = {
                "name": str(column),
                "dtype": str(dtype_values[i]),
                "missing": col_missing,
                "missing_pct": round(float(col_missing / max(total_rows, 1) * 100), 2),
                "unique": col_unique,
            }
            series = df.iloc[:, i]
            if i < _PROFILE_SUMMARY_MAX_COLS:
                entry.update(
                    _column_summary(
                        series,
                        total_rows,
                        unique_count=col_unique,
                        missing_count=col_missing,
                        sampled=sample_df.iloc[:, i] if sample_df is not None else None,
                    )
                )
            else:
                non_null = max(total_rows - col_missing, 0)
                cardinality_ratio = round(col_unique / max(non_null, 1), 4)
                entry["cardinality_ratio"] = cardinality_ratio
                entry["role"] = _detect_column_role(series, non_null, col_unique, cardinality_ratio)
            column_info.append(entry)
        stats = {
            # 只给文件名：完整路径含服务器目录与本机用户名，且没有任何调用方读取它。
            "source": self.source_path.name if self.source_path else None,
            "rows": len(df),
            "columns": len(df.columns),
            "duplicate_rows": int(df.duplicated().sum()),
            "memory_mb": round(float(df.memory_usage(deep=deep_memory).sum() / 1024**2), 3),
            "load_warnings": list(self.load_warnings),
            "column_info": column_info,
        }
        self._cached_full_stats = stats
        self._cached_full_stats_version = self._df_version
        return stats

    def profile(self, sample_rows: int = 5) -> dict[str, Any]:
        """计算并返回数据集概况，包含 LRU 缓存避免重复计算。

        缓存策略：以 (df_version, sample_rows) 为键，同一 DataFrame 对象且
        sample_rows 相同时直接返回缓存。dataframe setter 会自动清除缓存。
        最多保留 _PROFILE_CACHE_MAX_ENTRIES 个条目，超过后按 LRU 策略
        淘汰最久未使用的条目（而非全清重建），提升缓存命中率。

        昂贵全表扫描（nunique、duplicated、memory_usage）通过
        ``_compute_full_stats`` 单独缓存，不同 sample_rows 的调用复用同一份。

        Args:
            sample_rows: 返回的样例行数（1-20）。

        Returns:
            包含 rows、columns、column_info、duplicate_rows、memory_mb、
            sample 等字段的字典。
        """
        sample_rows = max(1, min(int(sample_rows), 20))
        # 使用 (df_version, sample_rows) 作为缓存键，df_version 在每次 setter
        # 递增，避免 id(df) 复用（Python GC 后 id 可能重复）导致过期缓存。
        cache_key = self._df_version * 100 + sample_rows
        cached = self._profile_cache.get(cache_key)
        if cached is not None:
            # LRU：命中时移到末尾，标记为最近使用。
            self._profile_cache.move_to_end(cache_key)
            return cached
        # Reuse expensive full-table stats (nunique, duplicated, memory)
        # across different sample_rows calls.
        stats = self._compute_full_stats()
        result = to_jsonable(
            {
                **stats,
                "sample": mask_sample_records(self.dataframe, sample_rows),
                "sample_masked": True,
            }
        )
        # LRU 淘汰：超容量时移除最旧条目（OrderedDict 首项），而非全清。
        # 全清会导致相邻两次不同 sample_rows 的调用互相淘汰，命中率归零。
        while len(self._profile_cache) >= _PROFILE_CACHE_MAX_ENTRIES:
            self._profile_cache.popitem(last=False)
        self._profile_cache[cache_key] = result
        return result

    def schema_graph(
        self,
        *,
        metrics: Sequence[MetricDefinition] | None = None,
        include_additional_sources: bool = True,
        max_additional_tables: int = 8,
        max_source_bytes: int = 10 * 1024 * 1024,
    ) -> SchemaGraph:
        """构建只读的多表 Schema / 外键 / 血缘 / 指标语义图，不修改工作区状态。"""
        from data_agent.audit_lineage import load_lineage
        from data_agent.metrics import load_metrics_for_workspace
        from data_agent.schema_graph import build_schema_graph
        from data_agent.sql_guard import quote_identifier
        from data_agent.sqlite_source import connect_readonly, list_tables

        tables: dict[str, pd.DataFrame] = {}
        lineage_entries: list[dict[str, Any] | tuple[str, str, str]] = []
        active_name = self.source_path.stem if self.source_path else "active"
        sqlite_loaded_tables = False

        if (
            include_additional_sources
            and self.source_path is not None
            and self.source_path.suffix.lower() in SQLITE_EXTENSIONS
            and self.source_path.is_file()
        ):
            try:
                conn = connect_readonly(self.source_path)
                try:
                    db_tables = list_tables(conn)[: max(1, max_additional_tables)]
                    if len(db_tables) >= 2:
                        for tname in db_tables:
                            tables[tname] = pd.read_sql_query(
                                f"SELECT * FROM {quote_identifier(tname)} LIMIT 5000",
                                conn,
                            )
                        active_name = db_tables[0]
                        sqlite_loaded_tables = True
                finally:
                    conn.close()
            except Exception:
                sqlite_loaded_tables = False

        if not sqlite_loaded_tables and self._df is not None:
            tables[active_name] = self._df

        if include_additional_sources:
            tabular_exts = {".csv", ".tsv", ".xlsx", ".xls", ".json", ".jsonl", ".parquet"}
            source_resolved = self.source_path.resolve() if self.source_path else None

            def _try_add_file(path: Path, *, is_candidate: bool) -> bool:
                if len(tables) >= max_additional_tables + 1:
                    return False
                if not path.is_file() or path.suffix.lower() not in tabular_exts:
                    return True
                if not is_candidate and source_resolved is not None and path.resolve() == source_resolved:
                    return True
                try:
                    if path.stat().st_size > max_source_bytes:
                        return True
                    frame, _ = self._read_table(path)
                except Exception:
                    return True
                table_key = path.stem if path.stem not in tables else path.name
                tables[table_key] = frame
                if is_candidate and active_name in tables and active_name != table_key:
                    lineage_entries.append((active_name, table_key, "derived_from"))
                return True

            input_files = sorted(self.input_dir.iterdir()) if self.input_dir.is_dir() else []
            for path in input_files:
                if not _try_add_file(path, is_candidate=False):
                    break
            for cand_name in list(self._candidate_datasets):
                if not _try_add_file(self.artifacts_dir / Path(cand_name).name, is_candidate=True):
                    break

        try:
            audit_lin = load_lineage(self.root)
        except (ValueError, OSError):
            audit_lin = None
        if audit_lin is not None and active_name in tables:
            lineage_entries.append({**audit_lin, "target": active_name})

        resolved_metrics = metrics
        if resolved_metrics is None:
            try:
                resolved_metrics = load_metrics_for_workspace(self.root)
            except (ValueError, OSError):
                resolved_metrics = []

        return build_schema_graph(
            tables,
            metrics=resolved_metrics,
            lineage=lineage_entries or None,
        )

    @property
    def source_row_count(self) -> int:
        """Number of rows loaded from the uploaded source before agent mutations."""
        return self._source_row_count

    def save_dataframe(
        self,
        filename: str = "cleaned_data.csv",
        dataframe: pd.DataFrame | None = None,
        description: str = "清洗或变换后的数据集",
    ) -> Path:
        safe_name = re.sub(r"[^\w.\-\u4e00-\u9fff]", "_", Path(filename).name)
        path = (self.artifacts_dir / safe_name).resolve()
        frame = self.dataframe if dataframe is None else dataframe
        suffix = path.suffix.lower()
        if suffix == ".csv":
            frame.to_csv(path, index=False, encoding="utf-8-sig")
        elif suffix == ".xlsx":
            frame.to_excel(path, index=False)
        elif suffix == ".parquet":
            frame.to_parquet(path, index=False)
        else:
            raise ValueError("数据产物仅支持 .csv、.xlsx 或 .parquet。")
        self.register_artifact(path, "dataset", description)
        return path

    def ensure_plotly_bundle(self) -> Path | None:
        """Write the bundled Plotly.js once per workspace and reuse it for every chart.

        Returns the path to ``plotly.min.js`` inside this workspace's artifacts
        directory, or None when Plotly is not importable (extremely unlikely
        since it is a hard dependency). Each HTML artifact references this file
        relatively instead of inlining ~3 MB of JavaScript per chart.
        """
        try:
            from plotly.offline import get_plotlyjs
        except Exception:
            return None
        bundle = (self.artifacts_dir / PLOTLY_BUNDLE_NAME).resolve()
        if not bundle.exists():
            # 图表 HTML 引用这个本地 bundle；半截 JS 会让整个预览白屏。
            _atomic_write_text(bundle, get_plotlyjs())
        return bundle

    def ensure_echarts_bundle(self) -> Path | None:
        """Write the bundled ECharts.js once per workspace and reuse it.

        首次调用时从官方 CDN 下载 ``echarts.min.js`` 到 artifacts_dir，
        后续复用。下载失败时返回 None，调用方需 fallback 到 CDN URL
        直接引用（在线场景可用，离线场景报错）。与 plotly bundle 同目录
        共存，互不冲突。
        """
        return self._ensure_cdn_bundle(ECHARTS_BUNDLE_NAME, ECHARTS_CDN_URL)

    def _ensure_cdn_bundle(self, name: str, url: str) -> Path | None:
        """CDN bundle 的两级缓存：机器级共享缓存 → 会话 artifacts 目录。

        为什么不是每个会话各下一次：实测**每个新会话的首张 ECharts 图要多等
        ~6 秒**（1MB bundle 走 CDN），而这份文件对所有会话完全一样。现在下载
        只发生一次（存到 runs 根下的 ``_bundles``），各会话用硬链接/复制引用；
        服务启动时还会后台预热一次（见 api.lifespan），用户请求基本不再等待。
        离线且无缓存时返回 None，调用方按原逻辑 fallback 到 CDN 引用。

        顺序很关键：**先看本会话目录里有没有**，有就直接返回，绝不碰网络。
        否则"共享缓存是空的"会让已有 bundle 的会话也去下载一次——测试里
        表现为整个套件卡在 20 秒网络超时上（本地踩过一次）。
        """
        bundle = (self.artifacts_dir / name).resolve()
        if bundle.exists() and bundle.stat().st_size > MIN_BUNDLE_BYTES:
            return bundle
        shared = shared_bundle_path(self.root.parent, name)
        if not (shared.exists() and shared.stat().st_size > MIN_BUNDLE_BYTES):
            _download_bundle(url, shared)
        if shared.exists() and shared.stat().st_size > MIN_BUNDLE_BYTES:
            try:
                # 硬链接省磁盘；跨盘/不支持时退回复制
                if bundle.exists():
                    bundle.unlink()
                os.link(shared, bundle)
            except OSError:
                try:
                    shutil.copyfile(shared, bundle)
                except OSError:
                    return None
            return bundle
        return bundle if bundle.exists() and bundle.stat().st_size > 0 else None

    def ensure_echarts_gl_bundle(self) -> Path | None:
        """按需下载 echarts-gl 扩展 bundle，仅 3D 图表首次生成时触发。

        与 ``ensure_echarts_bundle`` 同策略：走机器级共享缓存（首次从 CDN
        下载一次，各会话硬链接引用，服务启动时后台预热），失败返回 None，
        调用方 fallback 到 CDN URL 直引。
        """
        return self._ensure_cdn_bundle(ECHARTS_GL_BUNDLE_NAME, ECHARTS_GL_CDN_URL)

    def snapshot_state(self) -> WorkspaceSnapshot:
        """Capture the active data, artifact files and the row baseline before one agent step.

        Returns a ``WorkspaceSnapshot`` carrying the DataFrame (copy-on-write-safe
        shallow copy), the set of existing artifact paths, the current ``_df_version``
        and the row baseline. ``restore_state`` uses the version to short-circuit
        DataFrame restoration when no mutation occurred through the setter; the
        baseline is always restored because it can be reset independently by
        ``adopt_dataset`` (cross-source joins).
        """
        try:
            files = {path.resolve() for path in self.artifacts_dir.iterdir() if path.is_file()}
        except FileNotFoundError:
            files = set()
        # pandas >= 2.3 (enabled by default in 3.0) uses copy-on-write:
        # any modification to the live DataFrame triggers a CoW copy within
        # the modified column, so the shallow-copy reference remains intact.
        return WorkspaceSnapshot(
            dataframe=self.dataframe.copy(deep=False),
            files=files,
            version=self._df_version,
            source_row_count=self._source_row_count,
        )

    def restore_state(self, snapshot: WorkspaceSnapshot) -> None:
        """Rollback data mutations and files created by a failed agent step."""
        dataframe, existing_files, snapshot_version, snapshot_source_rows = snapshot
        if self._df_version != snapshot_version:
            self.dataframe = dataframe
        # 基线在无数据变更时也还原：adopt_dataset 会改基线，而一条被回滚的
        # 合并步骤必须让基线同步回到合并前的规模。
        self._source_row_count = snapshot_source_rows
        try:
            children = list(self.artifacts_dir.iterdir())
        except FileNotFoundError:
            children = []
        for path in children:
            resolved = path.resolve()
            if path.is_file() and resolved not in existing_files:
                path.unlink(missing_ok=True)
        self._artifacts = [
            item for item in self._artifacts if item.path.resolve() in existing_files
        ]

    def save_checkpoint(self) -> Path:
        """Persist the active DataFrame separately from user-facing artifacts.

        原子写入：先写 .tmp 再 os.replace，避免进程被强杀（daemon 线程在进程
        退出时被杀）时留下半截 parquet 文件，导致下次 restore_checkpoint 读取
        到损坏文件抛 ArrowInvalid、会话无法恢复。
        """
        path = self.root / WORKSPACE_STATE_NAME
        temporary = path.with_name(f"{path.name}.{uuid4().hex[:8]}.tmp")
        self.dataframe.to_parquet(temporary, index=False)
        os.replace(temporary, path)
        return path

    def restore_checkpoint(self) -> bool:
        """Restore the most recently persisted active DataFrame after a restart."""
        path = self.root / WORKSPACE_STATE_NAME
        if not path.is_file():
            return False
        self.dataframe = pd.read_parquet(path)
        return True

    def cleanup(self) -> None:
        """Remove this isolated workspace when a session expires or upload fails."""
        if self.root.exists():
            shutil.rmtree(self.root)

    def restore_artifacts(self, metadata: list[dict[str, str]] | None = None) -> None:
        """Re-register files already present when a persistent workspace is reopened."""
        if not self.artifacts_dir.is_dir():
            return
        metadata_by_name = {
            item.get("name", ""): item
            for item in (metadata or [])
            if isinstance(item, dict) and item.get("name")
        }
        for path in sorted(self.artifacts_dir.iterdir()):
            if not path.is_file() or path.name in (
                PLOTLY_BUNDLE_NAME,
                ECHARTS_BUNDLE_NAME,
                ECHARTS_GL_BUNDLE_NAME,
            ):
                continue
            if path.name.endswith("_thumb.png"):
                # 缩略图缓存是 thumbnail 端点的中间产物，不是用户产物，
                # 不应出现在产物中心的数据文件列表里。
                continue
            suffix = path.suffix.lower()
            saved = metadata_by_name.get(path.name, {})
            kind = saved.get("kind") or (
                "visualization"
                if suffix == ".html"
                else "image"
                if suffix in {".png", ".jpg", ".jpeg"}
                else "chart_data"
                if path.name.endswith((".plotly.json", ".echarts.json"))
                else "dataset"
            )
            description = saved.get("description") or path.stem
            self.register_artifact(path, kind, description)

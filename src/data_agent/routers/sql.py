"""只读 SQL 探索器路由：面向前端「数据」Tab 的即时只读查询接口。

- ``GET /api/sessions/{session_id}/sql/schema``：返回可用表、行数与列定义；
- ``POST /api/sessions/{session_id}/sql/query``：执行只读 ``SELECT``/``WITH`` 查询。

安全与策略护栏（fail-closed，不可绕过）：
- 语句强制经 ``sql_guard.validate_select`` 校验（仅允许单条 SELECT/WITH，拒绝
  INSERT/UPDATE/DELETE/DROP/PRAGMA/ATTACH/堆叠语句与危险函数）；
- 连接只读（上传的 ``.sqlite/.db`` 以 ``mode=ro`` 打开；CSV/Excel 暴露为内存表 ``data``）；
- 单条查询墙钟超时封顶 15 秒（且不超过 ``DATA_AGENT_SQL_TIMEOUT_SECONDS``），
  返回行数上限 1000 行；
- 若会话配置了 ``audit_policy``（RLS 行级过滤或 PII 列脱敏），先对活动 DataFrame
  执行 RLS 过滤并将 PII 列替换为 ``[已脱敏]``，再建内存表执行查询，拒绝访问原始
  ``.sqlite`` 文件以杜绝经 SQL 绕过 RLS 或经 WHERE/SUBSTR/别名侧信道套取 PII。
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

import pandas as pd
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from data_agent import sqlite_source
from data_agent.audit_policy import load_policy, rls_value
from data_agent.dataframe_source import ACTIVE_TABLE, connect_from_frame
from data_agent.dataframe_source import schema_summary as active_schema_summary
from data_agent.serialization import to_jsonable
from data_agent.sql_guard import query_time_budget_ms, validate_select

router = APIRouter()

#: 交互式 SQL 探索器的单条查询硬超时上限（毫秒，15 秒）。
MAX_SQL_EXPLORER_TIMEOUT_MS = 15_000


class SqlQueryRequest(BaseModel):
    sql: str = Field(min_length=1, max_length=4000)
    limit: int = Field(default=200, ge=1, le=1000)


def _effective_budget_ms() -> int:
    return min(query_time_budget_ms(), MAX_SQL_EXPLORER_TIMEOUT_MS)


def _load_session_policy(root: Path) -> dict[str, Any] | None:
    try:
        return load_policy(root)
    except ValueError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc


def _apply_policy_to_frame(
    frame: pd.DataFrame, policy: dict[str, Any]
) -> tuple[pd.DataFrame, set[str], bool]:
    """在进入 SQLite 前执行 RLS 行过滤与 PII 原地脱敏。"""
    pii = {str(col) for col in (policy.get("pii_columns") or ())}
    try:
        rls_column, rls_claimed = rls_value(policy)
    except ValueError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc

    rls_active = bool(rls_column)
    if rls_column:
        if rls_column in frame.columns:
            mask = frame[rls_column].fillna("").astype(str).str.strip() == (rls_claimed or "")
            scoped = frame.loc[mask].copy()
        else:
            scoped = frame.iloc[0:0].copy()
    else:
        scoped = frame.copy()

    if pii:
        for col in list(scoped.columns):
            if str(col) in pii:
                # 转为 object 再替换，避免 int64/float64 列写字符串触发 dtype 错误。
                series = scoped[col].astype(object)
                scoped[col] = series.where(series.isna(), "[已脱敏]")

    return scoped, pii, rls_active


def _open_readonly_session(
    workspace: Any, policy: dict[str, Any] | None
) -> tuple[Any, str, str, pd.DataFrame | None, set[str], bool]:
    """按会话数据源与访问策略打开只读 SQLite 连接。"""
    has_policy_guard = bool(
        policy and (policy.get("rls") or (policy.get("pii_columns") or ()))
    )
    if has_policy_guard and policy is not None:
        scoped, pii, rls_active = _apply_policy_to_frame(workspace.dataframe, policy)
        conn = connect_from_frame(scoped)
        return conn, f"活动数据集（表名 {ACTIVE_TABLE}）", "dataframe", scoped, pii, rls_active

    database_path = sqlite_source.resolve_session_source(
        workspace.source_path, workspace.input_dir
    )
    if database_path is not None:
        try:
            conn = sqlite_source.connect_readonly(database_path)
        except (FileNotFoundError, ValueError) as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return conn, database_path.name, "sqlite", None, set(), False

    df = workspace.dataframe
    return connect_from_frame(df), f"活动数据集（表名 {ACTIVE_TABLE}）", "dataframe", df, set(), False


def _dedupe_columns(columns: list[str]) -> list[str]:
    counts: dict[str, int] = {}
    unique: list[str] = []
    for raw in columns:
        base = str(raw)
        seen = counts.get(base, 0) + 1
        counts[base] = seen
        unique.append(base if seen == 1 else f"{base}_{seen}")
    return unique


def _rows_to_records(
    columns: list[str], raw_rows: list[list[Any]], pii: set[str]
) -> tuple[list[str], list[dict[str, Any]]]:
    unique_cols = _dedupe_columns(columns)
    pii_lower = {name.lower() for name in pii}
    records: list[dict[str, Any]] = []
    for row in raw_rows:
        record: dict[str, Any] = {}
        for idx, col_name in enumerate(unique_cols):
            val = row[idx] if idx < len(row) else None
            if pii_lower and col_name.lower() in pii_lower and val is not None:
                val = "[已脱敏]"
            record[col_name] = val
        records.append(record)
    return unique_cols, records


@router.get("/api/sessions/{session_id}/sql/schema")
def get_sql_schema(session_id: str) -> dict[str, Any]:
    """返回当前会话可供只读 SQL 查询的表结构（自动受 RLS/PII 策略约束）。"""
    from data_agent import api

    record = api.registry.get(session_id)
    workspace = record.workspace
    policy = _load_session_policy(workspace.root)
    conn, source_label, source_kind, scoped_frame, pii, rls_active = _open_readonly_session(
        workspace, policy
    )
    try:
        if source_kind == "dataframe" and scoped_frame is not None:
            summary = active_schema_summary(scoped_frame)
        else:
            summary = sqlite_source.schema_summary(conn)
        return to_jsonable(
            {
                "source": source_label,
                "source_kind": source_kind,
                "table_count": summary["table_count"],
                "tables": summary["tables"],
                "rls_active": rls_active,
                "pii_columns": sorted(pii),
            }
        )
    finally:
        conn.close()


@router.post("/api/sessions/{session_id}/sql/query")
def run_sql_query(session_id: str, request: SqlQueryRequest) -> dict[str, Any]:
    """在只读护栏下执行用户 SQL 并返回结构化行与耗时。"""
    from data_agent import api

    record = api.registry.get(session_id)
    try:
        validate_select(request.sql)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    workspace = record.workspace
    policy = _load_session_policy(workspace.root)
    conn, source_label, source_kind, _, pii, _ = _open_readonly_session(workspace, policy)
    budget_ms = _effective_budget_ms()
    started = time.perf_counter()
    try:
        table_names = (
            [ACTIVE_TABLE] if source_kind == "dataframe" else sqlite_source.list_tables(conn)
        )
        try:
            result = sqlite_source.run_select(
                conn,
                request.sql,
                limit=request.limit,
                budget_ms=budget_ms,
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        elapsed_ms = max(1, int(round((time.perf_counter() - started) * 1000)))
        columns, rows = _rows_to_records(result["columns"], result["rows"], pii)
        return to_jsonable(
            {
                "columns": columns,
                "rows": rows,
                "row_count": result["row_count"],
                "truncated": result["truncated"],
                "elapsed_ms": elapsed_ms,
                "source": source_label,
                "table_names": table_names,
            }
        )
    finally:
        conn.close()

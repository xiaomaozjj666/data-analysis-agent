"""只读 SQL 探索器 API 测试（schema / query / 护栏 / 超时 / RLS & PII 防绕过）。"""

from __future__ import annotations

import sqlite3

import pytest
from fastapi.testclient import TestClient
from test_api import _isolate_runtime

from data_agent import api
from data_agent.routers import sql as sql_router

CSV_DATA = (
    b"region,category,phone,sales\n"
    b"East,Electronics,13800001111,100\n"
    b"East,Books,13800002222,200\n"
    b"West,Electronics,13900003333,999\n"
    b"North,Books,,50\n"
)


def _create_csv_session(tmp_path, monkeypatch) -> tuple[TestClient, str]:
    _isolate_runtime(tmp_path, monkeypatch)
    client = TestClient(api.app)
    resp = client.post(
        "/api/sessions",
        files={"file": ("sales.csv", CSV_DATA, "text/csv")},
    )
    assert resp.status_code == 201, resp.text
    return client, resp.json()["id"]


def _create_sqlite_session(tmp_path, monkeypatch) -> tuple[TestClient, str]:
    _isolate_runtime(tmp_path, monkeypatch)
    db_path = tmp_path / "shop.sqlite"
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("CREATE TABLE orders (id INTEGER PRIMARY KEY, user_id INTEGER, amount REAL)")
        conn.execute("CREATE TABLE users (id INTEGER PRIMARY KEY, region TEXT, phone TEXT)")
        conn.executemany(
            "INSERT INTO users VALUES (?, ?, ?)",
            [(1, "East", "13800001111"), (2, "West", "13900002222")],
        )
        conn.executemany(
            "INSERT INTO orders VALUES (?, ?, ?)",
            [(10, 1, 120.5), (11, 1, 80.0), (12, 2, 500.0)],
        )
        conn.commit()
    finally:
        conn.close()

    client = TestClient(api.app)
    resp = client.post(
        "/api/sessions",
        files={"file": ("shop.sqlite", db_path.read_bytes(), "application/x-sqlite3")},
    )
    assert resp.status_code == 201, resp.text
    return client, resp.json()["id"]


def test_sql_explorer_csv_schema_and_select_with(tmp_path, monkeypatch):
    client, session_id = _create_csv_session(tmp_path, monkeypatch)

    schema = client.get(f"/api/sessions/{session_id}/sql/schema")
    assert schema.status_code == 200
    body = schema.json()
    assert body["source_kind"] == "dataframe"
    assert body["table_count"] == 1
    assert body["tables"][0]["table"] == "data"
    assert body["tables"][0]["row_count"] == 4
    col_names = [c["name"] for c in body["tables"][0]["columns"]]
    assert col_names == ["region", "category", "phone", "sales"]

    query = client.post(
        f"/api/sessions/{session_id}/sql/query",
        json={
            "sql": (
                "WITH agg AS (SELECT region, SUM(sales) AS total FROM data GROUP BY region) "
                "SELECT region, total FROM agg ORDER BY total DESC"
            ),
            "limit": 10,
        },
    )
    assert query.status_code == 200, query.text
    result = query.json()
    assert result["columns"] == ["region", "total"]
    assert result["row_count"] == 3
    assert result["truncated"] is False
    assert result["rows"][0] == {"region": "West", "total": 999}
    assert result["rows"][1] == {"region": "East", "total": 300}
    assert result["table_names"] == ["data"]
    assert result["elapsed_ms"] >= 1


def test_sql_explorer_sqlite_multi_table_join_and_limit_truncation(tmp_path, monkeypatch):
    client, session_id = _create_sqlite_session(tmp_path, monkeypatch)

    schema = client.get(f"/api/sessions/{session_id}/sql/schema")
    assert schema.status_code == 200
    tables = {t["table"] for t in schema.json()["tables"]}
    assert tables == {"orders", "users"}

    join_resp = client.post(
        f"/api/sessions/{session_id}/sql/query",
        json={
            "sql": (
                "SELECT u.region, SUM(o.amount) AS total "
                "FROM orders o JOIN users u ON o.user_id = u.id "
                "GROUP BY u.region ORDER BY total DESC"
            ),
            "limit": 1,
        },
    )
    assert join_resp.status_code == 200, join_resp.text
    data = join_resp.json()
    assert data["truncated"] is True
    assert data["row_count"] == 1
    assert data["rows"][0] == {"region": "West", "total": 500.0}
    assert set(data["table_names"]) == {"orders", "users"}


@pytest.mark.parametrize(
    "bad_sql",
    [
        "INSERT INTO data VALUES ('A', 'B', '1', 1)",
        "DROP TABLE data",
        "PRAGMA table_info(data)",
        "SELECT * FROM data; DROP TABLE data",
        "ATTACH DATABASE ':memory:' AS x",
    ],
)
def test_sql_explorer_rejects_non_readonly_sql(tmp_path, monkeypatch, bad_sql):
    client, session_id = _create_csv_session(tmp_path, monkeypatch)
    resp = client.post(
        f"/api/sessions/{session_id}/sql/query",
        json={"sql": bad_sql, "limit": 50},
    )
    assert resp.status_code == 422


def test_sql_explorer_validates_limit_and_duplicate_column_aliases(tmp_path, monkeypatch):
    client, session_id = _create_csv_session(tmp_path, monkeypatch)
    too_big = client.post(
        f"/api/sessions/{session_id}/sql/query",
        json={"sql": "SELECT * FROM data", "limit": 5000},
    )
    assert too_big.status_code == 422

    dup = client.post(
        f"/api/sessions/{session_id}/sql/query",
        json={"sql": "SELECT region, region FROM data LIMIT 1", "limit": 10},
    )
    assert dup.status_code == 200
    assert dup.json()["columns"] == ["region", "region_2"]


def test_sql_explorer_enforces_timeout(tmp_path, monkeypatch):
    client, session_id = _create_csv_session(tmp_path, monkeypatch)
    monkeypatch.setattr(sql_router, "MAX_SQL_EXPLORER_TIMEOUT_MS", 1)
    # 递归 CTE 生成大量行，1ms 预算立即中断
    resp = client.post(
        f"/api/sessions/{session_id}/sql/query",
        json={
            "sql": (
                "WITH RECURSIVE cnt(x) AS (SELECT 1 UNION ALL SELECT x+1 FROM cnt WHERE x < 5000000) "
                "SELECT COUNT(*) AS n FROM cnt"
            ),
            "limit": 10,
        },
    )
    assert resp.status_code == 422
    assert "预算" in resp.json()["detail"] or "中断" in resp.json()["detail"]


def test_sql_explorer_enforces_rls_and_pii_cannot_be_bypassed(tmp_path, monkeypatch):
    client, session_id = _create_csv_session(tmp_path, monkeypatch)
    policy = {
        "principal_id": "u_east",
        "claims": {"region": "East"},
        "pii_columns": ["phone"],
        "rls": {"column": "region", "claim": "region"},
    }
    assert client.put(f"/api/sessions/{session_id}/audit-policy", json=policy).status_code == 200

    schema = client.get(f"/api/sessions/{session_id}/sql/schema").json()
    assert schema["rls_active"] is True
    assert schema["pii_columns"] == ["phone"]
    assert schema["tables"][0]["row_count"] == 2

    # RLS：West/North 行不可见；PII：即使通过别名或字符串拼接也拿不到真实手机号
    resp = client.post(
        f"/api/sessions/{session_id}/sql/query",
        json={
            "sql": "SELECT region, phone AS raw_p, SUBSTR(phone, 1, 3) AS prefix, sales FROM data",
            "limit": 50,
        },
    )
    assert resp.status_code == 200, resp.text
    rows = resp.json()["rows"]
    assert len(rows) == 2
    assert {r["region"] for r in rows} == {"East"}
    assert all(r["raw_p"] == "[已脱敏]" for r in rows)
    assert all("138" not in str(r["prefix"]) for r in rows)


def test_sql_explorer_sqlite_cannot_bypass_rls_via_secondary_table(tmp_path, monkeypatch):
    client, session_id = _create_sqlite_session(tmp_path, monkeypatch)
    policy = {
        "principal_id": "u_east",
        "claims": {"user_id": "1"},
        "pii_columns": [],
        "rls": {"column": "user_id", "claim": "user_id"},
    }
    assert client.put(f"/api/sessions/{session_id}/audit-policy", json=policy).status_code == 200

    # 不能直接查原始 .sqlite 中的 users 表绕过策略
    bypass = client.post(
        f"/api/sessions/{session_id}/sql/query",
        json={"sql": "SELECT * FROM users", "limit": 50},
    )
    assert bypass.status_code == 422

    # 只能查经过 RLS 过滤的内存表 data
    allowed = client.post(
        f"/api/sessions/{session_id}/sql/query",
        json={"sql": "SELECT id, user_id, amount FROM data ORDER BY id", "limit": 50},
    )
    assert allowed.status_code == 200
    assert [r["id"] for r in allowed.json()["rows"]] == [10, 11]


def test_sql_explorer_policy_missing_rls_column_and_corrupt_policy_fail_closed(tmp_path, monkeypatch):
    client, session_id = _create_csv_session(tmp_path, monkeypatch)
    policy = {
        "principal_id": "u_x",
        "claims": {"dept": "A"},
        "pii_columns": [],
        "rls": {"column": "nonexistent_col", "claim": "dept"},
    }
    assert client.put(f"/api/sessions/{session_id}/audit-policy", json=policy).status_code == 200
    resp = client.post(
        f"/api/sessions/{session_id}/sql/query",
        json={"sql": "SELECT * FROM data", "limit": 50},
    )
    assert resp.status_code == 200
    assert resp.json()["row_count"] == 0

    # 损坏的策略文件必须 fail-closed 返回 403
    ws = api.registry.get(session_id).workspace
    (ws.root / "audit_policy.json").write_text("{corrupt", encoding="utf-8")
    blocked = client.get(f"/api/sessions/{session_id}/sql/schema")
    assert blocked.status_code == 403


def test_sql_explorer_pii_only_policy_and_corrupt_sqlite_file(tmp_path, monkeypatch):
    """仅配置 PII（无 RLS）也强制脱敏；损坏的 .sqlite 文件返回清晰 422。"""
    client, session_id = _create_csv_session(tmp_path, monkeypatch)
    policy = {
        "principal_id": "u_pii_only",
        "claims": {},
        "pii_columns": ["phone"],
        "rls": None,
    }
    assert client.put(f"/api/sessions/{session_id}/audit-policy", json=policy).status_code == 200
    resp = client.post(
        f"/api/sessions/{session_id}/sql/query",
        json={"sql": "SELECT region, phone FROM data ORDER BY region", "limit": 10},
    )
    assert resp.status_code == 200
    rows = resp.json()["rows"]
    assert len(rows) == 4
    non_null_phones = [r["phone"] for r in rows if r["phone"] is not None]
    assert non_null_phones and all(val == "[已脱敏]" for val in non_null_phones)

    # 模拟损坏的 SQLite 源文件 → 422
    client2, sqlite_sid = _create_sqlite_session(tmp_path, monkeypatch)
    ws2 = api.registry.get(sqlite_sid).workspace
    assert ws2.source_path is not None
    ws2.source_path.write_bytes(b"not-a-sqlite-file")
    bad_schema = client2.get(f"/api/sessions/{sqlite_sid}/sql/schema")
    assert bad_schema.status_code == 422

"""Unit and integration tests for multi-table Schema / FK / Lineage / Metrics graph."""

from __future__ import annotations

import json
import sqlite3

import pandas as pd
import pytest

from data_agent.metrics import MetricDefinition, save_workspace_metrics
from data_agent.schema_graph import (
    SchemaGraph,
    build_schema_graph,
    column_node_id,
    metric_node_id,
    table_node_id,
)


def _sample_ecommerce_tables() -> dict[str, pd.DataFrame]:
    customers = pd.DataFrame(
        {
            "customer_id": [101, 102, 103, 104, 105],
            "name": ["Alice", "Bob", "Carol", "Dave", "Eve"],
            "is_vip": [True, False, True, False, True],
        }
    )
    orders = pd.DataFrame(
        {
            "order_id": [1, 2, 3, 4, 5, 6],
            "customer_id": [101, 102, 101, 103, 102, 104],
            "order_date": pd.to_datetime(
                ["2026-01-01", "2026-01-02", "2026-01-03", "2026-01-04", "2026-01-05", "2026-01-06"]
            ),
            "revenue": [100.5, 250.0, 80.0, 400.0, 150.25, 320.0],
            "refund": [0.0, 20.0, 0.0, 50.0, 0.0, 10.0],
        }
    )
    order_items = pd.DataFrame(
        {
            "item_id": [11, 12, 13, 14, 15, 16, 17, 18],
            "order_id": [1, 1, 2, 3, 4, 5, 5, 6],
            "product_id": ["P1", "P2", "P1", "P3", "P2", "P4", "P1", "P3"],
            "qty": [1, 2, 1, 3, 1, 2, 1, 1],
        }
    )
    products = pd.DataFrame(
        {
            "id": ["P1", "P2", "P3", "P4", "P5"],
            "category_id": [10, 20, 10, 30, 20],
            "unit_price": [50.0, 125.0, 40.0, 75.0, 99.9],
        }
    )
    categories = pd.DataFrame(
        {
            "id": [10, 20, 30],
            "category_name": ["Electronics", "Home", "Books"],
        }
    )
    return {
        "customers": customers,
        "orders": orders,
        "order_items": order_items,
        "products": products,
        "categories": categories,
    }


def test_single_table_without_metrics_is_silent_in_prompt():
    df = pd.DataFrame({"order_id": [1, 2, 3], "sales": [10.0, 20.0, 30.0]})
    graph = build_schema_graph({"sales": df})
    assert isinstance(graph, SchemaGraph)
    assert graph.tables == ("sales",)
    assert graph.render_prompt_summary() == ""

    # Empty graph is also silent.
    empty = build_schema_graph({})
    assert empty.render_prompt_summary() == ""

    # Non-DataFrame rejected.
    with pytest.raises(TypeError, match="DataFrame"):
        build_schema_graph({"bad": [1, 2, 3]})  # type: ignore[arg-type]


def test_column_profiling_key_candidates_nullable_fk_and_unhashable_values():
    df_parent = pd.DataFrame({"dept_id": [1, 2, 3, 4], "dept_name": ["A", "B", "C", "D"]})
    df_child = pd.DataFrame(
        {
            "emp_id": [10, 11, 12, 13],
            # Nullable integer FK represented as float64 with NaN in pandas!
            "dept_id": [1.0, 2.0, None, 3.0],
            "salary": [5000.5, 6200.25, 7100.75, 8300.0],
            "active": [True, False, True, True],
            "meta_list": [[1], [2], [1], [3]],
        }
    )
    empty_df = pd.DataFrame({"empty_col": pd.Series(dtype="object")})

    graph = build_schema_graph({"departments": df_parent, "employees": df_child, "empty": empty_df})

    dept_pk = graph.nodes[column_node_id("departments", "dept_id")]
    assert dept_pk.metadata["is_key_candidate"] is True
    assert dept_pk.metadata["null_ratio"] == 0.0
    assert dept_pk.metadata["unique_ratio"] == 1.0

    emp_fk = graph.nodes[column_node_id("employees", "dept_id")]
    assert emp_fk.metadata["dtype_family"] == "int_like"
    assert emp_fk.metadata["null_ratio"] == 0.25

    salary_node = graph.nodes[column_node_id("employees", "salary")]
    assert salary_node.metadata["is_key_candidate"] is False

    active_node = graph.nodes[column_node_id("employees", "active")]
    assert active_node.metadata["is_key_candidate"] is False

    # Nullable float64 FK should match int64 PK with dtype_compatible=True!
    paths = graph.find_join_paths("employees", "departments")
    assert paths
    step = paths[0]["steps"][0]
    assert step["from_column"] == "dept_id"
    assert step["to_column"] == "dept_id"
    assert step["dtype_compatible"] is True
    assert step["overlap_ratio"] == 1.0


def test_multitable_fk_inference_join_paths_and_neighbors():
    tables = _sample_ecommerce_tables()
    metrics = [
        MetricDefinition(
            name="净销售额",
            description="扣除退货后的净销售收入",
            expression="revenue - refund",
            aliases=("净营收", "net_sales"),
            source_columns=("orders.revenue", "refund"),
        ),
        MetricDefinition(
            name="件数合计",
            description="订单明细件数总和",
            expression="qty",
            # Empty source_columns -> inferred from expression AST!
            source_columns=(),
        ),
        MetricDefinition(
            name="未匹配指标",
            description="测试缺失列",
            expression="missing_col + 1",
            source_columns=("nonexistent_col",),
        ),
    ]
    graph = build_schema_graph(tables, metrics=metrics)

    # 1-hop join: orders <-> customers
    p_cust = graph.find_join_paths("orders", "customers")
    assert p_cust
    assert p_cust[0]["hops"] == 1
    assert p_cust[0]["steps"][0]["from_column"] == "customer_id"
    assert p_cust[0]["steps"][0]["to_column"] == "customer_id"
    assert p_cust[0]["steps"][0]["cardinality"] == "N:1"

    # Table-qualified ID: order_items.product_id <-> products.id
    p_prod = graph.find_join_paths("order_items", "products")
    assert p_prod
    assert p_prod[0]["steps"][0]["from_column"] == "product_id"
    assert p_prod[0]["steps"][0]["to_column"] == "id"

    # Table-qualified plural ending in -ies: products.category_id <-> categories.id
    p_cat = graph.find_join_paths("products", "categories")
    assert p_cat
    assert p_cat[0]["steps"][0]["from_column"] == "category_id"
    assert p_cat[0]["steps"][0]["to_column"] == "id"

    # Multi-hop join: customers -> orders -> order_items -> products (3 hops)
    multi = graph.find_join_paths("table:customers", "table:products", max_hops=3)
    assert multi
    assert multi[0]["tables"] == ["customers", "orders", "order_items", "products"]
    assert multi[0]["hops"] == 3
    assert 0.0 < multi[0]["confidence"] <= 1.0

    # max_hops=1 cannot reach products from customers.
    assert graph.find_join_paths("customers", "products", max_hops=1) == []
    # Invalid / self / zero-hop queries return [].
    assert graph.find_join_paths("orders", "orders") == []
    assert graph.find_join_paths("orders", "unknown_table") == []
    assert graph.find_join_paths("orders", "customers", max_hops=0) == []

    # Neighbors API (exact id, bare table name, direction & edge_kinds filtering, unknown node).
    order_cols = graph.neighbors("orders", edge_kinds=["has_column"], direction="out")
    assert {item["node"]["metadata"]["column"] for item in order_cols} == set(tables["orders"].columns)

    cust_col_joins = graph.neighbors(column_node_id("orders", "customer_id"), edge_kinds=["join_candidate"])
    assert any(item["node"]["id"] == column_node_id("customers", "customer_id") for item in cust_col_joins)

    metric_links = graph.neighbors(metric_node_id("净销售额"), direction="out")
    assert {item["node"]["id"] for item in metric_links} == {
        column_node_id("orders", "revenue"),
        column_node_id("orders", "refund"),
    }
    in_links = graph.neighbors(column_node_id("order_items", "qty"), direction="in", edge_kinds=["metric_source"])
    assert [item["node"]["id"] for item in in_links] == [metric_node_id("件数合计")]

    assert graph.neighbors("nonexistent_node") == []

    # Serialization & prompt summary.
    payload = graph.to_dict()
    encoded = json.dumps(payload, ensure_ascii=False)
    assert encoded
    assert payload["stats"]["local_table_count"] == 5
    assert payload["stats"]["metric_count"] == 3
    assert payload["stats"]["join_candidate_count"] >= 4
    assert payload["stats"]["metric_edge_count"] == 3

    summary = graph.render_prompt_summary(max_chars=1_800)
    assert summary
    assert len(summary) <= 1_800
    assert "orders.customer_id" in summary
    assert "净销售额" in summary
    assert "orders.revenue" in summary
    assert "声明列(未匹配)" in summary


def test_false_positive_suppression_dtype_mismatch_and_chinese_keys():
    # Sequential integer IDs on completely different entities should NOT falsely join.
    orders = pd.DataFrame(
        {
            "order_id": [1, 2, 3, 4, 5],
            "id": [1, 2, 3, 4, 5],
            "status": ["open", "closed", "open", "closed", "open"],
            "cust_id": ["C1", "C2", "C3", "C1", "C2"],
            "客户编号": [10, 20, 30, 10, 20],
            "event_date": pd.to_datetime(["2026-01-01", "2026-01-02", "2026-01-03", "2026-01-04", "2026-01-05"]),
        }
    )
    products = pd.DataFrame(
        {
            "product_id": [1, 2, 3, 4, 5],
            "id": [1, 2, 3, 4, 5],
            "status": ["open", "closed", "open", "closed", "open"],
            "customer_id": ["C1", "C2", "C3", "C4", "C5"],
            "编号": [10, 20, 30, 40, 50],
            "event_date": pd.to_datetime(["2026-01-01", "2026-01-02", "2026-01-03", "2026-01-04", "2026-01-05"]),
        }
    )
    graph = build_schema_graph({"orders": orders, "客户": products})
    join_pairs = {
        (e.metadata["left_column"], e.metadata["right_column"])
        for e in graph.edges
        if e.kind == "join_candidate"
    }
    # Distinct entity keys (order_id vs product_id) and plain (id vs id) must NOT be joined.
    assert ("order_id", "product_id") not in join_pairs
    assert ("id", "id") not in join_pairs
    assert ("id", "product_id") not in join_pairs
    # Genuine abbreviated key (cust_id vs customer_id) and Chinese key (客户编号 vs 客户.编号) ARE matched!
    assert ("cust_id", "customer_id") in join_pairs
    assert ("客户编号", "编号") in join_pairs

    # N:M cardinality when neither side is unique, plus 1:1 when both are unique.
    nm_a = pd.DataFrame({"region_code": ["R1", "R1", "R2", "R3"], "a": [1, 2, 3, 4]})
    nm_b = pd.DataFrame({"region_code": ["R1", "R2", "R2", "R3"], "b": [5, 6, 7, 8]})
    g_nm = build_schema_graph({"t1": nm_a, "t2": nm_b})
    nm_edges = [e for e in g_nm.edges if e.kind == "join_candidate"]
    assert nm_edges and nm_edges[0].metadata["cardinality"] == "N:M"
    # Filtering neighbors by non-matching edge_kinds returns empty list cleanly.
    assert g_nm.neighbors("t1", edge_kinds=["lineage"], direction="out") == []

    # Cross-dtype same-name FK (str "101" vs int 101) surfaced with dtype_compatible=False.
    t_str = pd.DataFrame({"customerId": ["101", "102", "103"], "val": [1, 2, 3]})
    t_int = pd.DataFrame({"customer_id": [101, 102, 103, 104], "name": ["a", "b", "c", "d"]})
    g_mismatch = build_schema_graph({"a": t_str, "b": t_int})
    mismatch_edges = [e for e in g_mismatch.edges if e.kind == "join_candidate"]
    assert len(mismatch_edges) == 1
    assert mismatch_edges[0].metadata["dtype_compatible"] is False
    assert "类型不同需先转换" in g_mismatch.render_prompt_summary()


def test_lineage_input_formats_and_prompt_truncation():
    df_a = pd.DataFrame({"id": [1, 2], "x": [10, 20]})
    df_b = pd.DataFrame({"id": [1, 2], "y": [30, 40]})

    # 1. Single audit_lineage dict.
    g1 = build_schema_graph(
        {"orders": df_a},
        lineage={
            "upstream_table": "dwd.orders_daily",
            "catalog_urn": "urn:li:dataset:orders",
            "owner": "data-platform",
        },
    )
    assert g1.nodes[table_node_id("dwd.orders_daily")].metadata["external"] is True
    assert "dwd.orders_daily -> orders" in g1.render_prompt_summary()

    # 2. Dict mapping target -> str / list / audit dict.
    g2 = build_schema_graph(
        {"orders": df_a, "summary": df_b},
        lineage={
            "summary": ["orders", "raw_ext"],
            "orders": {"upstream_table": "ods.orders", "owner": "bi"},
            "": "ignored",
        },
    )
    lin_edges = [(e.source, e.target) for e in g2.edges if e.kind == "lineage"]
    assert (table_node_id("orders"), table_node_id("summary")) in lin_edges
    assert (table_node_id("raw_ext"), table_node_id("summary")) in lin_edges
    assert (table_node_id("ods.orders"), table_node_id("orders")) in lin_edges

    # 3. Sequence of tuples and dicts (with deduplication) + mapping target -> str.
    g3 = build_schema_graph(
        {"orders": df_a},
        lineage=[
            ("raw_orders", "orders"),
            ("raw_orders", "orders"),  # duplicate ignored
            ("orders", "mart_orders", "aggregated_to"),
            {"from": "ods.a", "to": "orders", "relation": "ingested_from"},
        ],
    )
    assert len([e for e in g3.edges if e.kind == "lineage"]) == 3

    g4 = build_schema_graph({"orders": df_a}, lineage={"orders": "upstream_single"})
    assert len([e for e in g4.edges if e.kind == "lineage"]) == 1

    # Prompt summary truncation respects max_chars strictly.
    tables = _sample_ecommerce_tables()
    g_big = build_schema_graph(tables)
    short_summary = g_big.render_prompt_summary(max_chars=160)
    assert len(short_summary) <= 160
    assert "截断" in short_summary

    tiny_summary = g_big.render_prompt_summary(max_chars=15)
    assert len(tiny_summary) <= 15

    with pytest.raises(ValueError, match="max_chars"):
        g_big.render_prompt_summary(max_chars=0)


def test_metric_edge_case_syntax_error_and_case_insensitive_qualified():
    df = pd.DataFrame({"Sales": [10.0, 20.0], "Cost": [4.0, 6.0]})
    metrics = [
        MetricDefinition(
            name="Margin",
            description="gross margin",
            expression="Sales - Cost",
            source_columns=("Orders.sales", "Sales", "COST", ""),
        ),
        MetricDefinition(
            name="BadExpr",
            description="syntax error ignored gracefully",
            expression="Sales +* ",
            source_columns=(),
        ),
    ]
    g = build_schema_graph({"orders": df}, metrics=metrics)
    links = g.neighbors(metric_node_id("Margin"), direction="out")
    assert {item["node"]["id"] for item in links} == {
        column_node_id("orders", "Sales"),
        column_node_id("orders", "Cost"),
    }
    assert g.neighbors(metric_node_id("BadExpr"), direction="out") == []


def test_workspace_schema_graph_single_multicsv_candidate_sqlite_and_sidecars(tmp_path):
    from data_agent.audit_lineage import save_lineage
    from data_agent.workspace import DataWorkspace

    # 1. Single-CSV workspace -> silent summary (zero overhead).
    ws_single = DataWorkspace(tmp_path, session_id="single_csv")
    orders_csv = ws_single.input_dir / "orders.csv"
    pd.DataFrame({"order_id": [1, 2, 3], "customer_id": [10, 20, 10], "sales": [100, 200, 150]}).to_csv(
        orders_csv, index=False
    )
    ws_single.load(orders_csv)
    g_single = ws_single.schema_graph()
    assert g_single.tables == ("orders",)
    assert g_single.render_prompt_summary() == ""

    # 2. Multi-CSV workspace + candidate dataset + metrics.json + audit_lineage.json.
    customers_csv = ws_single.input_dir / "customers.csv"
    pd.DataFrame({"customer_id": [10, 20, 30], "tier": ["gold", "silver", "bronze"]}).to_csv(
        customers_csv, index=False
    )
    # Candidate derived dataset in artifacts/.
    joined_df = pd.DataFrame({"order_id": [1, 2], "customer_id": [10, 20], "sales": [100, 200], "tier": ["gold", "silver"]})
    ws_single.save_dataframe("joined_data.csv", dataframe=joined_df)
    ws_single.register_candidate_dataset("joined_data.csv", rows=2, note="joined")
    save_workspace_metrics(
        ws_single.root,
        {
            "metrics": [
                {
                    "name": "总销售额",
                    "description": "订单销售额总计",
                    "expression": "sales",
                    "source_columns": ["orders.sales"],
                }
            ]
        },
    )
    save_lineage(
        ws_single.root,
        {
            "upstream_table": "dwd.orders",
            "extracted_at": "2026-12-01T08:00:00+08:00",
            "owner": "analytics",
        },
    )

    warnings_before = list(ws_single.load_warnings)
    rows_before = len(ws_single.dataframe)
    g_multi = ws_single.schema_graph()
    # Read-only guarantee: workspace state untouched.
    assert ws_single.load_warnings == warnings_before
    assert len(ws_single.dataframe) == rows_before

    assert {"orders", "customers", "joined_data"}.issubset(set(g_multi.tables))
    assert g_multi.find_join_paths("orders", "customers")
    summary = g_multi.render_prompt_summary()
    assert "orders.customer_id" in summary
    assert "dwd.orders -> orders" in summary
    assert "orders -> joined_data" in summary
    assert "总销售额" in summary

    # 3. Corrupt sidecar files, oversized/unreadable extra files, duplicate stem & table cap.
    (ws_single.root / "metrics.json").write_text("{bad json", encoding="utf-8")
    (ws_single.root / "audit_lineage.json").write_text("{bad json", encoding="utf-8")
    (ws_single.input_dir / "broken.json").write_text("{not valid json", encoding="utf-8")
    (ws_single.input_dir / "customers.tsv").write_text("customer_id\tscore\n10\t99\n", encoding="utf-8")
    ws_single.register_candidate_dataset("missing_cand.csv", rows=1, note="gone")
    g_resilient = ws_single.schema_graph(max_source_bytes=10_000)
    assert "orders" in g_resilient.tables
    assert "customers.tsv" in g_resilient.tables
    # Tiny max_source_bytes skips extra files; tiny max_additional_tables stops early.
    g_tiny_bytes = ws_single.schema_graph(max_source_bytes=5)
    assert g_tiny_bytes.tables == ("orders",)
    g_capped = ws_single.schema_graph(max_additional_tables=1)
    assert len(g_capped.tables) <= 2

    # 4. SQLite multi-table workspace automatically discovers all DB tables & FK joins.
    ws_sql = DataWorkspace(tmp_path, session_id="sqlite_multi")
    db_path = ws_sql.input_dir / "shop.sqlite"
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("CREATE TABLE users (id INTEGER PRIMARY KEY, name TEXT)")
        conn.execute("CREATE TABLE purchases (purchase_id INTEGER PRIMARY KEY, user_id INTEGER, amount REAL)")
        conn.executemany("INSERT INTO users VALUES (?, ?)", [(1, "A"), (2, "B"), (3, "C")])
        conn.executemany("INSERT INTO purchases VALUES (?, ?, ?)", [(10, 1, 50.0), (11, 2, 75.0), (12, 1, 20.0)])
        conn.commit()
    finally:
        conn.close()
    ws_sql.load(db_path)
    g_sql = ws_sql.schema_graph()
    assert set(g_sql.tables) == {"users", "purchases"}
    paths = g_sql.find_join_paths("purchases", "users")
    assert paths
    assert paths[0]["steps"][0]["from_column"] == "user_id"
    assert paths[0]["steps"][0]["to_column"] == "id"


def test_plan_node_injects_schema_graph_only_when_non_empty(tmp_path):
    from data_agent.nodes.plan import plan_analysis
    from data_agent.prompts import get_prompts
    from data_agent.workspace import DataWorkspace

    ws = DataWorkspace(tmp_path, session_id="plan_graph")
    orders_csv = ws.input_dir / "orders.csv"
    pd.DataFrame({"order_id": [1, 2, 3], "customer_id": [10, 20, 30], "sales": [100, 200, 300]}).to_csv(
        orders_csv, index=False
    )
    ws.load(orders_csv)

    captured: list[str] = []

    class _FakePlanner:
        def invoke(self, prompt, config=None):
            captured.append(prompt)
            return {
                "objective": "分析销售",
                "steps": [
                    {"id": "inspect", "title": "检查数据", "instruction": "检查", "success_criteria": "完成"}
                ],
            }

    class _FakeSettings:
        runs_dir = tmp_path
        max_plan_steps = 6

    class _FakeAgent:
        workspace = ws
        settings = _FakeSettings()
        prompts = get_prompts("zh")
        planner = _FakePlanner()

        def _ensure_not_cancelled(self):
            return None

        def _enter_node(self, *args, **kwargs):
            return None

        def _invoke_config(self):
            return {}

    state = {"query": "分析各客户销售额", "dataset_profile": ws.profile(sample_rows=3)}

    # Single table, no metrics/lineage -> NO schema_graph fence injected!
    plan_analysis(_FakeAgent(), dict(state))
    assert len(captured) == 1
    assert 'name="schema_graph"' not in captured[0]

    # Add second table -> schema_graph fence IS injected!
    pd.DataFrame({"customer_id": [10, 20, 30], "region": ["东", "西", "南"]}).to_csv(
        ws.input_dir / "customers.csv", index=False
    )
    plan_analysis(_FakeAgent(), dict(state))
    assert len(captured) == 2
    assert '<DATA_FENCE name="schema_graph">' in captured[1]
    assert "orders.customer_id" in captured[1]

    # If schema_graph raises unexpectedly, planning degrades gracefully without failing.
    broken_agent = _FakeAgent()
    broken_agent.workspace = type(
        "BrokenWS",
        (),
        {"root": ws.root, "schema_graph": staticmethod(lambda **kw: (_ for _ in ()).throw(RuntimeError("boom")))},
    )()
    plan_analysis(broken_agent, dict(state))
    assert len(captured) == 3
    assert 'name="schema_graph"' not in captured[2]


def test_api_session_schema_graph_endpoint(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from data_agent import api
    from data_agent.config import AgentSettings
    from data_agent.registry import SessionRegistry

    monkeypatch.delenv("APP_ACCESS_TOKEN", raising=False)
    monkeypatch.delenv("APP_VIEWER_TOKEN", raising=False)
    runs_dir = tmp_path / "runs"
    runs_dir.mkdir(parents=True, exist_ok=True)
    settings = AgentSettings(
        api_key="not-used",
        provider="deepseek",
        runs_dir=runs_dir,
        max_active_sessions=50,
        rate_limit_per_minute=1000,
        max_concurrent_analyses=2,
    )
    monkeypatch.setattr(api, "bootstrap_settings", settings)
    monkeypatch.setattr(api, "registry", SessionRegistry(runs_dir, 50, 24))

    client = TestClient(api.app)
    resp = client.post(
        "/api/sessions",
        files={"file": ("orders.csv", b"order_id,customer_id,sales\n1,101,500\n2,102,300\n", "text/csv")},
    )
    assert resp.status_code == 201
    session_id = resp.json()["id"]

    # Single table -> empty summary, valid graph structure.
    g_resp = client.get(f"/api/sessions/{session_id}/schema-graph")
    assert g_resp.status_code == 200
    body = g_resp.json()
    assert body["session_id"] == session_id
    assert body["summary"] == ""
    assert body["graph"]["tables"] == ["orders"]

    # Add companion table + metrics -> populated summary and join edge.
    ws = api.registry.get(session_id).workspace
    pd.DataFrame({"customer_id": [101, 102], "tier": ["VIP", "Standard"]}).to_csv(
        ws.input_dir / "customers.csv", index=False
    )
    g_resp2 = client.get(f"/api/sessions/{session_id}/schema-graph")
    assert g_resp2.status_code == 200
    body2 = g_resp2.json()
    assert set(body2["graph"]["tables"]) == {"orders", "customers"}
    assert body2["graph"]["stats"]["join_candidate_count"] >= 1
    assert "orders.customer_id" in body2["summary"]

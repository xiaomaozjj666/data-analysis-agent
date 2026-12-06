"""Multi-table schema, FK, lineage, and business-metrics semantics graph (graphify-inspired).

Builds a lightweight, deterministic, queryable graph over one or more workspace
DataFrames, optional :class:`~data_agent.metrics.MetricDefinition` entries, and
optional table lineage records — with zero new external dependencies.

Graph model:
- **Nodes**:
  - ``table:<name>`` — row/column counts (and optional external lineage metadata)
  - ``column:<table>.<col>`` — dtype, null_ratio, unique_ratio, is_key_candidate
  - ``metric:<name>`` — business metric name, expression, aliases, source_columns
- **Edges**:
  - ``has_column`` — table -> column ownership
  - ``join_candidate`` — inferred FK/join link between columns across tables
    (column-name similarity + dtype compatibility + value overlap + confidence)
  - ``lineage`` — upstream/source table -> downstream/derived table
  - ``metric_source`` — metric -> resolved table column

Simple single-table sessions with no metrics or lineage render an empty prompt
summary (``""``), paying zero prompt overhead.
"""

from __future__ import annotations

import ast
import difflib
import math
import re
from collections import deque
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal

import pandas as pd

from data_agent.metrics import MetricDefinition

_CAMEL_BOUNDARY_RE = re.compile(r"([a-z0-9])([A-Z])")
_NON_WORD_RE = re.compile(r"[^\w\u4e00-\u9fff]+")
_KEY_SUFFIX_RE = re.compile(
    r"(?:^|_)(?:id|key|code|no|num|uuid|sku)$|(?:编号|单号|编码|代码|主键|外键|序号)$",
    re.IGNORECASE,
)
_GENERIC_KEY_TOKENS = frozenset({"id", "key", "code", "no", "num", "pk", "fk"})
_CHINESE_KEY_SUFFIXES = ("编号", "单号", "编码", "代码", "主键", "外键", "序号")

_DEFAULT_MIN_CONFIDENCE = 0.55
_DEFAULT_MAX_SAMPLE_VALUES = 5_000
_DEFAULT_MAX_JOINS_PER_PAIR = 5
_DEFAULT_PROMPT_MAX_CHARS = 1_800


@dataclass(frozen=True, slots=True)
class GraphNode:
    """Single node in :class:`SchemaGraph`."""

    id: str
    kind: Literal["table", "column", "metric"]
    label: str
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "kind": self.kind,
            "label": self.label,
            "metadata": dict(self.metadata),
        }


@dataclass(frozen=True, slots=True)
class GraphEdge:
    """Directed or relationship edge in :class:`SchemaGraph`."""

    source: str
    target: str
    kind: Literal["has_column", "join_candidate", "lineage", "metric_source"]
    weight: float = 1.0
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "target": self.target,
            "kind": self.kind,
            "weight": self.weight,
            "metadata": dict(self.metadata),
        }


@dataclass(slots=True)
class _ColumnProfile:
    table: str
    column: str
    node_id: str
    dtype: str
    dtype_family: str
    null_ratio: float
    unique_ratio: float
    unique_count: int
    is_key_candidate: bool
    is_unique_key: bool
    sample_values: frozenset[Any]
    str_sample_values: frozenset[str]


def table_node_id(table: str) -> str:
    return f"table:{table}"


def column_node_id(table: str, column: str) -> str:
    return f"column:{table}.{column}"


def metric_node_id(name: str) -> str:
    return f"metric:{name}"


def _normalize_identifier(name: str) -> str:
    spaced = _CAMEL_BOUNDARY_RE.sub(r"\1_\2", str(name).strip())
    return _NON_WORD_RE.sub("_", spaced).strip("_").lower()


def _singularize(token: str) -> str:
    if len(token) > 4 and token.endswith("ies"):
        return token[:-3] + "y"
    if len(token) > 3 and token.endswith("es") and token[-3] in "sxzh":
        return token[:-2]
    if len(token) > 3 and token.endswith("s") and not token.endswith("ss"):
        return token[:-1]
    return token


def _key_stem(table: str, column: str) -> tuple[str, bool]:
    """Extract semantic entity stem and whether *column* has a key-like suffix.

    For example, ``("customers", "id")`` -> ``("customer", True)``,
    ``("orders", "customer_id")`` -> ``("customer", True)``,
    ``("orders", "order_id")`` -> ``("order", True)``.
    """
    norm_col = _normalize_identifier(column)
    norm_tbl = _singularize(_normalize_identifier(table))

    if norm_col in _GENERIC_KEY_TOKENS:
        return norm_tbl, True

    parts = [p for p in norm_col.split("_") if p]
    if len(parts) >= 2 and parts[-1] in _GENERIC_KEY_TOKENS:
        stem = "_".join(_singularize(p) for p in parts[:-1])
        return stem, True

    for suffix in _CHINESE_KEY_SUFFIXES:
        if norm_col.endswith(suffix):
            prefix = norm_col[: -len(suffix)].strip("_")
            return (prefix or norm_tbl), True

    return norm_col, False


def _column_name_similarity(table_a: str, col_a: str, table_b: str, col_b: str) -> float:
    """Score column-name affinity in [0.0, 1.0], avoiding false ``*_id`` inflation."""
    norm_a = _normalize_identifier(col_a)
    norm_b = _normalize_identifier(col_b)
    if not norm_a or not norm_b:
        return 0.0
    if norm_a == norm_b:
        # Plain "id" == "id" across two different tables (e.g. orders.id vs users.id)
        # is usually NOT a foreign key to each other!
        if norm_a in _GENERIC_KEY_TOKENS:
            return (
                0.15
                if _singularize(_normalize_identifier(table_a))
                != _singularize(_normalize_identifier(table_b))
                else 0.95
            )
        return 1.0

    stem_a, key_a = _key_stem(table_a, col_a)
    stem_b, key_b = _key_stem(table_b, col_b)

    if key_a and key_b:
        if stem_a and stem_a == stem_b:
            return 0.94
        if stem_a and stem_b:
            if stem_a.startswith(stem_b) or stem_b.startswith(stem_a):
                shorter = min(len(stem_a), len(stem_b))
                longer = max(len(stem_a), len(stem_b))
                if shorter >= 3:
                    return round(0.70 + 0.22 * (shorter / longer), 4)
            # Distinct entity prefixes before _id (e.g. order_id vs product_id):
            # score strictly on stems so shared "_id" doesn't create false positives.
            return round(difflib.SequenceMatcher(None, stem_a, stem_b).ratio() * 0.60, 4)

    tokens_a = {p for p in norm_a.split("_") if p}
    tokens_b = {p for p in norm_b.split("_") if p}
    jaccard = len(tokens_a & tokens_b) / max(len(tokens_a | tokens_b), 1)
    seq = difflib.SequenceMatcher(None, norm_a, norm_b).ratio()
    return round(0.45 * jaccard + 0.55 * seq, 4)


def _classify_dtype_family(series: pd.Series) -> str:
    if pd.api.types.is_bool_dtype(series):
        return "bool"
    if pd.api.types.is_datetime64_any_dtype(series) or isinstance(series.dtype, pd.PeriodDtype):
        return "datetime"
    if pd.api.types.is_integer_dtype(series):
        return "int"
    if pd.api.types.is_float_dtype(series):
        non_null = series.dropna()
        if not non_null.empty:
            sample = non_null.head(200)
            try:
                if all(math.isfinite(float(v)) and float(v).is_integer() for v in sample):
                    return "int_like"
            except (TypeError, ValueError):  # pragma: no cover - float dtype always floatable
                pass
        return "float"
    return "string"


def _dtypes_compatible(fam_a: str, fam_b: str) -> bool:
    if fam_a in {"bool", "float"} or fam_b in {"bool", "float"}:
        return False
    int_group = {"int", "int_like"}
    if fam_a in int_group and fam_b in int_group:
        return True
    return fam_a == fam_b


def _extract_sample_values(
    series: pd.Series, dtype_family: str, max_sample_values: int
) -> tuple[frozenset[Any], frozenset[str]]:
    non_null = series.dropna()
    if non_null.empty:
        return frozenset(), frozenset()
    try:
        uniques = non_null.unique()[:max_sample_values]
    except TypeError:
        uniques = non_null.astype(str).unique()[:max_sample_values]

    canonical: set[Any] = set()
    as_strings: set[str] = set()
    for val in uniques:
        if dtype_family in {"int", "int_like"}:
            try:
                fval = float(val)
                if math.isfinite(fval) and fval.is_integer():
                    ival = int(fval)
                    canonical.add(ival)
                    as_strings.add(str(ival))
                    continue
            except (TypeError, ValueError):
                pass
        if dtype_family == "datetime":
            text = str(val).strip()
            canonical.add(text)
            as_strings.add(text)
        else:
            text = str(val).strip()
            if text:
                canonical.add(text)
                as_strings.add(text)
    return frozenset(canonical), frozenset(as_strings)


def _profile_column(
    table: str,
    column: str,
    series: pd.Series,
    rows: int,
    max_sample_values: int,
) -> _ColumnProfile:
    null_count = int(series.isna().sum())
    non_null = max(rows - null_count, 0)
    null_ratio = round(null_count / rows, 4) if rows > 0 else 0.0
    try:
        unique_count = int(series.nunique(dropna=True))
    except TypeError:
        unique_count = int(series.dropna().astype(str).nunique())
    unique_ratio = round(unique_count / non_null, 4) if non_null > 0 else 0.0
    dtype_family = _classify_dtype_family(series)
    sample_values, str_sample_values = _extract_sample_values(
        series, dtype_family, max_sample_values
    )

    is_key_name = bool(_KEY_SUFFIX_RE.search(column))
    avg_len = (
        sum(len(s) for s in str_sample_values) / len(str_sample_values)
        if str_sample_values
        else 0.0
    )
    is_unique_key = (
        rows > 0
        and null_ratio == 0.0
        and unique_ratio >= 0.9999
        and dtype_family not in {"bool", "float"}
        and avg_len <= 64
    )
    is_key_candidate = False
    if rows > 0 and non_null > 0 and dtype_family not in {"bool", "float"} and avg_len <= 64:
        if null_ratio <= 0.05 and unique_ratio >= 0.95 and (unique_count >= 2 or is_key_name):
            is_key_candidate = True
        elif is_key_name and null_ratio <= 0.20 and unique_count >= 2:
            is_key_candidate = True

    return _ColumnProfile(
        table=table,
        column=column,
        node_id=column_node_id(table, column),
        dtype=str(series.dtype),
        dtype_family=dtype_family,
        null_ratio=null_ratio,
        unique_ratio=unique_ratio,
        unique_count=unique_count,
        is_key_candidate=is_key_candidate,
        is_unique_key=is_unique_key,
        sample_values=sample_values,
        str_sample_values=str_sample_values,
    )


def _overlap_ratio(set_a: frozenset[Any], set_b: frozenset[Any]) -> float:
    if not set_a or not set_b:
        return 0.0
    inter = len(set_a & set_b)
    if inter == 0:
        return 0.0
    # Containment ratio (FK subset of PK) handles partial foreign-key coverage cleanly.
    return round(max(inter / len(set_a), inter / len(set_b)), 4)


def _cardinality(left: _ColumnProfile, right: _ColumnProfile) -> str:
    if left.is_unique_key and right.is_unique_key:
        return "1:1"
    if left.is_unique_key:
        return "1:N"
    if right.is_unique_key:
        return "N:1"
    return "N:M"


def _infer_join_edges(
    table_names: list[str],
    profiles_by_table: dict[str, list[_ColumnProfile]],
    *,
    min_confidence: float,
    max_joins_per_pair: int,
) -> list[GraphEdge]:
    edges: list[GraphEdge] = []
    for i, table_a in enumerate(table_names):
        cols_a = profiles_by_table.get(table_a, [])
        for table_b in table_names[i + 1 :]:
            cols_b = profiles_by_table.get(table_b, [])
            pair_candidates: list[GraphEdge] = []
            for left in cols_a:
                if left.dtype_family in {"bool", "float"} or not left.sample_values:
                    continue
                for right in cols_b:
                    if right.dtype_family in {"bool", "float"} or not right.sample_values:
                        continue
                    compatible = _dtypes_compatible(left.dtype_family, right.dtype_family)
                    name_sim = _column_name_similarity(
                        table_a, left.column, table_b, right.column
                    )
                    if not compatible and name_sim < 0.85:
                        continue
                    if compatible and name_sim < 0.45:
                        continue

                    overlap = (
                        _overlap_ratio(left.sample_values, right.sample_values)
                        if compatible
                        else _overlap_ratio(left.str_sample_values, right.str_sample_values)
                    )
                    if overlap <= 0.0:
                        continue

                    if left.is_unique_key or right.is_unique_key:
                        key_bonus = 0.15
                    elif left.is_key_candidate or right.is_key_candidate:
                        key_bonus = 0.06
                    else:
                        key_bonus = 0.0

                    score = 0.40 * name_sim + 0.45 * overlap + key_bonus
                    if not (left.is_key_candidate or right.is_key_candidate) and min(
                        left.unique_count, right.unique_count
                    ) <= 2:
                        score *= 0.50
                    if not compatible:
                        score *= 0.65
                    confidence = round(min(max(score, 0.0), 1.0), 4)
                    if confidence < min_confidence:
                        continue

                    pair_candidates.append(
                        GraphEdge(
                            source=left.node_id,
                            target=right.node_id,
                            kind="join_candidate",
                            weight=confidence,
                            metadata={
                                "left_table": table_a,
                                "left_column": left.column,
                                "right_table": table_b,
                                "right_column": right.column,
                                "name_similarity": round(name_sim, 4),
                                "dtype_compatible": compatible,
                                "overlap_ratio": overlap,
                                "confidence": confidence,
                                "cardinality": _cardinality(left, right),
                            },
                        )
                    )

            pair_candidates.sort(
                key=lambda edge: (
                    -edge.weight,
                    edge.metadata["left_column"],
                    edge.metadata["right_column"],
                )
            )
            edges.extend(pair_candidates[:max_joins_per_pair])
    return edges


def _parse_lineage_records(
    lineage: Any, default_target: str | None
) -> list[tuple[str, str, str, dict[str, Any]]]:
    """Normalize flexible lineage inputs into ``(source_table, target_table, relation, extra)``."""
    if not lineage:
        return []
    records: list[tuple[str, str, str, dict[str, Any]]] = []

    def _from_audit_dict(target: str, payload: Mapping[str, Any]) -> None:
        upstream = str(payload.get("upstream_table") or payload.get("catalog_urn") or "").strip()
        if not upstream:
            return
        extra: dict[str, Any] = {}
        for key in ("catalog_urn", "upstream_table", "owner", "extracted_at", "freshness_sla_hours"):
            if payload.get(key) not in (None, ""):
                extra[key] = payload[key]
        records.append((upstream, target, "upstream", extra))

    if isinstance(lineage, Mapping):
        if "upstream_table" in lineage or "catalog_urn" in lineage:
            target = str(lineage.get("target") or lineage.get("table") or default_target or "").strip()
            if target:
                _from_audit_dict(target, lineage)
            return records
        for target_table, spec in lineage.items():
            target = str(target_table).strip()
            if not target:
                continue
            if isinstance(spec, str) and spec.strip():
                records.append((spec.strip(), target, "derived_from", {}))
            elif isinstance(spec, Mapping):
                _from_audit_dict(target, spec)
            elif isinstance(spec, Sequence):
                for item in spec:
                    if isinstance(item, str) and item.strip():
                        records.append((item.strip(), target, "derived_from", {}))
        return records

    if isinstance(lineage, Sequence) and not isinstance(lineage, (str, bytes)):
        for entry in lineage:
            if isinstance(entry, tuple) and len(entry) >= 2:
                src = str(entry[0]).strip()
                dst = str(entry[1]).strip()
                rel = str(entry[2]).strip() if len(entry) >= 3 and entry[2] else "derived_from"
                if src and dst:
                    records.append((src, dst, rel, {}))
            elif isinstance(entry, Mapping):
                src = str(
                    entry.get("source")
                    or entry.get("from")
                    or entry.get("upstream_table")
                    or entry.get("catalog_urn")
                    or ""
                ).strip()
                dst = str(
                    entry.get("target")
                    or entry.get("to")
                    or entry.get("downstream_table")
                    or default_target
                    or ""
                ).strip()
                rel = str(entry.get("relation") or "derived_from").strip()
                extra = {
                    k: v
                    for k, v in entry.items()
                    if k
                    not in {"source", "from", "target", "to", "downstream_table", "relation"}
                    and v not in (None, "")
                }
                if src and dst:
                    records.append((src, dst, rel, extra))
    return records


def _extract_expression_columns(expression: str) -> list[str]:
    expr = (expression or "").strip()
    if not expr:
        return []
    try:
        tree = ast.parse(expr, mode="eval")
    except SyntaxError:
        return []
    names: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and node.id not in names:
            names.append(node.id)
    return names


class SchemaGraph:
    """Queryable graph of tables, columns, inferred FK joins, lineage, and metrics."""

    def __init__(
        self,
        *,
        tables: Sequence[str],
        nodes: Mapping[str, GraphNode],
        edges: Sequence[GraphEdge],
    ) -> None:
        self.tables: tuple[str, ...] = tuple(tables)
        self.nodes: dict[str, GraphNode] = dict(nodes)
        self.edges: tuple[GraphEdge, ...] = tuple(edges)
        self._out_adj: dict[str, list[GraphEdge]] = {}
        self._in_adj: dict[str, list[GraphEdge]] = {}
        for edge in self.edges:
            self._out_adj.setdefault(edge.source, []).append(edge)
            self._in_adj.setdefault(edge.target, []).append(edge)

    def _resolve_node_id(self, node_id: str) -> str:
        if node_id in self.nodes:
            return node_id
        prefixed = table_node_id(node_id)
        if prefixed in self.nodes:
            return prefixed
        return node_id

    def neighbors(
        self,
        node_id: str,
        *,
        edge_kinds: Sequence[str] | None = None,
        direction: Literal["both", "out", "in"] = "both",
    ) -> list[dict[str, Any]]:
        """Return neighboring nodes and connecting edges for *node_id*."""
        resolved = self._resolve_node_id(node_id)
        if resolved not in self.nodes:
            return []
        allowed = set(edge_kinds) if edge_kinds is not None else None
        results: list[dict[str, Any]] = []

        if direction in {"both", "out"}:
            for edge in self._out_adj.get(resolved, ()):
                if allowed is not None and edge.kind not in allowed:
                    continue
                target_node = self.nodes.get(edge.target)
                if target_node is not None:
                    results.append(
                        {
                            "node": target_node.to_dict(),
                            "edge": edge.to_dict(),
                            "direction": "out",
                        }
                    )
        if direction in {"both", "in"}:
            for edge in self._in_adj.get(resolved, ()):
                if allowed is not None and edge.kind not in allowed:
                    continue
                source_node = self.nodes.get(edge.source)
                if source_node is not None:
                    results.append(
                        {
                            "node": source_node.to_dict(),
                            "edge": edge.to_dict(),
                            "direction": "in",
                        }
                    )

        results.sort(
            key=lambda item: (-float(item["edge"]["weight"]), str(item["node"]["id"]))
        )
        return results

    def find_join_paths(
        self,
        table_a: str,
        table_b: str,
        *,
        max_hops: int = 3,
    ) -> list[dict[str, Any]]:
        """Find ranked multi-hop join paths between *table_a* and *table_b*."""
        start = table_a[len("table:") :] if table_a.startswith("table:") else table_a
        goal = table_b[len("table:") :] if table_b.startswith("table:") else table_b
        if (
            not start
            or not goal
            or start == goal
            or max_hops <= 0
            or table_node_id(start) not in self.nodes
            or table_node_id(goal) not in self.nodes
        ):
            return []

        # Build undirected table-level join adjacency from join_candidate edges.
        table_adj: dict[str, list[dict[str, Any]]] = {}
        for edge in self.edges:
            if edge.kind != "join_candidate":
                continue
            meta = edge.metadata
            lt, lc = str(meta["left_table"]), str(meta["left_column"])
            rt, rc = str(meta["right_table"]), str(meta["right_column"])
            card = str(meta.get("cardinality", "N:M"))
            rev_card = {"1:N": "N:1", "N:1": "1:N"}.get(card, card)
            table_adj.setdefault(lt, []).append(
                {
                    "from_table": lt,
                    "from_column": lc,
                    "to_table": rt,
                    "to_column": rc,
                    "confidence": float(edge.weight),
                    "overlap_ratio": float(meta.get("overlap_ratio", 0.0)),
                    "dtype_compatible": bool(meta.get("dtype_compatible", True)),
                    "cardinality": card,
                }
            )
            table_adj.setdefault(rt, []).append(
                {
                    "from_table": rt,
                    "from_column": rc,
                    "to_table": lt,
                    "to_column": lc,
                    "confidence": float(edge.weight),
                    "overlap_ratio": float(meta.get("overlap_ratio", 0.0)),
                    "dtype_compatible": bool(meta.get("dtype_compatible", True)),
                    "cardinality": rev_card,
                }
            )

        paths: list[dict[str, Any]] = []
        queue: deque[tuple[str, list[str], list[dict[str, Any]], float]] = deque(
            [(start, [start], [], 1.0)]
        )
        while queue:
            current, visited_tables, steps, conf = queue.popleft()
            for hop in table_adj.get(current, ()):
                nxt = str(hop["to_table"])
                if nxt in visited_tables:
                    continue
                next_tables = [*visited_tables, nxt]
                next_steps = [*steps, hop]
                next_conf = round(conf * float(hop["confidence"]), 4)
                if nxt == goal:
                    paths.append(
                        {
                            "tables": next_tables,
                            "hops": len(next_steps),
                            "confidence": next_conf,
                            "steps": next_steps,
                        }
                    )
                elif len(next_steps) < max_hops:
                    queue.append((nxt, next_tables, next_steps, next_conf))

        paths.sort(key=lambda item: (item["hops"], -item["confidence"], item["tables"]))
        return paths

    def to_dict(self) -> dict[str, Any]:
        """Serialize the entire graph to a JSON-compatible dictionary."""
        return {
            "tables": list(self.tables),
            "nodes": [node.to_dict() for node in self.nodes.values()],
            "edges": [edge.to_dict() for edge in self.edges],
            "stats": {
                "table_count": sum(1 for n in self.nodes.values() if n.kind == "table"),
                "local_table_count": len(self.tables),
                "column_count": sum(1 for n in self.nodes.values() if n.kind == "column"),
                "metric_count": sum(1 for n in self.nodes.values() if n.kind == "metric"),
                "join_candidate_count": sum(
                    1 for e in self.edges if e.kind == "join_candidate"
                ),
                "lineage_count": sum(1 for e in self.edges if e.kind == "lineage"),
                "metric_edge_count": sum(1 for e in self.edges if e.kind == "metric_source"),
            },
        }

    def render_prompt_summary(self, max_chars: int = _DEFAULT_PROMPT_MAX_CHARS) -> str:
        """Render a concise planning prompt summary, or ``""`` when trivially single-table.

        Returns an empty string when there is at most one local table and no
        metrics or lineage edges, keeping simple single-table sessions at zero
        prompt overhead.
        """
        if max_chars <= 0:
            raise ValueError("max_chars 必须为正整数。")

        metric_nodes = [node for node in self.nodes.values() if node.kind == "metric"]
        lineage_edges = [edge for edge in self.edges if edge.kind == "lineage"]
        join_edges = sorted(
            (edge for edge in self.edges if edge.kind == "join_candidate"),
            key=lambda edge: (-edge.weight, edge.source, edge.target),
        )

        if len(self.tables) <= 1 and not metric_nodes and not lineage_edges:
            return ""

        lines: list[str] = ["工作区结构与业务语义图（Schema / FK / 血缘 / 指标映射）："]

        if self.tables:
            lines.append("表概览：")
            for table in self.tables:
                tnode = self.nodes.get(table_node_id(table))
                if tnode is None:  # pragma: no cover - self.tables always present in nodes
                    continue
                rows = tnode.metadata.get("rows", 0)
                cols = tnode.metadata.get("columns", 0)
                key_cols = [
                    str(n.metadata.get("column"))
                    for n in self.nodes.values()
                    if n.kind == "column"
                    and n.metadata.get("table") == table
                    and n.metadata.get("is_key_candidate")
                ]
                key_hint = f"，候选键：{', '.join(key_cols[:4])}" if key_cols else ""
                lines.append(f"- {table}（{rows} 行 × {cols} 列{key_hint}）")

        if join_edges:
            lines.append("推断关联/外键候选（跨表分析优先使用 join_datasets 或 query_database）：")
            for edge in join_edges[:8]:
                meta = edge.metadata
                dtype_note = "" if meta.get("dtype_compatible", True) else ", 类型不同需先转换"
                lines.append(
                    f"- {meta['left_table']}.{meta['left_column']} <-> "
                    f"{meta['right_table']}.{meta['right_column']} "
                    f"({meta['cardinality']}, conf={edge.weight:.2f}, "
                    f"overlap={meta['overlap_ratio']:.0%}{dtype_note})"
                )

        if lineage_edges:
            lines.append("数据血缘：")
            for edge in lineage_edges[:6]:
                src_node = self.nodes.get(edge.source)
                dst_node = self.nodes.get(edge.target)
                src_label = src_node.label if src_node else edge.source
                dst_label = dst_node.label if dst_node else edge.target
                rel = edge.metadata.get("relation", "derived_from")
                owner = edge.metadata.get("owner")
                owner_part = f", owner={owner}" if owner else ""
                lines.append(f"- {src_label} -> {dst_label} ({rel}{owner_part})")

        if metric_nodes:
            lines.append("业务指标语义映射：")
            for mnode in metric_nodes[:8]:
                meta = mnode.metadata
                linked = [
                    f"{e.metadata['table']}.{e.metadata['column']}"
                    for e in self._out_adj.get(mnode.id, ())
                    if e.kind == "metric_source"
                ]
                expr = meta.get("expression") or ""
                aliases = meta.get("aliases") or []
                parts = [f"- {mnode.label}"]
                if aliases:
                    parts.append(f"别名={'/'.join(aliases[:3])}")
                if expr:
                    parts.append(f"公式={expr}")
                if linked:
                    parts.append(f"映射列={', '.join(linked[:6])}")
                elif meta.get("source_columns"):
                    parts.append(f"声明列(未匹配)={', '.join(meta['source_columns'][:4])}")
                lines.append("；".join(parts))

        # Assemble lines within max_chars budget cleanly on line boundaries.
        out_lines: list[str] = []
        used = 0
        truncated = False
        suffix = "\n…（图谱摘要已按预算截断）"
        for line in lines:
            cost = len(line) + (1 if out_lines else 0)
            if used + cost + len(suffix) > max_chars:
                truncated = True
                break
            out_lines.append(line)
            used += cost
        if not out_lines:
            return lines[0][:max_chars]
        rendered = "\n".join(out_lines)
        if truncated:
            rendered = (rendered + suffix)[:max_chars]
        return rendered


def build_schema_graph(
    tables: Mapping[str, pd.DataFrame],
    metrics: Sequence[MetricDefinition] | None = None,
    lineage: Any = None,
    *,
    min_confidence: float = _DEFAULT_MIN_CONFIDENCE,
    max_sample_values: int = _DEFAULT_MAX_SAMPLE_VALUES,
    max_joins_per_pair: int = _DEFAULT_MAX_JOINS_PER_PAIR,
) -> SchemaGraph:
    """Build a :class:`SchemaGraph` from DataFrames, optional metrics, and lineage.

    Args:
        tables: Mapping of ``table_name -> DataFrame``.
        metrics: Optional sequence of :class:`~data_agent.metrics.MetricDefinition`.
        lineage: Optional table lineage specification (``audit_lineage.json`` dict,
            sequence of ``(src, dst)`` tuples/dicts, or ``{target: upstream}`` map).
        min_confidence: Minimum score in [0, 1] required to emit a ``join_candidate`` edge.
        max_sample_values: Maximum distinct values sampled per column for value overlap.
        max_joins_per_pair: Maximum inferred join edges retained per table pair.

    Returns:
        Constructed :class:`SchemaGraph`.
    """
    nodes: dict[str, GraphNode] = {}
    edges: list[GraphEdge] = []
    table_names: list[str] = []
    profiles_by_table: dict[str, list[_ColumnProfile]] = {}
    col_lookup_exact: dict[str, list[tuple[str, str]]] = {}
    col_lookup_lower: dict[str, list[tuple[str, str]]] = {}

    for raw_name, frame in tables.items():
        if not isinstance(frame, pd.DataFrame):
            raise TypeError(f"表 {raw_name!r} 必须是 pandas DataFrame。")
        tname = str(raw_name).strip() or "table"
        table_names.append(tname)
        tid = table_node_id(tname)
        rows, cols = len(frame), len(frame.columns)
        nodes[tid] = GraphNode(
            id=tid,
            kind="table",
            label=tname,
            metadata={"table": tname, "rows": rows, "columns": cols, "external": False},
        )
        col_profiles: list[_ColumnProfile] = []
        for idx, raw_col in enumerate(frame.columns):
            col_name = str(raw_col)
            profile = _profile_column(tname, col_name, frame.iloc[:, idx], rows, max_sample_values)
            col_profiles.append(profile)
            nodes[profile.node_id] = GraphNode(
                id=profile.node_id,
                kind="column",
                label=f"{tname}.{col_name}",
                metadata={
                    "table": tname,
                    "column": col_name,
                    "dtype": profile.dtype,
                    "dtype_family": profile.dtype_family,
                    "null_ratio": profile.null_ratio,
                    "unique_ratio": profile.unique_ratio,
                    "unique_count": profile.unique_count,
                    "is_key_candidate": profile.is_key_candidate,
                },
            )
            edges.append(
                GraphEdge(
                    source=tid,
                    target=profile.node_id,
                    kind="has_column",
                    weight=1.0,
                    metadata={"table": tname, "column": col_name},
                )
            )
            col_lookup_exact.setdefault(col_name, []).append((tname, col_name))
            col_lookup_lower.setdefault(col_name.lower(), []).append((tname, col_name))
        profiles_by_table[tname] = col_profiles

    if len(table_names) >= 2:
        edges.extend(
            _infer_join_edges(
                table_names,
                profiles_by_table,
                min_confidence=min_confidence,
                max_joins_per_pair=max_joins_per_pair,
            )
        )

    default_target = table_names[0] if table_names else None
    seen_lineage: set[tuple[str, str, str]] = set()
    for src_table, dst_table, relation, extra in _parse_lineage_records(lineage, default_target):
        src_id = table_node_id(src_table)
        dst_id = table_node_id(dst_table)
        if src_id not in nodes:
            nodes[src_id] = GraphNode(
                id=src_id,
                kind="table",
                label=src_table,
                metadata={"table": src_table, "external": True, **extra},
            )
        if dst_id not in nodes:
            nodes[dst_id] = GraphNode(
                id=dst_id,
                kind="table",
                label=dst_table,
                metadata={"table": dst_table, "external": True},
            )
        key = (src_id, dst_id, relation)
        if key not in seen_lineage:
            seen_lineage.add(key)
            edges.append(
                GraphEdge(
                    source=src_id,
                    target=dst_id,
                    kind="lineage",
                    weight=1.0,
                    metadata={"relation": relation, **extra},
                )
            )

    for metric in metrics or ():
        mid = metric_node_id(metric.name)
        nodes[mid] = GraphNode(
            id=mid,
            kind="metric",
            label=metric.name,
            metadata={
                "name": metric.name,
                "description": metric.description,
                "expression": metric.expression,
                "aliases": list(metric.aliases),
                "source_columns": list(metric.source_columns),
            },
        )
        refs = list(metric.source_columns)
        inferred_from_expr = False
        if not refs and metric.expression:
            refs = _extract_expression_columns(metric.expression)
            inferred_from_expr = True

        seen_metric_targets: set[str] = set()
        for ref in refs:
            cleaned = str(ref).strip()
            if not cleaned:
                continue
            matches: list[tuple[str, str]] = []
            if "." in cleaned:
                ref_table, ref_col = cleaned.split(".", 1)
                for tname, cname in col_lookup_exact.get(ref_col, ()):
                    if tname == ref_table:
                        matches.append((tname, cname))
                if not matches:
                    for tname, cname in col_lookup_lower.get(ref_col.lower(), ()):
                        if tname.lower() == ref_table.lower():
                            matches.append((tname, cname))
            else:
                matches = list(col_lookup_exact.get(cleaned, ())) or list(
                    col_lookup_lower.get(cleaned.lower(), ())
                )
            for tname, cname in matches:
                cid = column_node_id(tname, cname)
                if cid in seen_metric_targets:
                    continue
                seen_metric_targets.add(cid)
                edges.append(
                    GraphEdge(
                        source=mid,
                        target=cid,
                        kind="metric_source",
                        weight=1.0,
                        metadata={
                            "metric": metric.name,
                            "table": tname,
                            "column": cname,
                            "reference": cleaned,
                            **({"inferred_from_expression": True} if inferred_from_expr else {}),
                        },
                    )
                )

    return SchemaGraph(tables=table_names, nodes=nodes, edges=edges)


__all__ = [
    "GraphEdge",
    "GraphNode",
    "SchemaGraph",
    "build_schema_graph",
    "column_node_id",
    "metric_node_id",
    "table_node_id",
]

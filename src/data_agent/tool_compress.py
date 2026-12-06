"""Structure-aware deterministic tool output compressor (headroom / rtk inspired).

Reduces token bloat in ReAct tool messages, sandbox stdout, traces, and history
messages without external dependencies:

1. **JSON structure compression** (`json_array` / `json_object`): compacts
   repetitive JSON arrays of dicts (or JSON objects wrapping large record/row
   lists) into schema + numeric summary + head/tail + error/outlier rows with
   exact omitted counts.
2. **Repetitive line folding** (`line_fold`): collapses consecutive duplicate
   or structurally repetitive log/table lines into ``... [repeated N lines] ...``
   while preserving error/exception/traceback/FATAL/ERROR/WARNING/NaN/anomaly
   lines byte-for-byte.
3. **Structured head+tail fallback** (`head_tail`): bounds unstructured prose
   or still-oversized text while preserving critical diagnostic lines verbatim.

Small outputs (``len(text) <= max_chars``) are returned untouched (`passthrough`).
"""

from __future__ import annotations

import json
import math
import re
import statistics
from dataclasses import dataclass
from typing import Any

#: Pattern identifying critical diagnostic lines that MUST be preserved byte-for-byte.
_CRITICAL_LINE_RE = re.compile(
    r"(?:"
    r"Traceback \(most recent call last\)"
    r"|^\s*File \".+\", line \d+"
    r"|(?i:\b(?:FATAL|CRITICAL|ERROR|WARNING|WARN|EXCEPTION|TRACEBACK|ANOMALY|ANOMALIES|OUTLIER|OUTLIERS)\b)"
    r"|\b[A-Z][A-Za-z0-9_]*(?:Error|Exception|Warning)\b"
    r"|\b(?:NaN|nan|-?Inf|-?inf|Infinity)\b"
    r"|异常|报错|错误|失败|警告"
    r")"
)

_ERROR_DICT_KEYS = frozenset(
    {"error", "errors", "exception", "traceback", "fatal", "warning", "warnings"}
)
_STATUS_DICT_KEYS = frozenset({"status", "level", "severity", "state"})
_STATUS_ERROR_RE = re.compile(
    r"\b(?:error|fail|failed|failure|fatal|critical|warn|warning|exception|anomaly)\b",
    re.IGNORECASE,
)

# Token normalizers for detecting structurally repetitive consecutive lines.
_ISO_TS_RE = re.compile(
    r"\b\d{4}[-/]\d{2}[-/]\d{2}(?:[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?)?\b"
)
_UUID_RE = re.compile(
    r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b"
)
_HEX_RE = re.compile(r"\b0x[0-9a-fA-F]+\b")
_NUM_RE = re.compile(r"(?<![A-Za-z_])[-+]?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?(?![A-Za-z_])")
_WHITESPACE_RE = re.compile(r"\s+")

_DEFAULT_MAX_CHARS = 12_000


@dataclass(frozen=True, slots=True)
class CompressedOutput:
    """Structured result returned by :func:`compress_tool_output`."""

    text: str
    original_chars: int
    compressed_chars: int
    saved_ratio: float
    strategy: str
    preserved_error_lines: int


def is_critical_line(line: str) -> bool:
    """Return True if *line* contains critical error/warning/anomaly diagnostics."""
    return bool(line and _CRITICAL_LINE_RE.search(line))


def _count_critical_lines(text: str) -> int:
    if not text:
        return 0
    return sum(1 for line in text.splitlines() if is_critical_line(line))


def _saved_ratio(original_chars: int, compressed_chars: int) -> float:
    if original_chars <= 0 or compressed_chars >= original_chars:
        return 0.0
    return round(1.0 - (compressed_chars / original_chars), 4)


def _json_type_name(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, int):
        return "int"
    if isinstance(value, float):
        return "float"
    if isinstance(value, str):
        return "str"
    if isinstance(value, list):
        return "list"
    if isinstance(value, dict):
        return "dict"
    return type(value).__name__  # pragma: no cover - json.loads only yields above types


def _row_has_error(row: dict[str, Any]) -> bool:
    """Return True when a JSON dict record carries error/warning/NaN/anomaly signal."""
    for key, value in row.items():
        key_lower = str(key).strip().lower()
        if key_lower in _ERROR_DICT_KEYS and value not in (None, "", False, 0, [], {}):
            if not (isinstance(value, str) and value.strip().lower() in {"ok", "none", "null", "0"}):
                return True
        if key_lower in _STATUS_DICT_KEYS and isinstance(value, str):
            if _STATUS_ERROR_RE.search(value):
                return True
        if isinstance(value, float) and not math.isfinite(value):
            return True
        if isinstance(value, str) and is_critical_line(value):
            return True
    return False


def _seq_row_has_error(row: list[Any]) -> bool:
    """Return True when a tabular JSON list row carries error/warning/NaN/anomaly signal."""
    for value in row:
        if isinstance(value, float) and not math.isfinite(value):
            return True
        if isinstance(value, str) and is_critical_line(value):
            return True
    return False


def _numeric_outliers(indexed_values: list[tuple[int, float]]) -> dict[int, float]:
    """Identify numeric outlier row indices with severity score (IQR or z-score)."""
    n = len(indexed_values)
    if n < 6:
        return {}
    vals = sorted(val for _, val in indexed_values)
    q1 = vals[n // 4]
    q3 = vals[(3 * n) // 4]
    med = statistics.median(vals)
    iqr = q3 - q1
    outliers: dict[int, float] = {}
    if iqr > 0:
        low = q1 - 1.5 * iqr
        high = q3 + 1.5 * iqr
        for idx, val in indexed_values:
            if val < low or val > high:
                outliers[idx] = abs(val - med) / iqr
        return outliers
    # IQR == 0 (e.g. near-constant column with isolated spikes): fall back to z-score.
    mean_val = sum(vals) / n
    stdev = statistics.pstdev(vals)
    if stdev > 0:
        for idx, val in indexed_values:
            z = abs(val - mean_val) / stdev
            if z > 2.5:
                outliers[idx] = z
    return outliers


def _analyze_dict_rows(
    rows: list[dict[str, Any]],
) -> tuple[dict[str, str], dict[str, dict[str, Any]], set[int], dict[int, tuple[float, str]]]:
    """Infer schema, numeric stats, error row indices, and numeric outlier indices."""
    col_types: dict[str, list[str]] = {}
    numeric_cols: dict[str, list[tuple[int, float]]] = {}
    null_counts: dict[str, int] = {}
    error_indices: set[int] = set()

    for idx, row in enumerate(rows):
        if _row_has_error(row):
            error_indices.add(idx)
        for key, value in row.items():
            name = str(key)
            tname = _json_type_name(value)
            seen = col_types.setdefault(name, [])
            if tname not in seen:
                seen.append(tname)
            if value is None:
                null_counts[name] = null_counts.get(name, 0) + 1
            elif isinstance(value, (int, float)) and not isinstance(value, bool):
                fval = float(value)
                if math.isfinite(fval):
                    numeric_cols.setdefault(name, []).append((idx, fval))

    schema = {name: "|".join(types) for name, types in col_types.items()}
    numeric_summary: dict[str, dict[str, Any]] = {}
    outlier_map: dict[int, tuple[float, str]] = {}

    for col, indexed in numeric_cols.items():
        if not indexed:  # pragma: no cover - numeric_cols only populated with values
            continue
        vals = [v for _, v in indexed]
        summary_entry: dict[str, Any] = {
            "min": round(min(vals), 4),
            "max": round(max(vals), 4),
            "mean": round(sum(vals) / len(vals), 4),
            "count": len(vals),
        }
        nulls = null_counts.get(col, 0)
        if nulls:
            summary_entry["nulls"] = nulls
        numeric_summary[col] = summary_entry

        for row_idx, severity in _numeric_outliers(indexed).items():
            existing = outlier_map.get(row_idx)
            if existing is None or severity > existing[0]:
                outlier_map[row_idx] = (severity, f"outlier:{col}")

    return schema, numeric_summary, error_indices, outlier_map


def _select_notable_indices(
    total: int,
    head_idx: list[int],
    tail_idx: list[int],
    error_indices: set[int],
    outlier_map: dict[int, tuple[float, str]],
    max_notable: int,
) -> tuple[list[int], dict[int, str]]:
    """Select middle error/outlier indices not already covered by head/tail."""
    covered = set(head_idx) | set(tail_idx)
    reasons: dict[int, str] = {}
    selected: list[int] = []

    middle_errors = sorted(idx for idx in error_indices if idx not in covered)
    for idx in middle_errors[:max_notable]:
        selected.append(idx)
        reasons[idx] = "error"

    remaining_slots = max_notable - len(selected)
    if remaining_slots > 0:
        ranked_outliers = sorted(
            (
                (score, idx, label)
                for idx, (score, label) in outlier_map.items()
                if idx not in covered and idx not in reasons
            ),
            key=lambda item: (-item[0], item[1]),
        )
        for _, idx, label in ranked_outliers[:remaining_slots]:
            selected.append(idx)
            reasons[idx] = label

    selected.sort()
    return selected, reasons


def _compress_dict_array(
    rows: list[dict[str, Any]],
    max_chars: int,
    *,
    strategy_name: str = "json_array",
) -> tuple[dict[str, Any], str, int] | None:
    """Compact a list of JSON dicts into schema + stats + head/tail + notable rows."""
    total = len(rows)
    if total < 2:
        return None
    schema, numeric_summary, error_indices, outlier_map = _analyze_dict_rows(rows)

    # Progressively tighten sample counts so the serialized JSON fits within max_chars.
    schedules = (
        (5, 3, 6, True),
        (3, 2, 4, True),
        (2, 1, 3, True),
        (2, 1, 2, False),
        (1, 1, 1, False),
        (1, 0, 1, False),
    )
    for head_n, tail_n, notable_n, include_stats in schedules:
        head_idx = list(range(min(head_n, total)))
        tail_start = max(len(head_idx), total - tail_n)
        tail_idx = list(range(tail_start, total)) if tail_n > 0 else []
        notable_idx, reasons = _select_notable_indices(
            total, head_idx, tail_idx, error_indices, outlier_map, notable_n
        )
        kept = set(head_idx) | set(tail_idx) | set(notable_idx)
        omitted = total - len(kept)
        preserved_errors = len(kept & error_indices)

        envelope: dict[str, Any] = {
            "_compressed": True,
            "strategy": strategy_name,
            "total_rows": total,
            "omitted_rows": omitted,
            "schema": schema,
        }
        if include_stats and numeric_summary:
            envelope["numeric_summary"] = numeric_summary
        envelope["head"] = [rows[i] for i in head_idx]
        if notable_idx:
            envelope["notable_rows"] = [
                {"index": i, "reason": reasons[i], "row": rows[i]} for i in notable_idx
            ]
        if tail_idx:
            envelope["tail"] = [rows[i] for i in tail_idx]

        rendered = json.dumps(envelope, ensure_ascii=False, separators=(",", ":"))
        if len(rendered) <= max_chars:
            return envelope, rendered, preserved_errors

    return None


def _compress_list_matrix(
    rows: list[list[Any]],
    columns: list[Any] | None,
    max_chars: int,
) -> tuple[dict[str, Any], int] | None:
    """Compact tabular list-of-lists rows (e.g. SQL query_database output)."""
    total = len(rows)
    if total < 4:
        return None
    error_indices = {idx for idx, row in enumerate(rows) if _seq_row_has_error(row)}
    outlier_map: dict[int, tuple[float, str]] = {}
    width = len(rows[0]) if rows else 0
    for col_idx in range(width):
        col_label = (
            str(columns[col_idx])
            if isinstance(columns, list) and col_idx < len(columns)
            else f"col_{col_idx}"
        )
        indexed: list[tuple[int, float]] = []
        for row_idx, row in enumerate(rows):
            if col_idx < len(row):
                val = row[col_idx]
                if isinstance(val, (int, float)) and not isinstance(val, bool):
                    fval = float(val)
                    if math.isfinite(fval):
                        indexed.append((row_idx, fval))
        for row_idx, severity in _numeric_outliers(indexed).items():
            existing = outlier_map.get(row_idx)
            if existing is None or severity > existing[0]:
                outlier_map[row_idx] = (severity, f"outlier:{col_label}")

    for head_n, tail_n, notable_n in ((5, 3, 6), (3, 2, 4), (2, 1, 2), (1, 1, 1)):
        head_idx = list(range(min(head_n, total)))
        tail_idx = list(range(max(len(head_idx), total - tail_n), total))
        notable_idx, reasons = _select_notable_indices(
            total, head_idx, tail_idx, error_indices, outlier_map, notable_n
        )
        kept = set(head_idx) | set(tail_idx) | set(notable_idx)
        omitted = total - len(kept)
        envelope: dict[str, Any] = {
            "_compressed": True,
            "total_rows": total,
            "omitted_rows": omitted,
            "head": [rows[i] for i in head_idx],
        }
        if notable_idx:
            envelope["notable_rows"] = [
                {"index": i, "reason": reasons[i], "row": rows[i]} for i in notable_idx
            ]
        if tail_idx:
            envelope["tail"] = [rows[i] for i in tail_idx]
        if len(json.dumps(envelope, ensure_ascii=False, separators=(",", ":"))) <= max_chars:
            return envelope, len(kept & error_indices)
    return None


def _try_compress_json(text: str, max_chars: int) -> CompressedOutput | None:
    stripped = text.strip()
    if not stripped or stripped[0] not in "[{":
        return None
    try:
        parsed = json.loads(stripped)
    except (ValueError, TypeError):
        return None

    original_chars = len(text)
    if isinstance(parsed, list) and len(parsed) >= 2 and all(isinstance(r, dict) for r in parsed):
        compact = _compress_dict_array(parsed, max_chars, strategy_name="json_array")
        if compact is None:
            return None
        _, rendered, preserved_errors = compact
        return CompressedOutput(
            text=rendered,
            original_chars=original_chars,
            compressed_chars=len(rendered),
            saved_ratio=_saved_ratio(original_chars, len(rendered)),
            strategy="json_array",
            preserved_error_lines=preserved_errors,
        )

    if isinstance(parsed, dict):
        changed = False
        preserved_errors = 0
        out: dict[str, Any] = {}
        sibling_columns = parsed.get("columns") if isinstance(parsed.get("columns"), list) else None
        per_field_budget = max(200, int(max_chars * 0.75))

        for key, value in parsed.items():
            if (
                isinstance(value, list)
                and len(value) >= 4
                and all(isinstance(item, dict) for item in value)
            ):
                compact = _compress_dict_array(value, per_field_budget, strategy_name="json_array")
                if compact is not None:
                    env, _, errs = compact
                    out[key] = env
                    preserved_errors += errs
                    changed = True
                    continue
            elif (
                isinstance(value, list)
                and len(value) >= 4
                and all(isinstance(item, list) for item in value)
            ):
                compact_matrix = _compress_list_matrix(value, sibling_columns, per_field_budget)
                if compact_matrix is not None:
                    env, errs = compact_matrix
                    out[key] = env
                    preserved_errors += errs
                    changed = True
                    continue
            elif isinstance(value, str) and len(value) > per_field_budget:
                sub = compress_tool_output(value, max_chars=per_field_budget)
                out[key] = sub.text
                preserved_errors += sub.preserved_error_lines
                changed = True
                continue
            out[key] = value

        if changed:
            rendered = json.dumps(out, ensure_ascii=False, separators=(",", ":"))
            if len(rendered) <= max_chars:
                return CompressedOutput(
                    text=rendered,
                    original_chars=original_chars,
                    compressed_chars=len(rendered),
                    saved_ratio=_saved_ratio(original_chars, len(rendered)),
                    strategy="json_object",
                    preserved_error_lines=preserved_errors,
                )

    return None


def _line_template(line: str) -> str:
    """Normalize variable tokens (timestamps/UUIDs/hex/numbers) into a structural key."""
    normalized = _ISO_TS_RE.sub("<TS>", line.strip())
    normalized = _UUID_RE.sub("<UUID>", normalized)
    normalized = _HEX_RE.sub("<HEX>", normalized)
    normalized = _NUM_RE.sub("<NUM>", normalized)
    normalized = _WHITESPACE_RE.sub(" ", normalized)
    return normalized


def _fold_repetitive_lines(lines: list[str]) -> tuple[list[str], int, int]:
    """Collapse consecutive duplicate or structurally repetitive non-critical lines.

    Critical lines (errors/exceptions/tracebacks/FATAL/ERROR/WARNING/NaN/anomaly)
    are NEVER folded and are preserved byte-for-byte.

    Returns:
        ``(folded_lines, omitted_line_count, preserved_error_lines)``.
    """
    result: list[str] = []
    omitted_total = 0
    preserved_errors = 0

    run: list[str] = []
    run_template: str | None = None

    def _flush_run() -> None:
        nonlocal omitted_total
        if not run:
            return
        if len(set(run)) == 1 and len(run) >= 3:
            # Exact consecutive duplicates: keep first line + exact omitted count.
            omitted = len(run) - 1
            result.append(run[0])
            result.append(f"... [repeated {omitted} lines] ...")
            omitted_total += omitted
        elif len(run) >= 4 and run_template not in ("", "<NUM>"):
            # Structurally repetitive lines (e.g. log/table rows with varying numbers):
            # keep first and last lines so range boundaries remain visible.
            omitted = len(run) - 2
            result.append(run[0])
            result.append(f"... [repeated {omitted} lines] ...")
            result.append(run[-1])
            omitted_total += omitted
        else:
            result.extend(run)
        run.clear()

    for line in lines:
        if is_critical_line(line):
            _flush_run()
            run_template = None
            result.append(line)
            preserved_errors += 1
            continue

        template = _line_template(line)
        if not run:
            run.append(line)
            run_template = template
        elif line == run[-1] or (template == run_template and template not in ("", "<NUM>")):
            run.append(line)
        else:
            _flush_run()
            run.append(line)
            run_template = template

    _flush_run()
    return result, omitted_total, preserved_errors


def _char_head_tail(text: str, max_chars: int) -> str:
    """Character-level head+tail split strictly bounded to *max_chars*."""
    placeholder = "\n... [omitted 000000 chars] ...\n"
    usable = max(max_chars - len(placeholder), 16)
    head_len = max(int(usable * 0.65), 8)
    tail_len = max(usable - head_len, 0)
    omitted = max(len(text) - head_len - tail_len, 0)
    marker = f"\n... [omitted {omitted} chars] ...\n"
    if tail_len > 0:
        overflow = (head_len + len(marker) + tail_len) - max_chars
        if overflow > 0:
            head_len = max(head_len - overflow, 1)
        return f"{text[:head_len]}{marker}{text[-tail_len:]}"[:max_chars]
    return text[:max_chars]


def _compress_head_tail(
    text: str,
    max_chars: int,
    *,
    original_chars: int,
) -> CompressedOutput:
    """Bound text via structured head+tail while keeping critical diagnostic lines verbatim."""
    if max_chars < 40:
        sliced = text[:max_chars]
        return CompressedOutput(
            text=sliced,
            original_chars=original_chars,
            compressed_chars=len(sliced),
            saved_ratio=_saved_ratio(original_chars, len(sliced)),
            strategy="head_tail",
            preserved_error_lines=_count_critical_lines(sliced),
        )

    lines = text.splitlines()
    if len(lines) <= 2:
        assembled = _char_head_tail(text, max_chars)
        return CompressedOutput(
            text=assembled,
            original_chars=original_chars,
            compressed_chars=len(assembled),
            saved_ratio=_saved_ratio(original_chars, len(assembled)),
            strategy="head_tail",
            preserved_error_lines=_count_critical_lines(assembled),
        )

    critical_indices = [idx for idx, line in enumerate(lines) if is_critical_line(line)]

    # Reserve up to 40% of budget for critical diagnostic lines that fall in the omitted middle.
    error_budget = int(max_chars * 0.40)
    marker_reserve = 84
    structural_budget = max(max_chars - marker_reserve, 40)

    def _fit_with_middle_errors(head_cap: int, tail_cap: int) -> tuple[list[int], list[int], list[int]]:
        h_idx: list[int] = []
        used = 0
        for idx in range(len(lines)):
            cost = len(lines[idx]) + (1 if h_idx else 0)
            if used + cost > head_cap:
                break
            h_idx.append(idx)
            used += cost

        h_end = h_idx[-1] if h_idx else -1
        t_idx: list[int] = []
        used = 0
        for idx in range(len(lines) - 1, h_end, -1):
            cost = len(lines[idx]) + (1 if t_idx else 0)
            if used + cost > tail_cap:
                break
            t_idx.append(idx)
            used += cost
        t_idx.reverse()

        covered = set(h_idx) | set(t_idx)
        mid_errs: list[int] = []
        err_used = 0
        for idx in critical_indices:
            if idx in covered:
                continue
            cost = len(lines[idx]) + 1
            if err_used + cost <= error_budget:
                mid_errs.append(idx)
                err_used += cost
        return h_idx, t_idx, mid_errs

    # Measure middle critical lines size first to shrink head/tail cleanly so everything fits.
    _probe_h, _probe_t, mid_errors = _fit_with_middle_errors(
        int(structural_budget * 0.55), int(structural_budget * 0.35)
    )
    mid_err_chars = sum(len(lines[i]) + 1 for i in mid_errors)
    remaining_for_ends = max(structural_budget - mid_err_chars, 20)
    head_lines, tail_lines, mid_errors = _fit_with_middle_errors(
        int(remaining_for_ends * 0.60), int(remaining_for_ends * 0.40)
    )

    if not head_lines and not tail_lines:
        # Degenerate case: every line individually exceeds the line budget.
        if mid_errors:
            err_block = "\n".join(lines[i] for i in mid_errors)
            marker = f"\n... [omitted {max(len(text) - len(err_block), 0)} chars] ...\n"
            head_room = max_chars - len(err_block) - len(marker)
            if head_room >= 20:
                assembled = f"{text[:head_room]}{marker}{err_block}"[:max_chars]
            else:
                assembled = err_block[:max_chars]
        else:
            assembled = _char_head_tail(text, max_chars)
        return CompressedOutput(
            text=assembled,
            original_chars=original_chars,
            compressed_chars=len(assembled),
            saved_ratio=_saved_ratio(original_chars, len(assembled)),
            strategy="head_tail",
            preserved_error_lines=_count_critical_lines(assembled),
        )

    parts: list[str] = []
    if head_lines:
        parts.extend(lines[i] for i in head_lines)

    head_last = head_lines[-1] if head_lines else -1
    tail_first = tail_lines[0] if tail_lines else len(lines)
    middle_total = max(tail_first - head_last - 1, 0)
    omitted_middle = max(middle_total - len(mid_errors), 0)

    if mid_errors:
        if omitted_middle > 0:
            parts.append(
                f"... [omitted {omitted_middle} lines; preserved {len(mid_errors)} diagnostic lines] ..."
            )
        parts.extend(lines[i] for i in mid_errors)
    elif omitted_middle > 0:
        parts.append(f"... [omitted {omitted_middle} lines] ...")

    if tail_lines:
        parts.extend(lines[i] for i in tail_lines)

    assembled = "\n".join(parts)
    if len(assembled) > max_chars:
        assembled = _char_head_tail(assembled, max_chars)

    return CompressedOutput(
        text=assembled,
        original_chars=original_chars,
        compressed_chars=len(assembled),
        saved_ratio=_saved_ratio(original_chars, len(assembled)),
        strategy="head_tail",
        preserved_error_lines=_count_critical_lines(assembled),
    )


def compress_tool_output(
    text: str,
    max_chars: int = _DEFAULT_MAX_CHARS,
) -> CompressedOutput:
    """Deterministically compress oversized tool output while preserving diagnostics.

    Args:
        text: Raw tool output string.
        max_chars: Maximum character budget for the compressed output.

    Returns:
        :class:`CompressedOutput` containing the compressed text and compression metrics.

    Raises:
        ValueError: If *max_chars* is not a positive integer.
    """
    if max_chars <= 0:
        raise ValueError("max_chars 必须为正整数。")
    original_chars = len(text)
    if original_chars <= max_chars:
        return CompressedOutput(
            text=text,
            original_chars=original_chars,
            compressed_chars=original_chars,
            saved_ratio=0.0,
            strategy="passthrough",
            preserved_error_lines=_count_critical_lines(text),
        )

    # 1. Structure-aware JSON compression (arrays of dicts & objects wrapping arrays/logs).
    json_compressed = _try_compress_json(text, max_chars)
    if json_compressed is not None:
        return json_compressed

    # 2. Repetitive log / table line folding (preserving critical lines byte-for-byte).
    lines = text.splitlines()
    working_text = text
    if len(lines) >= 3:
        folded_lines, omitted_lines, preserved_errors = _fold_repetitive_lines(lines)
        if omitted_lines > 0:
            folded_text = "\n".join(folded_lines)
            if len(folded_text) <= max_chars:
                return CompressedOutput(
                    text=folded_text,
                    original_chars=original_chars,
                    compressed_chars=len(folded_text),
                    saved_ratio=_saved_ratio(original_chars, len(folded_text)),
                    strategy="line_fold",
                    preserved_error_lines=preserved_errors,
                )
            working_text = folded_text

    # 3. Structured head+tail fallback preserving critical diagnostic lines.
    return _compress_head_tail(working_text, max_chars, original_chars=original_chars)


__all__ = [
    "CompressedOutput",
    "compress_tool_output",
    "is_critical_line",
]

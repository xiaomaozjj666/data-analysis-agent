"""Zero-dependency standalone chart HTML self-check gate.

Pure-stdlib static checks run on generated standalone chart HTML (Plotly / ECharts)
before or during delivery:

1. ``document``: rejects empty/truncated HTML and UTF-8 mojibake (``\\ufffd``).
2. ``offline_safety``: flags unapproved remote ``src`` / ``<link href>`` / CSS
   ``@import`` / ``url(...)`` and dangerous inline ``on*`` event handlers while
   ignoring inline ``<script>`` JS strings and SVG ``xmlns`` attributes.
3. ``accessibility``: verifies a non-empty ``<title>`` and an accessible chart
   container (``role="img"``, container ``aria-label``, ``<canvas>``, non-icon
   ``<svg>``, or standard Plotly/ECharts wrapper).
4. ``typography``: CJK-aware visual width budget (``1.0`` em Wide/Fullwidth,
   ``0.60`` em Latin/narrow) on extracted chart titles.
"""

from __future__ import annotations

import json
import re
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass
from html import unescape
from html.parser import HTMLParser
from typing import Literal
from urllib.parse import urlparse

Severity = Literal["error", "warning"]

#: Default visual title width budget in ``em`` (fits card/mobile viewports).
DEFAULT_TITLE_MAX_WIDTH_EM: float = 38.0

#: Skip scanning embedded JS library bundles (e.g. inlined plotly.js) for title JSON.
_MAX_SCRIPT_TITLE_SCAN_CHARS = 250_000

#: Canonical rule catalog grouped by audit category.
HTML_CHECK_RULE_GROUPS: dict[str, tuple[str, ...]] = {
    "document": (
        "doc-empty",
        "doc-truncated",
        "doc-mojibake",
    ),
    "offline_safety": (
        "offline-remote-src",
        "offline-remote-link",
        "offline-remote-css",
        "offline-inline-handler",
    ),
    "accessibility": (
        "a11y-missing-title",
        "a11y-missing-container",
    ),
    "typography": ("title-width-budget",),
}

HTML_CHECK_RULE_GROUP_COUNTS: dict[str, int] = {
    group: len(rules) for group, rules in HTML_CHECK_RULE_GROUPS.items()
}

HTML_CHECK_RULE_COUNT: int = sum(HTML_CHECK_RULE_GROUP_COUNTS.values())

_KNOWN_CONTAINER_TAGS = frozenset({"div", "figure", "section", "canvas", "svg"})
_A11Y_CONTAINER_TAGS = frozenset({"div", "figure", "section", "main", "article", "canvas", "svg"})
_KNOWN_CONTAINER_CLASSES = frozenset(
    {
        "plotly-graph-div",
        "chart-wrap",
        "echarts-chart",
        "echarts-container",
        "chart-container",
    }
)
_KNOWN_CONTAINER_IDS = frozenset({"chart", "echarts", "plotly-chart"})
_KNOWN_CONTAINER_ID_PREFIXES = ("chart-", "echarts-", "plotly-")

_EVENT_HANDLER_ATTR_RE = re.compile(r"^on[a-z]+$")
_CSS_IMPORT_RE = re.compile(
    r"@import\s+(?:url\(\s*)?['\"]?([^'\"\)\s;]+)",
    re.IGNORECASE,
)
_CSS_URL_RE = re.compile(
    r"url\(\s*['\"]?([^'\"\)\s]+)['\"]?\s*\)",
    re.IGNORECASE,
)
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_BR_SPLIT_RE = re.compile(r"<br\s*/?>|\r?\n", re.IGNORECASE)
_WHITESPACE_RE = re.compile(r"\s+")
_TITLE_KEY_RE = re.compile(r'"title"\s*:\s*')
_JSON_STRING_RE = re.compile(r'"((?:\\.|[^"\\])*)"')


@dataclass(frozen=True)
class HtmlCheckFinding:
    """Single actionable finding emitted by :func:`check_chart_html`."""

    rule_id: str
    severity: Severity
    message: str
    fix: str


def estimate_visual_width_em(text: str) -> float:
    """Estimate visual display width in ``em`` using East Asian width metrics.

    East Asian Wide (``W``) and Fullwidth (``F``) characters count as ``1.0`` em;
    Latin and other narrow characters count as ``0.60`` em.
    """
    width = 0.0
    for ch in text:
        if unicodedata.east_asian_width(ch) in ("W", "F"):
            width += 1.0
        else:
            width += 0.60
    return round(width, 2)


def _normalize_allowed_hosts(hosts: Sequence[str]) -> frozenset[str]:
    return frozenset(h.strip().lower().lstrip(".") for h in hosts if h and h.strip())


def _extract_remote_host(raw_url: str) -> str | None:
    """Return lowercased remote hostname if ``raw_url`` is http(s) or protocol-relative."""
    cleaned = raw_url.strip().strip("'\"")
    if not cleaned:
        return None
    lower = cleaned.lower()
    if lower.startswith(("http://", "https://")):
        parsed = urlparse(cleaned)
        return (parsed.hostname or "").lower() or None
    if cleaned.startswith("//"):
        parsed = urlparse("https:" + cleaned)
        return (parsed.hostname or "").lower() or None
    return None


def _is_allowed_host(host: str, allowed_hosts: frozenset[str]) -> bool:
    if not allowed_hosts:
        return False
    return host in allowed_hosts or any(host.endswith("." + allowed) for allowed in allowed_hosts)


def _is_known_chart_container(tag: str, attr_map: dict[str, str]) -> bool:
    if tag not in _KNOWN_CONTAINER_TAGS:
        return False
    classes = set((attr_map.get("class") or "").split())
    if classes & _KNOWN_CONTAINER_CLASSES:
        return True
    elem_id = (attr_map.get("id") or "").strip().lower()
    return elem_id in _KNOWN_CONTAINER_IDS or elem_id.startswith(_KNOWN_CONTAINER_ID_PREFIXES)


def _clean_title_line(raw: str) -> str:
    """Extract the primary visible line from a raw/HTML title string."""
    primary = _BR_SPLIT_RE.split(raw, maxsplit=1)[0]
    stripped = _HTML_TAG_RE.sub("", primary)
    return _WHITESPACE_RE.sub(" ", unescape(stripped)).strip()


def _extract_json_object_text_field(script: str, start: int) -> str | None:
    """Extract top-level ``"text": "..."`` from a JSON object starting at ``start``.

    Uses bounded brace-depth scanning so nested ``font``/``textStyle`` objects are
    skipped without regex backtracking.
    """
    n = len(script)
    idx = start
    while idx < n and script[idx].isspace():
        idx += 1
    if idx < n and script[idx] == "[":
        idx += 1
        while idx < n and script[idx].isspace():
            idx += 1
    if idx >= n or script[idx] != "{":
        return None

    limit = min(n, idx + 4096)
    depth = 0
    in_string = False
    escaped = False
    pos = idx
    while pos < limit:
        ch = script[pos]
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
            pos += 1
            continue
        if ch == '"':
            if depth == 1:
                str_match = _JSON_STRING_RE.match(script, pos)
                if str_match is not None:
                    key_raw = str_match.group(1)
                    after_key = str_match.end()
                    while after_key < limit and script[after_key].isspace():
                        after_key += 1
                    if key_raw == "text" and after_key < limit and script[after_key] == ":":
                        val_start = after_key + 1
                        while val_start < limit and script[val_start].isspace():
                            val_start += 1
                        val_match = _JSON_STRING_RE.match(script, val_start)
                        if val_match is not None:
                            try:
                                decoded = json.loads('"' + val_match.group(1) + '"')
                            except json.JSONDecodeError:
                                decoded = val_match.group(1)
                            return str(decoded) if isinstance(decoded, str) else None
                    pos = str_match.end()
                    continue
            in_string = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return None
        pos += 1
    return None


def _extract_script_titles(script: str) -> list[str]:
    """Extract Plotly / ECharts chart title strings from a ``<script>`` body."""
    if len(script) > _MAX_SCRIPT_TITLE_SCAN_CHARS:
        return []
    titles: list[str] = []
    for match in _TITLE_KEY_RE.finditer(script):
        extracted = _extract_json_object_text_field(script, match.end())
        if extracted:
            cleaned = _clean_title_line(extracted)
            if cleaned:
                titles.append(cleaned)
    return titles


class _ChartHtmlAuditParser(HTMLParser):
    """Stdlib HTMLParser that inspects real HTML tags while skipping JS strings."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self.seen_end_body = False
        self.seen_end_html = False
        self.has_nonempty_title = False
        self.has_chart_container = False

        self.titles: list[tuple[str, str]] = []
        self.style_blocks: list[str] = []
        self.inline_styles: list[str] = []
        self.script_blocks: list[str] = []
        self.remote_srcs: list[tuple[str, str, str]] = []
        self.remote_links: list[tuple[str, str]] = []
        self.inline_handlers: list[tuple[str, str]] = []

        self._in_title = False
        self._in_h1 = False
        self._in_style = False
        self._in_script = False
        self._button_depth = 0
        self._title_parts: list[str] = []
        self._h1_parts: list[str] = []
        self._style_parts: list[str] = []
        self._script_parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag_lower = tag.lower()
        attr_map: dict[str, str] = {}
        for name, value in attrs:
            if name is None:
                continue
            attr_map[name.lower()] = "" if value is None else value

        known_container = _is_known_chart_container(tag_lower, attr_map)

        if self._button_depth == 0:
            if known_container:
                self.has_chart_container = True
            elif (attr_map.get("role") or "").strip().lower() == "img":
                self.has_chart_container = True
            elif tag_lower in _A11Y_CONTAINER_TAGS and (attr_map.get("aria-label") or "").strip():
                self.has_chart_container = True
            elif tag_lower in {"canvas", "svg"}:
                self.has_chart_container = True

        src_val = attr_map.get("src")
        if src_val:
            host = _extract_remote_host(src_val)
            if host is not None:
                self.remote_srcs.append((tag_lower, src_val.strip(), host))

        if tag_lower == "link":
            href_val = attr_map.get("href")
            if href_val:
                host = _extract_remote_host(href_val)
                if host is not None:
                    self.remote_links.append((href_val.strip(), host))

        style_val = attr_map.get("style")
        if style_val and style_val.strip():
            self.inline_styles.append(style_val)

        for name, _ in attrs:
            if not name:
                continue
            attr_lower = name.lower()
            if _EVENT_HANDLER_ATTR_RE.match(attr_lower) and (
                not known_container or attr_lower == "onerror"
            ):
                self.inline_handlers.append((tag_lower, attr_lower))

        if tag_lower == "button":
            self._button_depth += 1
        elif tag_lower == "title":
            self._in_title = True
            self._title_parts = []
        elif tag_lower == "h1":
            self._in_h1 = True
            self._h1_parts = []
        elif tag_lower == "style":
            self._in_style = True
            self._style_parts = []
        elif tag_lower == "script":
            self._in_script = True
            self._script_parts = []

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self._title_parts.append(data)
        if self._in_h1:
            self._h1_parts.append(data)
        if self._in_style:
            self._style_parts.append(data)
        if self._in_script:
            self._script_parts.append(data)

    def handle_entityref(self, name: str) -> None:
        self.handle_data(f"&{name};")

    def handle_charref(self, name: str) -> None:
        self.handle_data(f"&#{name};")

    def handle_endtag(self, tag: str) -> None:
        tag_lower = tag.lower()
        if tag_lower == "body":
            self.seen_end_body = True
        elif tag_lower == "html":
            self.seen_end_html = True
        elif tag_lower == "button" and self._button_depth > 0:
            self._button_depth -= 1
        elif tag_lower == "title" and self._in_title:
            self._in_title = False
            title_text = _clean_title_line("".join(self._title_parts))
            if title_text:
                self.has_nonempty_title = True
                self.titles.append(("<title>", title_text))
        elif tag_lower == "h1" and self._in_h1:
            self._in_h1 = False
            h1_text = _clean_title_line("".join(self._h1_parts))
            if h1_text:
                self.titles.append(("<h1>", h1_text))
        elif tag_lower == "style" and self._in_style:
            self._in_style = False
            self.style_blocks.append("".join(self._style_parts))
        elif tag_lower == "script" and self._in_script:
            self._in_script = False
            self.script_blocks.append("".join(self._script_parts))


def _scan_css_remote_refs(
    css_sources: Sequence[str],
    allowed_hosts: frozenset[str],
) -> list[tuple[str, str]]:
    """Return deduplicated ``(url, host)`` pairs for disallowed remote CSS references."""
    seen: set[tuple[str, str]] = set()
    hits: list[tuple[str, str]] = []
    for css_text in css_sources:
        for pattern in (_CSS_IMPORT_RE, _CSS_URL_RE):
            for match in pattern.finditer(css_text):
                raw_url = match.group(1).strip()
                host = _extract_remote_host(raw_url)
                if host is None or _is_allowed_host(host, allowed_hosts):
                    continue
                key = (raw_url, host)
                if key not in seen:
                    seen.add(key)
                    hits.append(key)
    return hits


def check_chart_html(
    html: str,
    *,
    allow_external_hosts: tuple[str, ...] = (),
    title_max_width_em: float = DEFAULT_TITLE_MAX_WIDTH_EM,
) -> list[HtmlCheckFinding]:
    """Run all zero-dependency standalone chart HTML self-check rules.

    Parameters
    ----------
    html:
        Standalone HTML text produced by Plotly or ECharts renderers.
    allow_external_hosts:
        Optional hostnames permitted for remote ``src`` / ``<link href>`` / CSS
        references (e.g. ``("cdn.jsdelivr.net",)``). Defaults to strict offline
        mode (empty tuple).
    title_max_width_em:
        Maximum visual width in ``em`` before emitting a ``title-width-budget``
        warning (default ``38.0`` em).
    """
    if not isinstance(html, str) or not html.strip():
        return [
            HtmlCheckFinding(
                rule_id="doc-empty",
                severity="error",
                message="Chart HTML document is empty or whitespace-only.",
                fix=(
                    "Fix: ensure the chart renderer writes a complete UTF-8 HTML document "
                    "with <!doctype html>, <head>, and <body> before saving."
                ),
            )
        ]

    findings: list[HtmlCheckFinding] = []
    allowed_hosts = _normalize_allowed_hosts(allow_external_hosts)

    parser = _ChartHtmlAuditParser()
    parser.feed(html)
    parser.close()

    # 1) Document encoding (mojibake / replacement character).
    # Exclude oversized inlined JS library bundles (e.g. minified plotly.min.js
    # legitimately contains a U+FFFD regex literal `/\ufffd/g` in its own source).
    bundle_mojibake = sum(
        script.count("\ufffd")
        for script in parser.script_blocks
        if len(script) > _MAX_SCRIPT_TITLE_SCAN_CHARS
    )
    mojibake_count = max(0, html.count("\ufffd") - bundle_mojibake)
    if mojibake_count > 0:
        findings.append(
            HtmlCheckFinding(
                rule_id="doc-mojibake",
                severity="error",
                message=(
                    f"Chart HTML contains {mojibake_count} Unicode replacement character(s) "
                    "(\\ufffd), indicating encoding corruption or mojibake."
                ),
                fix=(
                    "Fix: read and write all chart HTML/JSON inputs explicitly with "
                    "encoding='utf-8' instead of platform locale defaults."
                ),
            )
        )

    # 2) Document completeness (closing </body> and </html>).
    missing_closers: list[str] = []
    if not parser.seen_end_body:
        missing_closers.append("</body>")
    if not parser.seen_end_html:
        missing_closers.append("</html>")
    if missing_closers:
        findings.append(
            HtmlCheckFinding(
                rule_id="doc-truncated",
                severity="error",
                message=(
                    "Chart HTML appears truncated: missing closing tag(s) "
                    f"{', '.join(missing_closers)}."
                ),
                fix=(
                    "Fix: render the full HTML document and persist via atomic temp-file "
                    "replacement so both </body> and </html> are written completely."
                ),
            )
        )

    # 3) Single-file offline safety: remote src, remote <link>, remote CSS, inline handlers.
    seen_srcs: set[tuple[str, str]] = set()
    for tag, url, host in parser.remote_srcs:
        if _is_allowed_host(host, allowed_hosts):
            continue
        key = (tag, url)
        if key in seen_srcs:
            continue
        seen_srcs.add(key)
        findings.append(
            HtmlCheckFinding(
                rule_id="offline-remote-src",
                severity="error",
                message=f"Disallowed remote asset in <{tag} src='{url}'> (host '{host}').",
                fix=(
                    f"Fix: bundle or inline the <{tag}> asset locally via a relative path, "
                    f"or explicitly allow host '{host}' via allow_external_hosts."
                ),
            )
        )

    seen_links: set[str] = set()
    for url, host in parser.remote_links:
        if _is_allowed_host(host, allowed_hosts) or url in seen_links:
            continue
        seen_links.add(url)
        findings.append(
            HtmlCheckFinding(
                rule_id="offline-remote-link",
                severity="error",
                message=f"Disallowed remote stylesheet/resource in <link href='{url}'> (host '{host}').",
                fix=(
                    "Fix: inline the stylesheet inside <style> for offline single-file "
                    f"portability, or explicitly allow host '{host}' via allow_external_hosts."
                ),
            )
        )

    for url, host in _scan_css_remote_refs(
        [*parser.style_blocks, *parser.inline_styles], allowed_hosts
    ):
        findings.append(
            HtmlCheckFinding(
                rule_id="offline-remote-css",
                severity="error",
                message=f"Disallowed remote CSS reference '{url}' (host '{host}').",
                fix=(
                    "Fix: remove external CSS @import/url() references or embed assets as "
                    f"data URIs, or explicitly allow host '{host}' via allow_external_hosts."
                ),
            )
        )

    seen_handlers: set[tuple[str, str]] = set()
    for tag, attr in parser.inline_handlers:
        key = (tag, attr)
        if key in seen_handlers:
            continue
        seen_handlers.add(key)
        findings.append(
            HtmlCheckFinding(
                rule_id="offline-inline-handler",
                severity="error",
                message=f"Unapproved inline event handler '{attr}=' found on <{tag}>.",
                fix=(
                    f"Fix: remove the inline '{attr}=' attribute from <{tag}> and attach "
                    "event listeners programmatically inside a trusted <script> block."
                ),
            )
        )

    # 4) Accessibility metadata.
    if not parser.has_nonempty_title:
        findings.append(
            HtmlCheckFinding(
                rule_id="a11y-missing-title",
                severity="warning",
                message="Chart HTML is missing a non-empty <title> element.",
                fix=(
                    "Fix: add a concise, human-readable <title>...</title> in <head> "
                    "describing the chart."
                ),
            )
        )

    if not parser.has_chart_container:
        findings.append(
            HtmlCheckFinding(
                rule_id="a11y-missing-container",
                severity="warning",
                message=(
                    "Chart HTML has no recognizable accessible chart container "
                    "(role='img', container aria-label, <canvas>/<svg>, or Plotly/ECharts wrapper)."
                ),
                fix=(
                    "Fix: render the chart inside a container with role='img' and a "
                    "descriptive aria-label (or a standard Plotly/ECharts wrapper)."
                ),
            )
        )

    # 5) CJK-aware title visual width budget.
    extracted_titles: list[tuple[str, str]] = list(parser.titles)
    for script in parser.script_blocks:
        for script_title in _extract_script_titles(script):
            extracted_titles.append(("chart-option", script_title))

    seen_title_texts: set[str] = set()
    for source, text in extracted_titles:
        if text in seen_title_texts:
            continue
        seen_title_texts.add(text)
        width_em = estimate_visual_width_em(text)
        if width_em > title_max_width_em:
            max_cjk = int(title_max_width_em)
            max_latin = int(title_max_width_em / 0.60)
            preview = text if len(text) <= 44 else text[:41] + "..."
            findings.append(
                HtmlCheckFinding(
                    rule_id="title-width-budget",
                    severity="warning",
                    message=(
                        f"Chart title from {source} ('{preview}') measures {width_em:.2f}em, "
                        f"exceeding the {title_max_width_em:.1f}em single-line budget."
                    ),
                    fix=(
                        f"Fix: shorten the chart title to <= {title_max_width_em:.0f}em "
                        f"(roughly <= {max_cjk} CJK chars or <= {max_latin} Latin chars) "
                        "and move secondary context into a subtitle or interpretation note."
                    ),
                )
            )

    return findings


def should_block_chart(
    findings: Sequence[HtmlCheckFinding],
    *,
    strict_errors: bool = True,
    strict_all: bool = False,
) -> bool:
    """Return True if chart HTML findings should block delivery under the given policy."""
    if not findings:
        return False
    if strict_all:
        return True
    if strict_errors:
        return any(item.severity == "error" for item in findings)
    return False


__all__ = [
    "DEFAULT_TITLE_MAX_WIDTH_EM",
    "HTML_CHECK_RULE_COUNT",
    "HTML_CHECK_RULE_GROUPS",
    "HTML_CHECK_RULE_GROUP_COUNTS",
    "HtmlCheckFinding",
    "check_chart_html",
    "estimate_visual_width_em",
    "should_block_chart",
]

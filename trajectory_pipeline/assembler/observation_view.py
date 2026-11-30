"""训练态观察渲染：完整原文或 LLM 去噪结果。

P1 是取证态原文。训练视图只有两种合法形态：

- ``full``（默认）：原样保留 P1 正文、元素和链接，不做规则裁剪；
- ``semantic``：按精炼旁挂中 LLM 的选择逐字重建，只允许删除噪声、重复和冗余。

语义优化不可用时整条回退 ``full``，不得回退规则裁剪。本层永远不产生
``truncated.view=True``；``truncated.source`` 只透传上游采集是否截断。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping, Sequence

from trajectory_pipeline.assembler.schema import BODY_KEY, LEGACY_BODY_KEY
from trajectory_pipeline.common import body_lines, refine_sidecar, view_candidates
from trajectory_pipeline.common.body_lines import (
    NAV_LINE_WORDS,
    NOISE_LINE_RE,
    TASK_KEYWORD_RE,
)
from trajectory_pipeline.common.elements import (
    ELEMENT_VOCAB_HTML_TAG,
    element_keys,
    element_name,
    element_role,
    vocabulary_of_archive_elements,
)

VIEW_MODE_FULL = "full"
VIEW_MODE_SEMANTIC = "semantic"


@dataclass(frozen=True, slots=True)
class ViewLimits:
    """保留既有字段形状；新视图不再记录本层硬裁剪。"""

    body_chars: int | None = None
    elements: int | None = None
    links: int | None = None
    body_lines_dropped: int | None = None
    elements_dropped: int | None = None
    links_dropped: int | None = None

    def to_json(self) -> dict[str, Any]:
        return {
            "body_chars": self.body_chars,
            "elements": self.elements,
            "links": self.links,
            "body_lines_dropped": self.body_lines_dropped,
            "elements_dropped": self.elements_dropped,
            "links_dropped": self.links_dropped,
            "cropped": bool(self.body_chars or self.elements or self.links),
        }


def _pick_body(obs: Mapping[str, Any]) -> tuple[str, str]:
    body = obs.get(BODY_KEY)
    if isinstance(body, str) and body:
        return body, BODY_KEY
    legacy = obs.get(LEGACY_BODY_KEY)
    if isinstance(legacy, str) and legacy:
        return legacy, "body_preview_only"
    return "", "missing"


@dataclass(frozen=True, slots=True)
class _RefinedEntry:
    kept: tuple[str, ...] = ()
    elements: tuple[tuple[str, str], ...] = ()
    links: tuple[tuple[str, str], ...] = ()
    source: str = ""
    protocol: str = ""


def _pairs_of(items: Any, k1: str, k2: str) -> tuple[tuple[str, str], ...]:
    out: list[tuple[str, str]] = []
    for item in items or ():
        if not isinstance(item, Mapping):
            continue
        second = str(item.get(k2) or "")
        if not second:
            continue
        out.append((str(item.get(k1) or ""), second))
    return tuple(out)


def _refined_entry(
    refined: Mapping[str, Any] | None,
    key: str,
) -> _RefinedEntry | None:
    if not refined or not key:
        return None
    value = refined.get(key)
    if isinstance(value, Mapping):
        return _RefinedEntry(
            kept=tuple(str(x) for x in (value.get("kept") or ())),
            elements=_pairs_of(value.get("elements"), "role", "name"),
            links=_pairs_of(value.get("links"), "text", "href"),
            source=str(value.get("source") or ""),
            protocol=str(value.get("protocol") or ""),
        )
    if isinstance(value, (list, tuple)):
        return _RefinedEntry(kept=tuple(str(x) for x in value), source="llm")
    return None


def _rebuild_semantic_body(
    raw_body: str,
    picked: Sequence[str],
    *,
    keep: Sequence[str],
) -> tuple[str, int, int] | None:
    """按 LLM 选择逐字重建正文；任何不匹配都返回 None。"""
    positions: dict[str, int] = {}
    for i, raw in enumerate((raw_body or "").splitlines()):
        if raw.strip() and raw not in positions:
            positions[raw] = i
    ordered: list[str] = []
    seen: set[str] = set()
    for line in picked:
        line = str(line)
        if not line.strip() or line in seen:
            continue
        if line not in positions:
            return None
        seen.add(line)
        ordered.append(line)
    candidates = body_lines.candidate_lines_with_noise(raw_body)
    if not ordered:
        if candidates:
            return None
        return "", 0, 0
    for line, _noise in candidates:
        if line in seen:
            continue
        if any(target and target in line for target in keep):
            seen.add(line)
            ordered.append(line)
    ordered.sort(key=lambda line: positions[line])
    return "\n".join(ordered), len(ordered), max(len(candidates) - len(ordered), 0)


def _semantic_elements(
    cands: Sequence[view_candidates.ElementCandidate],
    *,
    total: int,
    keep: Sequence[str],
    picked: Sequence[tuple[str, str]],
) -> tuple[list[Mapping[str, Any]], int] | None:
    known = {(c.role, c.name) for c in cands}
    wanted = {(str(r), str(n)) for r, n in picked}
    if wanted and not wanted <= known:
        return None
    wanted |= {
        (c.role, c.name) for c in cands
        if view_candidates.element_matches_keep(c.name, keep)
    }
    selected: list[Mapping[str, Any]] = []
    emitted: set[tuple[str, str]] = set()
    for cand in cands:
        key = (cand.role, cand.name)
        if key in wanted and key not in emitted:
            selected.append(cand.element)
            emitted.add(key)
    return selected, max(total - len(selected), 0)


def _semantic_links(
    cands: Sequence[view_candidates.LinkCandidate],
    *,
    total: int,
    keep: Sequence[str],
    picked: Sequence[tuple[str, str]],
) -> tuple[list[Mapping[str, Any]], int] | None:
    known = {(c.text, c.href) for c in cands}
    wanted = {(str(t), str(h)) for t, h in picked}
    if wanted and not wanted <= known:
        return None
    wanted |= {
        (c.text, c.href) for c in cands
        if view_candidates.link_matches_keep(c.href, keep)
    }
    selected: list[Mapping[str, Any]] = []
    emitted: set[tuple[str, str]] = set()
    for cand in cands:
        key = (cand.text, cand.href)
        if key in wanted and key not in emitted:
            selected.append(cand.link)
            emitted.add(key)
    return selected, max(total - len(selected), 0)


def _empty_view(mode: str = VIEW_MODE_FULL) -> dict[str, Any]:
    return {
        "url": "", "page_title": "", "body_text": "",
        "body_source": "missing", "body_chars": 0,
        "body_refined": False, "body_refined_lines": 0,
        "body_refined_dropped": 0,
        "elements_refined": False, "elements_refined_count": 0,
        "links_refined": False, "links_refined_count": 0,
        "view_mode": mode,
        "semantic_fallback": False,
        "truncated": {"source": False, "view": False},
        "degraded": ["observation_missing"],
        "interactive_elements": [], "links": [],
        "video_tag_count": 0, "iframe_count": 0,
        "action_error": "",
        "read": "",
        "limits": ViewLimits().to_json(),
    }


@dataclass(frozen=True, slots=True)
class _SemanticParts:
    body: str = ""
    body_lines: int = 0
    body_dropped: int = 0
    body_refined: bool = False
    elements: tuple[Mapping[str, Any], ...] = ()
    elements_dropped: int = 0
    links: tuple[Mapping[str, Any], ...] = ()
    links_dropped: int = 0


def _render_semantic(
    *,
    raw_body: str,
    has_body: bool,
    has_elements: bool,
    has_links: bool,
    elem_cands: Sequence[view_candidates.ElementCandidate],
    link_cands: Sequence[view_candidates.LinkCandidate],
    elements_total: int,
    links_total: int,
    entry: _RefinedEntry | None,
    keep: Sequence[str],
) -> _SemanticParts | None:
    if entry is None or entry.source != "llm":
        return None
    if entry.protocol != refine_sidecar.ENTRY_PROTOCOL:
        return None

    body = ""
    body_lines = 0
    body_dropped = 0
    body_refined = False
    if has_body:
        rebuilt = _rebuild_semantic_body(
            raw_body, entry.kept, keep=keep,
        )
        if rebuilt is None:
            return None
        body, body_lines, body_dropped = rebuilt
        body_refined = bool(body_lines)

    picked_elements: tuple[Mapping[str, Any], ...] = ()
    elements_dropped = 0
    if has_elements:
        got = _semantic_elements(
            elem_cands, total=elements_total, keep=keep, picked=entry.elements,
        )
        if got is None:
            return None
        picked_elements, elements_dropped = got

    picked_links: tuple[Mapping[str, Any], ...] = ()
    links_dropped = 0
    if has_links:
        got = _semantic_links(
            link_cands, total=links_total, keep=keep, picked=entry.links,
        )
        if got is None:
            return None
        picked_links, links_dropped = got

    return _SemanticParts(
        body=body,
        body_lines=body_lines,
        body_dropped=body_dropped,
        body_refined=body_refined,
        elements=picked_elements,
        elements_dropped=elements_dropped,
        links=picked_links,
        links_dropped=links_dropped,
    )


def render(
    obs: Mapping[str, Any] | None,
    *,
    focus: Sequence[str] = (),
    keep: Sequence[str] = (),
    action_error: str = "",
    refined: Mapping[str, Any] | None = None,
    mode: str = VIEW_MODE_FULL,
) -> dict[str, Any]:
    """渲染一条训练态观察；语义失败回退完整原文。"""
    if mode not in (VIEW_MODE_FULL, VIEW_MODE_SEMANTIC):
        raise ValueError(f"认不出的渲染模式 {mode!r}")
    if not obs:
        out = _empty_view(mode)
        out["action_error"] = str(action_error or "")
        return out

    read = str(obs.get("read") or "")
    has_body, has_elements, has_links = view_candidates.read_blocks(read)
    raw_body, body_source = _pick_body(obs)
    elements_all = list(obs.get("interactive_elements") or ())
    links_all = list(obs.get("links") or ())
    elements = elements_all if has_elements else []
    links = links_all if has_links else []
    vocabulary = vocabulary_of_archive_elements(elements_all)
    kind_key, text_key = element_keys(vocabulary)

    body_refined = False
    body_refined_lines = 0
    body_refined_dropped = 0
    elements_refined = False
    elements_refined_count = 0
    links_refined = False
    links_refined_count = 0
    semantic_fallback = False
    semantic: _SemanticParts | None = None

    if mode == VIEW_MODE_SEMANTIC:
        elem_cands = view_candidates.element_candidates(
            elements,
            vocabulary=vocabulary,
            filter_noise=False,
            deduplicate=False,
            drop_short=False,
        )
        link_cands = view_candidates.link_candidates(
            links, filter_noise=False, deduplicate=False,
        )
        entry = _refined_entry(
            refined,
            refine_sidecar.selection_key(
                raw_body,
                elements=[(c.role, c.name) for c in elem_cands],
                links=[(c.text, c.href) for c in link_cands],
            ),
        )
        semantic = _render_semantic(
            raw_body=raw_body,
            has_body=has_body,
            has_elements=has_elements,
            has_links=has_links,
            elem_cands=elem_cands,
            link_cands=link_cands,
            elements_total=len(elements),
            links_total=len(links),
            entry=entry,
            keep=keep,
        )
        semantic_fallback = semantic is None

    if semantic is not None:
        body = semantic.body
        body_refined = semantic.body_refined
        body_refined_lines = semantic.body_lines
        body_refined_dropped = semantic.body_dropped
        selected_elements = list(semantic.elements)
        elements_refined = True
        elements_refined_count = len(selected_elements)
        selected_links = list(semantic.links)
        links_refined = True
        links_refined_count = len(selected_links)
        limits = ViewLimits(
            elements_dropped=semantic.elements_dropped or None,
            links_dropped=semantic.links_dropped or None,
        )
        view_mode = VIEW_MODE_SEMANTIC
    else:
        body = raw_body if has_body else ""
        selected_elements = elements
        selected_links = links
        limits = ViewLimits()
        view_mode = VIEW_MODE_FULL

    return {
        "url": str(obs.get("url") or ""),
        "page_title": str(obs.get("page_title") or ""),
        "body_text": body,
        "body_source": body_source,
        "body_chars": len(body),
        "body_refined": body_refined,
        "body_refined_lines": body_refined_lines,
        "body_refined_dropped": body_refined_dropped,
        "elements_refined": elements_refined,
        "elements_refined_count": elements_refined_count,
        "links_refined": links_refined,
        "links_refined_count": links_refined_count,
        "view_mode": view_mode,
        "semantic_fallback": semantic_fallback,
        "truncated": {
            "source": bool(obs.get("truncated")),
            "view": False,
        },
        "degraded": list(obs.get("degraded") or ()),
        "interactive_elements": [
            {kind_key: element_role(e), text_key: element_name(e)}
            for e in selected_elements
        ],
        "links": [
            {"text": str(l.get("text") or ""), "href": str(l.get("href") or "")}
            for l in selected_links
        ],
        "video_tag_count": int(obs.get("video_tag_count") or 0),
        "iframe_count": int(obs.get("iframe_count") or 0),
        "action_error": str(action_error or ""),
        "read": read,
        "limits": limits.to_json(),
    }


def element_line(element: Any, vocabulary: str | None = None) -> str:
    if vocabulary is None:
        vocabulary = vocabulary_of_archive_elements([element])
    head = (
        f"<{element_role(element)}>"
        if vocabulary == ELEMENT_VOCAB_HTML_TAG
        else f"[{element_role(element)}]"
    )
    return f"  - {head} {element_name(element)}".rstrip()


def render_all(
    observations: Sequence[Mapping[str, Any]],
    *,
    focuses: Sequence[Sequence[str]] | None = None,
    keeps: Sequence[Sequence[str]] | None = None,
    action_errors: Sequence[str] | None = None,
    refined: Mapping[str, Any] | None = None,
    mode: str = VIEW_MODE_FULL,
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for i, obs in enumerate(observations):
        out.append(render(
            obs,
            focus=focuses[i] if focuses and i < len(focuses) else (),
            keep=keeps[i] if keeps and i < len(keeps) else (),
            action_error=(action_errors[i]
                          if action_errors and i < len(action_errors) else ""),
            refined=refined,
            mode=mode,
        ))
    return out


__all__ = [
    "NAV_LINE_WORDS",
    "NOISE_LINE_RE",
    "TASK_KEYWORD_RE",
    "VIEW_MODE_FULL",
    "VIEW_MODE_SEMANTIC",
    "ViewLimits",
    "element_line",
    "render",
    "render_all",
]

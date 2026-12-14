"""trajectory_eval CLI：输入映射、退出码契约、落盘。"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from trajectory_pipeline.evaluation.trajectory_eval import inputs
from trajectory_pipeline.evaluation.trajectory_eval import report as rpt
from trajectory_pipeline.evaluation.trajectory_eval.cli import main

_OBS = {
    "page_title": "琅琊榜 全集",
    "url": "https://v.a.com/v/1",
    "body_text": "琅琊榜 全集\n第 1 集",
    "interactive_elements": [],
    "links": [{"text": "第 1 集", "href": "https://v.a.com/v/1"}],
    "video_tag_count": 0,
    "iframe_count": 0,
    "degraded": [],
    "truncated": {"source": False, "view": False},
}

_TOOLS = [{
    "type": "function",
    "function": {
        "name": "goto",
        "description": "打开 URL",
        "parameters": {"type": "object", "properties": {}},
    },
}]


def _messages() -> list[dict]:
    return [
        {"role": "system", "content": "SYSTEM_PROMPT_MARKER_ABC"},
        {"role": "user", "content": "找琅琊榜"},
        {
            "role": "assistant",
            "content": "先打开页面看看",
            "tool_calls": [{
                "id": "call_0",
                "type": "function",
                "function": {
                    "name": "goto",
                    "arguments": json.dumps(
                        {"url": "https://v.a.com/v/1"}, ensure_ascii=False),
                },
            }],
        },
        {
            "role": "tool",
            "tool_call_id": "call_0",
            "content": json.dumps(_OBS, ensure_ascii=False),
        },
        {"role": "assistant", "content": "找到了，可以看。"},
    ]


def _record(trajectory_id: str = "T001__run1") -> dict:
    return {
        "schema_version": 1,
        "trajectory_id": trajectory_id,
        "task_id": "T001",
        "title": "琅琊榜",
        "created_at": "2026-12-01T00:00:00+08:00",
        "driver": "camofox",
        "tool_surface": "",
        "messages": _messages(),
        "tools": _TOOLS,
        "meta": {},
    }


def _write_views(
    root: Path,
    sample_id: str = "T001__run1",
    *,
    with_meta: bool = True,
    messages_view: list | None = None,
) -> Path:
    views = root / "views"
    views.mkdir(parents=True, exist_ok=True)
    view = {"sample_id": sample_id, "messages": _messages(), "tools": _TOOLS}
    (views / f"{sample_id}_openai.json").write_text(
        json.dumps(view, ensure_ascii=False), encoding="utf-8")
    if with_meta:
        meta = {
            "task_id": "T001",
            "title": "琅琊榜",
            "tool_surface": "camofox-1",
            "source_archive": f"{sample_id}.json",
        }
        (views / f"{sample_id}_meta.json").write_text(
            json.dumps(meta, ensure_ascii=False), encoding="utf-8")
    (views / f"{sample_id}_messages.json").write_text(
        json.dumps(messages_view if messages_view is not None else [],
                   ensure_ascii=False),
        encoding="utf-8",
    )
    return views


def test_help_covers_all_modes(capsys):
    with pytest.raises(SystemExit) as exc:
        main(["--help"])
    assert exc.value.code == 0
    out = capsys.readouterr().out
    for flag in ("--views", "--batch", "--record", "--records", "--no-llm"):
        assert flag in out


def test_views模式落盘并退0(tmp_path, capsys):
    views = _write_views(tmp_path)
    out = tmp_path / "report.json"
    code = main([
        "--views", str(views), "--no-llm", "--no-verify-views",
        "--out", str(out), "--per-sample",
    ])
    assert code == 0
    payload = json.loads(out.read_text(encoding="utf-8"))
    assert payload["release_decision"]["decision"] == rpt.DECISION_INSUFFICIENT
    assert payload["scorer_fingerprint"].endswith("llm:absent")
    assert len(payload["trajectories"]) == 1
    assert payload["trajectories"][0]["status"] == "partial"
    sidecar = json.loads(
        out.with_suffix(".inputs.json").read_text(encoding="utf-8"))
    assert sidecar["mode"] == "views"
    assert sidecar["llm"] == "absent"
    printed = capsys.readouterr().out
    assert "decision=insufficient" in printed
    assert "T001__run1 partial" in printed


def test_视图投影不一致退2且不落盘(tmp_path):
    views = _write_views(tmp_path)  # 默认 messages 视图是 []，必不一致
    out = tmp_path / "report.json"
    code = main(["--views", str(views), "--no-llm", "--out", str(out)])
    assert code == 2
    assert not out.exists()


def test_空视图目录退2(tmp_path):
    views = tmp_path / "views"
    views.mkdir()
    out = tmp_path / "report.json"
    assert main(["--views", str(views), "--no-llm", "--out", str(out)]) == 2
    assert not out.exists()


def test_整目录缺meta退2(tmp_path):
    views = _write_views(tmp_path, with_meta=False)
    out = tmp_path / "report.json"
    assert main([
        "--views", str(views), "--no-llm", "--no-verify-views",
        "--out", str(out),
    ]) == 2
    assert not out.exists()


def test_单条缺meta落invalid并退1(tmp_path):
    root = tmp_path
    views = _write_views(root)
    # 第二份视图没有 meta：该行必须 invalid，但整批照常出报表
    view = {"sample_id": "T002__run1", "messages": _messages(), "tools": _TOOLS}
    (views / "T002__run1_openai.json").write_text(
        json.dumps(view, ensure_ascii=False), encoding="utf-8")
    out = tmp_path / "report.json"
    code = main([
        "--views", str(views), "--no-llm", "--no-verify-views",
        "--out", str(out),
    ])
    assert code == 1
    payload = json.loads(out.read_text(encoding="utf-8"))
    rows = {r["trajectory_id"]: r for r in payload["trajectories"]}
    assert rows["T002__run1"]["status"] == "invalid"
    assert payload["release_decision"]["decision"] == rpt.DECISION_PAUSE


def test_record模式退0(tmp_path):
    path = tmp_path / "one.json"
    path.write_text(json.dumps(_record(), ensure_ascii=False), encoding="utf-8")
    out = tmp_path / "report.json"
    assert main([
        "--record", str(path), "--no-llm", "--out", str(out)]) == 0
    assert out.exists()


def test_records坏行退2(tmp_path):
    path = tmp_path / "many.jsonl"
    path.write_text("{不是对象}\n", encoding="utf-8")
    out = tmp_path / "report.json"
    assert main([
        "--records", str(path), "--no-llm", "--out", str(out)]) == 2
    assert not out.exists()


def test_重复trajectory_id退2(tmp_path):
    path = tmp_path / "many.jsonl"
    lines = [json.dumps(_record(), ensure_ascii=False) for _ in range(2)]
    path.write_text("\n".join(lines), encoding="utf-8")
    out = tmp_path / "report.json"
    assert main([
        "--records", str(path), "--no-llm", "--out", str(out)]) == 2
    assert not out.exists()


def test_llm未配置且未加no_llm退2(tmp_path, monkeypatch):
    for key in [k for k in os.environ if k.startswith("TRAJECTORY_LLM")]:
        monkeypatch.delenv(key, raising=False)
    views = _write_views(tmp_path)
    out = tmp_path / "report.json"
    assert main([
        "--views", str(views), "--no-verify-views", "--out", str(out)]) == 2
    assert not out.exists()


def test_fail_on_insufficient退1(tmp_path):
    views = _write_views(tmp_path)
    out = tmp_path / "report.json"
    code = main([
        "--views", str(views), "--no-llm", "--no-verify-views",
        "--out", str(out), "--fail-on-insufficient",
    ])
    assert code == 1
    assert out.exists()


def test_limit只评前N条(tmp_path):
    root = tmp_path
    views = _write_views(root, "T001__run1")
    for sid in ("T002__run2", "T003__run3"):
        view = {"sample_id": sid, "messages": _messages(), "tools": _TOOLS}
        (views / f"{sid}_openai.json").write_text(
            json.dumps(view, ensure_ascii=False), encoding="utf-8")
        (views / f"{sid}_meta.json").write_text(json.dumps(
            {"task_id": sid.split("__")[0], "title": "琅琊榜",
             "tool_surface": "camofox-1"}, ensure_ascii=False),
            encoding="utf-8")
    out = tmp_path / "report.json"
    assert main([
        "--views", str(views), "--no-llm", "--no-verify-views",
        "--limit", "2", "--out", str(out)]) == 0
    payload = json.loads(out.read_text(encoding="utf-8"))
    assert len(payload["trajectories"]) == 2


def test_报表不落原文(tmp_path, capsys):
    views = _write_views(tmp_path)
    out = tmp_path / "report.json"
    main([
        "--views", str(views), "--no-llm", "--no-verify-views",
        "--out", str(out),
    ])
    text = out.read_text(encoding="utf-8")
    assert "SYSTEM_PROMPT_MARKER_ABC" not in text
    assert "SYSTEM_PROMPT_MARKER_ABC" not in capsys.readouterr().out
    sidecar = out.with_suffix(".inputs.json").read_text(encoding="utf-8")
    assert "messages" not in sidecar


def test_archives补齐driver与run_config(tmp_path):
    views = _write_views(tmp_path)
    archive = tmp_path / "T001__run1.json"
    archive.write_text(json.dumps({
        "task_id": "T001",
        "title": "琅琊榜",
        "created_at": "2026-12-02T00:00:00+08:00",
        "driver": "camofox",
        "run_config": {"max_candidates": 10},
        "candidates": ["https://v.a.com/v/1"],
    }, ensure_ascii=False), encoding="utf-8")

    loaded = inputs.load_views(
        views, tmp_path, verify=False)
    record = loaded.records[0]
    assert record["driver"] == "camofox"
    assert record["created_at"] == "2026-12-02T00:00:00+08:00"
    assert record["meta"]["run_config"] == {"max_candidates": 10}
    assert record["meta"]["candidates"] == ["https://v.a.com/v/1"]


def test_archives不能配records(tmp_path):
    path = tmp_path / "many.jsonl"
    path.write_text(json.dumps(_record(), ensure_ascii=False), encoding="utf-8")
    out = tmp_path / "report.json"
    assert main([
        "--records", str(path), "--archives", str(tmp_path),
        "--no-llm", "--out", str(out)]) == 2


def test_金标不可用退2(tmp_path):
    views = _write_views(tmp_path)
    gold = tmp_path / "gold.json"
    gold.write_text(json.dumps({
        "schema_version": 1, "gold_version": "2026-12-01",
        "split": "calibration", "gold_basis": "historical",
        "gold_freshness_hours": None, "rows": ["不是对象"],
    }, ensure_ascii=False), encoding="utf-8")
    out = tmp_path / "report.json"
    assert main([
        "--views", str(views), "--no-llm", "--no-verify-views",
        "--gold", str(gold), "--out", str(out)]) == 2
    assert not out.exists()

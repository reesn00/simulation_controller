"""首轮 user 里的「任务提供的候选网址」（P3 与 T 共用一份模板）。

盯三件事：

1. **模板口径**（:mod:`assembler.task_context`）：去重、空标题、标题里的
   换行、空 ``user_prompt`` ⇒ 不发消息；
2. **P3 与 T 逐字一致**——两段投影不互相 import，靠共用模板 + 这条测试；
3. **老样本逐字不变**：没有候选网址时首轮 user 就是用户原话。
"""

from __future__ import annotations

import json

from trajectory_pipeline.assembler import (
    builder,
    schema,
    task_context,
    task_view,
    views,
)


def _obs(url="https://s.test/?q=1"):
    return {
        "url": url, "page_title": "页面", "body_text": "正文",
        "interactive_elements": [], "links": [], "degraded": [],
        "truncated": False, "video_tag_count": 0, "iframe_count": 0,
    }


def _p2(*, user_prompt="给个能看正片的", site_outcomes=()):
    return {
        "sample_id": "T001__abc123", "task_id": "T001", "title": "功夫",
        "tool_surface": "camofox-1",
        "six": {
            "system_prompt": "系统提示词",
            "tools": [{"name": "goto", "params": ["url"], "instruction": "打开网址"}],
            "user_prompt": user_prompt,
            "actions": [{"tool": "goto", "params": {"url": "https://s.test/?q=1"},
                         "target": None, "origin": "model"}],
            "observations": [_obs()],
            "rationales": [],
        },
        "site_outcomes": list(site_outcomes),
        "outcome": None, "reflection": None, "gate": {},
        "rationale_missing": True, "degraded_from": [],
    }


def _site(url, title=""):
    return {"index": 1, "url": url, "landed_url": url, "site_title": title,
            "outcome": None, "step_start": 0, "step_end": 1, "outcome_index": -1}


def _p1(*, user_prompt="给个能看正片的", visits=(), candidates=()):
    return {
        "task_id": "T001", "title": "功夫", "user_prompt": user_prompt,
        "driver": "camofox", "search_url": "https://s.test/?q=1",
        "search_observation": _obs(),
        "steps": [{"action": {"tool": "goto", "params": {"url": "https://s.test/?q=1"},
                              "origin": "model", "target": None},
                   "observation": _obs(), "error": ""}],
        "candidates": list(candidates),
        "visits": list(visits),
        "outcomes": [], "ledger": None, "warnings": [], "provenance": {},
    }


def _visit(url):
    return {
        "url": url, "landed_url": url, "success": True, "notes": [],
        "steps": [{"action": {"tool": "goto", "params": {"url": url},
                              "origin": "model", "target": None},
                   "observation": _obs(url), "error": ""}],
        "site_obs": _obs(url), "player_obs": None,
    }


class Test模板:
    def test_按顺序编号且带标题(self):
        block = task_context.candidate_block([("https://a.test", "甲站"), ("https://b.test", "")])
        assert block == "任务提供的候选网址：\n1. https://a.test（甲站）\n2. https://b.test"

    def test_按网址去重且空网址不列(self):
        block = task_context.candidate_block([
            ("https://a.test", "甲"), ("", "空"), ("https://a.test", "重复"),
        ])
        assert block == "任务提供的候选网址：\n1. https://a.test（甲）"

    def test_标题里的换行折成空格(self):
        block = task_context.candidate_block([("https://a.test", "  多行\n标题 ")])
        assert block == "任务提供的候选网址：\n1. https://a.test（多行 标题）"

    def test_没有候选就是空串(self):
        assert task_context.candidate_block([]) == ""
        assert task_context.candidate_block([("", "x")]) == ""

    def test_首轮user是原话加块(self):
        assert task_context.first_user_content("原话", [("https://a.test", "甲")]) == (
            "原话\n\n任务提供的候选网址：\n1. https://a.test（甲）"
        )

    def test_没有候选时首轮user逐字是原话(self):
        assert task_context.first_user_content("原话", []) == "原话"

    def test_空user_prompt不发消息(self):
        """P3 第 4 条判断不变：用户一句话都不说不是合法事实。"""
        assert task_context.first_user_content("", [("https://a.test", "甲")]) == ""


class TestP3:
    def test_首轮user列出候选网址与标题(self):
        msgs = views.to_openai_messages(_p2(site_outcomes=[
            _site("https://a.test", "甲站"), _site("https://b.test", "乙站"),
        ]))
        assert msgs[1]["content"] == (
            "给个能看正片的\n\n任务提供的候选网址：\n"
            "1. https://a.test（甲站）\n2. https://b.test（乙站）"
        )

    def test_messages视图同一份首轮user(self):
        sample = _p2(site_outcomes=[_site("https://a.test", "甲站")])
        assert views.to_messages(sample)[1] == views.to_openai_messages(sample)[1]

    def test_老样本没有候选时首轮user逐字不变(self):
        msgs = views.to_openai_messages(_p2(site_outcomes=[]))
        assert msgs[1] == {"role": "user", "content": "给个能看正片的"}

    def test_空user_prompt有候选也不发消息(self):
        msgs = views.to_openai_messages(_p2(
            user_prompt="", site_outcomes=[_site("https://a.test", "甲站")],
        ))
        assert [m["role"] for m in msgs] == ["system", "assistant", "tool", "assistant"]


class TestT:
    def test_首轮user列出访问点的候选网址(self):
        archive = _p1(
            visits=[_visit("https://a.test"), _visit("https://b.test")],
            candidates=[{"url": "https://a.test", "text": "甲站", "rank": 1, "host": "a.test"}],
        )
        msgs = task_view.to_task_openai_messages(archive)
        assert msgs[1]["content"] == (
            "给个能看正片的\n\n任务提供的候选网址：\n"
            "1. https://a.test（甲站）\n2. https://b.test"
        )

    def test_被排除平台的访问点不列(self):
        archive = _p1(visits=[_visit("https://a.test"), _visit("https://b.test")])
        blocked = {"site-2": "哔哩哔哩"}
        original = task_view._excluded_unit_map
        task_view._excluded_unit_map = lambda _archive: blocked
        try:
            msgs = task_view.to_task_openai_messages(archive)
        finally:
            task_view._excluded_unit_map = original
        assert "https://a.test" in msgs[1]["content"]
        assert "https://b.test" not in msgs[1]["content"]

    def test_没有访问点时首轮user逐字不变(self):
        msgs = task_view.to_task_openai_messages(_p1())
        assert msgs[1] == {"role": "user", "content": "给个能看正片的"}


class Test两段投影一致:
    def test_同一份P1的T与P3首轮user逐字相同(self, tmp_path):
        archive = _p1(
            visits=[_visit("https://a.test"), _visit("https://b.test")],
            candidates=[
                {"url": "https://a.test", "text": "甲站", "rank": 1, "host": "a.test"},
                {"url": "https://b.test", "text": "乙站", "rank": 2, "host": "b.test"},
            ],
        )
        path = tmp_path / "T001__abc123.json"
        path.write_text(json.dumps(archive, ensure_ascii=False), encoding="utf-8")
        p2 = builder._sample_to_json(schema.split_archive(path)[0])
        first = views.to_openai_messages(p2)[1]["content"]
        assert first == task_view.to_task_openai_messages(archive)[1]["content"]
        assert "1. https://a.test（甲站）" in first
        assert "2. https://b.test（乙站）" in first

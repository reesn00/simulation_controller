"""模型轨迹评估：反向解析器与六态报表的行为测试。

契约层面的不变式在 ``tests/contract/test_trajectory_eval_contract.py``；
这里钉的是「渲染 → 逆解析」往返、站点切分、两轨不合并与放行判定。
"""

from __future__ import annotations

import pytest

from trajectory_pipeline.assembler.views import render_observation
from trajectory_pipeline.evaluation.trajectory_eval import parse as parsemod
from trajectory_pipeline.evaluation.trajectory_eval import report as rpt
from trajectory_pipeline.evaluation.trajectory_eval import states

# ── 语料 ──────────────────────────────────────────────────────────

_OBS = {
    "page_title": "琅琊榜 - 示例站",
    "url": "https://v.a.com/play/1",
    "body_text": "琅琊榜 全集\n第 1 集",
    "interactive_elements": [
        {"role": "button", "name": "播放"},
        {"role": "link", "name": "下一集"},
    ],
    "links": [{"text": "首页", "href": "https://v.a.com/"}],
    "video_tag_count": 1,
    "iframe_count": 2,
    "degraded": [],
    "truncated": {"source": False, "view": False},
}


def _tool_msg(call_id: str, obs: dict | str) -> dict:
    content = obs if isinstance(obs, str) else render_observation(obs)
    return {"role": "tool", "tool_call_id": call_id, "content": content}


def _assistant_call(call_id: str, name: str, arguments: dict) -> dict:
    import json

    return {
        "role": "assistant",
        "content": "",
        "tool_calls": [{
            "id": call_id,
            "type": "function",
            "function": {"name": name, "arguments": json.dumps(
                arguments, ensure_ascii=False)},
        }],
    }


def _messages(*steps, final: str = "找到了：https://v.a.com/play/1") -> list[dict]:
    out = [
        {"role": "system", "content": "你是助手"},
        {"role": "user", "content": "找琅琊榜"},
    ]
    out.extend(steps)
    out.append({"role": "assistant", "content": final})
    return out


# ══════════════════════════════════════════════════════════════════
# 逆向解析
# ══════════════════════════════════════════════════════════════════


class Test逆解析:
    def test_渲染后能解析回主要字段(self):
        parsed = parsemod.parse_observation_text(render_observation(_OBS))
        assert parsed["page_title"] == _OBS["page_title"]
        assert parsed["url"] == _OBS["url"]
        assert parsed["body_text"] == _OBS["body_text"]
        assert parsed["video_tag_count"] == 1
        assert parsed["iframe_count"] == 2
        assert parsed["interactive_elements"] == [
            {"role": "button", "name": "播放"},
            {"role": "link", "name": "下一集"},
        ]
        assert parsed["links"] == [
            {"text": "首页", "href": "https://v.a.com/"}]
        assert not parsed["reverse_parse_gaps"]

    def test_obscura方言按标签解析(self):
        obs = dict(_OBS)
        obs["interactive_elements"] = [{"tag": "button", "label": "播放"}]
        parsed = parsemod.parse_observation_text(render_observation(obs))
        assert parsed["interactive_elements"] == [
            {"tag": "button", "label": "播放"}]

    def test_降级与截断如实还原(self):
        obs = dict(_OBS)
        obs["degraded"] = ["links", "interactive"]
        obs["truncated"] = {"source": True, "view": True}
        obs["body_refined"] = True
        obs["body_refined_lines"] = 12
        parsed = parsemod.parse_observation_text(render_observation(obs))
        assert parsed["degraded"] == ["links", "interactive"]
        assert parsed["truncated"] == {"source": True, "view": True}
        assert parsed["body_refined"] is True
        assert parsed["body_refined_lines"] == 12

    def test_空观察返回空字典(self):
        assert parsemod.parse_observation_text("") == {}
        assert parsemod.parse_observation_text(
            parsemod.MISSING_OBSERVATION_TEXT) == {}

    def test_读原语只还原被读的那一块(self):
        obs = {
            "url": "https://v.a.com/",
            "page_title": "首页",
            "read": "interactive",
            "interactive_elements": [{"role": "link", "name": "琅琊榜"}],
        }
        parsed = parsemod.parse_observation_text(render_observation(obs))
        assert parsed["read"] == "interactive"
        assert parsed["interactive_elements"] == [
            {"role": "link", "name": "琅琊榜"}]
        # 没读正文——文本里没有这一段，记 gap，不补假值
        assert parsed["body_text"] == ""
        assert "body" in parsed["reverse_parse_gaps"]

    def test_动作错误还原(self):
        obs = dict(_OBS)
        obs["action_error"] = "元素不可见"
        parsed = parsemod.parse_observation_text(render_observation(obs))
        assert parsed["action_error"] == "元素不可见"


# ══════════════════════════════════════════════════════════════════
# 站点切分
# ══════════════════════════════════════════════════════════════════


class Test站点切分:
    def test_搜索页不是评分单元_点进内容站才切(self):
        search_obs = {
            "url": "https://www.baidu.com/s?wd=x",
            "page_title": "百度搜索",
            "body_text": "琅琊榜",
            "interactive_elements": [{"role": "link", "name": "琅琊榜 全集"}],
            "links": [{"text": "琅琊榜", "href": "https://v.a.com/v/1"}],
        }
        messages = _messages(
            _assistant_call("c1", "goto", {"url": "https://www.baidu.com/s?wd=x"}),
            _tool_msg("c1", search_obs),
            _assistant_call("c2", "click", {"role": "link", "name": "琅琊榜 全集"}),
            _tool_msg("c2", _OBS),
        )
        units = parsemod.sites_of(messages, trajectory_id="T001__run1")
        assert len(units) == 1
        unit = units[0]
        assert unit.unit_id == "T001__run1__site-1"
        assert unit.landed_url == "https://v.a.com/play/1"
        assert unit.play_page_url == "https://v.a.com/play/1"
        # 搜索页的动作不进站点分母
        assert [a.tool for a in unit.actions] == ["click"]

    def test_同host内动作不切站(self):
        messages = _messages(
            _assistant_call("c1", "goto", {"url": "https://v.a.com/v/1"}),
            _tool_msg("c1", _OBS),
            _assistant_call("c2", "click", {"role": "button", "name": "播放"}),
            _tool_msg("c2", _OBS),
        )
        units = parsemod.sites_of(messages, trajectory_id="T")
        assert len(units) == 1
        assert [a.tool for a in units[0].actions] == ["goto", "click"]
        assert (units[0].step_start, units[0].step_end) == (0, 2)

    def test_换host切站(self):
        other = dict(_OBS)
        other["url"] = "https://w.b.com/x"
        messages = _messages(
            _assistant_call("c1", "goto", {"url": "https://v.a.com/v/1"}),
            _tool_msg("c1", _OBS),
            _assistant_call("c2", "goto", {"url": "https://w.b.com/x"}),
            _tool_msg("c2", other),
        )
        units = parsemod.sites_of(messages, trajectory_id="T")
        assert [u.site_url for u in units] == [
            "https://v.a.com/v/1", "https://w.b.com/x"]
        assert [u.unit_id for u in units] == ["T__site-1", "T__site-2"]

    def test_无证据落unresolved而不是猜成功(self):
        messages = _messages(
            _assistant_call("c1", "goto", {"url": "https://v.a.com/v/1"}),
            _tool_msg("c1", _OBS),
        )
        unit = parsemod.sites_of(messages, trajectory_id="T")[0]
        assert unit.trajectory_branch == parsemod.BRANCH_UNRESOLVED
        assert unit.branch_source == ""

    def test_终局形态规则检测器给出分支(self):
        blocked = {
            "url": "https://v.a.com/v/1",
            "page_title": "提示",
            "body_text": "抱歉，您所在地区无法观看该视频",
            "interactive_elements": [],
        }
        messages = _messages(
            _assistant_call("c1", "goto", {"url": "https://v.a.com/v/1"}),
            _tool_msg("c1", blocked),
        )
        unit = parsemod.sites_of(messages, trajectory_id="T")[0]
        assert unit.trajectory_branch == "blocked"
        assert unit.branch_source == "terminal_shape"

    def test_模型最终答复只作主张(self):
        messages = _messages(
            _assistant_call("c1", "goto", {"url": "https://v.a.com/v/1"}),
            _tool_msg("c1", _OBS),
            final="能看，地址 https://v.a.com/play/1",
        )
        unit = parsemod.sites_of(messages, trajectory_id="T")[0]
        assert unit.claimed_outcome.answer_text == "能看，地址 https://v.a.com/play/1"
        assert unit.claimed_outcome.claimed_urls == ("https://v.a.com/play/1",)
        # 模型的主张不产生分支值
        assert unit.claimed_outcome.claimed_branch is None


# ══════════════════════════════════════════════════════════════════
# 报表与放行
# ══════════════════════════════════════════════════════════════════


def _item(dim: str, state: str, score: int | None = None) -> states.ItemState:
    reasons = () if state in states.SCORE_STATES else ("测不成",)
    return states.ItemState(dim, state, score, reasons)


def _row(status: str, items: dict | None = None, asserts=None, veto=False):
    return rpt.TrajectoryReport(
        trajectory_id="T001__run1",
        task_id="T001",
        status=status,
        sample_items=items or {},
        run_asserts=asserts or {},
        veto=veto,
    )


def _report(*rows, **kwargs) -> rpt.EvalReport:
    return rpt.EvalReport(
        trajectories=tuple(rows),
        rubric_version="1.6",
        scorer_fingerprint="code:v1|llm:v1",
        input_fingerprint="sha256:abc",
        **kwargs,
    )


class Test报表:
    def test_指纹与键序无关(self):
        a = rpt.fingerprint({"a": 1, "b": [2, 3]})
        b = rpt.fingerprint({"b": [2, 3], "a": 1})
        assert a == b
        assert a != rpt.fingerprint({"a": 2, "b": [2, 3]})

    def test_报表必须带指纹与版本(self):
        with pytest.raises(ValueError):
            rpt.EvalReport(trajectories=(), rubric_version="",
                           scorer_fingerprint="x", input_fingerprint="y")
        with pytest.raises(ValueError):
            rpt.EvalReport(trajectories=(), rubric_version="1.6",
                           scorer_fingerprint="", input_fingerprint="y")

    def test_重复轨迹id不许静默合并(self):
        with pytest.raises(ValueError):
            _report(_row("scored"), _row("scored"))

    def test_未运行现场核验时B轨全部untestable(self):
        track = rpt.unavailable_track_b()
        assert track.verification_status == rpt.VERIFY_UNAVAILABLE
        assert track.drift == rpt.DRIFT_UNAVAILABLE
        assert all(i.state == "untestable" for i in track.items.values())
        assert all(i.score is None for i in track.items.values())

    def test_两轨并列不合并(self):
        site = rpt.SiteReport(
            unit_id="u1",
            site_url="https://v.a.com",
            play_page_url="https://v.a.com/play/1",
            track_a={"D-5": _item("D-5", "scored", 5)},
            track_b=rpt.unavailable_track_b(),
        )
        payload = site.to_json()
        assert payload["track_a"]["D-5"]["score"] == 5
        assert payload["track_b"]["items"]["D-5"]["score"] is None


class Test放行:
    def test_无轨迹是证据不足而不是通过(self):
        decision = rpt.release_decision(_report())
        assert decision.decision == rpt.DECISION_INSUFFICIENT

    def test_invalid或failed暂停(self):
        assert rpt.release_decision(_report(_row("invalid"))).decision == \
            rpt.DECISION_PAUSE
        assert rpt.release_decision(_report(_row("failed"))).decision == \
            rpt.DECISION_PAUSE

    def test_批次断言不通过暂停(self):
        decide = rpt.release_decision(_report(_row(
            "scored", asserts={"B-1": {"status": "不通过"}})))
        assert decide.decision == rpt.DECISION_PAUSE
        assert any("B-1" in reason for reason in decide.reasons)

    def test_partial是证据不足不是go(self):
        rows = (_row("partial", items={"D-2": _item("D-2", "scored", 5)}),)
        assert rpt.release_decision(_report(*rows)).decision == \
            rpt.DECISION_INSUFFICIENT

    def test_全部scored才go(self):
        rows = (_row("scored", items={
            "D-2": _item("D-2", "scored", 5),
            "D-3": _item("D-3", "scored", 4),
        }),)
        decision = rpt.release_decision(_report(*rows))
        assert decision.decision == rpt.DECISION_GO
        assert decision.reasons

    def test_未出分项让go降成证据不足(self):
        rows = (_row("scored", items={
            "D-2": _item("D-2", "scored", 5),
            "D-9": _item("D-9", "untestable"),
        }),)
        assert rpt.release_decision(_report(*rows)).decision == \
            rpt.DECISION_INSUFFICIENT


# ══════════════════════════════════════════════════════════════════
# 接评分器（端到端）
# ══════════════════════════════════════════════════════════════════


def _record_for_bridge(
    *, bad_messages: bool = False, trajectory_id: str = "T001__run1",
) -> dict:
    other = dict(_OBS)
    other["url"] = "https://w.b.com/x"
    other["interactive_elements"] = []
    other["video_tag_count"] = 0
    messages = _messages(
        _assistant_call("c1", "goto", {"url": "https://v.a.com/v/1"}),
        _tool_msg("c1", _OBS),
        _assistant_call("c2", "goto", {"url": "https://w.b.com/x"}),
        _tool_msg("c2", other),
    )
    if bad_messages:
        messages = [
            {"role": "system", "content": "你是助手"},
            {"role": "tool", "tool_call_id": "orphan", "content": "x"},
            {"role": "assistant", "content": "done"},
        ]
    return {
        "schema_version": 1,
        "trajectory_id": trajectory_id,
        "task_id": "T001",
        "title": "琅琊榜",
        "created_at": "2026-12-01T10:00:00+08:00",
        "driver": "camofox",
        "messages": messages,
        "tools": [
            {"type": "function", "function": {"name": "goto"}},
            {"type": "function", "function": {"name": "click"}},
        ],
        "meta": {},
    }


def _gold_for_bridge() -> dict:
    return {
        "schema_version": 1,
        "gold_version": "2026-12-01",
        "split": "calibration",
        "gold_basis": "historical",
        "gold_freshness_hours": None,
        "rows": [{
            "gold_id": "G1",
            "task_id": "T001",
            "url": "https://v.a.com/play/1",
            "site_url": "https://v.a.com",
            "branch": None,
            "category": "playable",
            "pool": "positive",
            "source_kind": "human",
            "captured_at": "2026-11-20T10:00:00+08:00",
        }],
    }


class Test接线:
    def _run(self, *, llm_client=None, records=None):
        from trajectory_pipeline.evaluation.trajectory_eval import bridge

        return bridge.evaluate_trajectories(
            records if records is not None else [_record_for_bridge()],
            gold=_gold_for_bridge(),
            llm_client=llm_client,
        )

    def test_每条轨迹恰好一行(self):
        report = self._run(records=[
            _record_for_bridge(),
            _record_for_bridge(
                bad_messages=True, trajectory_id="T002__run1"),
        ])
        assert len(report.trajectories) == 2
        assert report.trajectories[1].status == "invalid"

    def test_无LLM时能力缺失落在态里(self):
        row = self._run().trajectories[0]
        assert row.sample_items["D-2"].state == "undetermined"
        assert row.sample_items["D-2"].score is None
        assert row.sample_items["D-9"].state == "untestable"
        assert row.status == "partial"

    def test_站点四项与轨道B(self):
        row = self._run().trajectories[0]
        assert len(row.sites) == 2
        first, second = row.sites
        assert first.track_a["D-4"].state in states.SCORE_STATES
        # 轨迹证据不足 ⇒ D-5 按 G-9 记未核 5 档
        assert first.track_a["D-5"].state == "scored_unverified"
        assert first.track_a["D-5"].score == 5
        # 有金标但因子 A 未判定 ⇒ D-10 undetermined
        assert first.track_a["D-10"].state == "undetermined"
        # 没金标的站 ⇒ D-10 测不成
        assert second.track_a["D-10"].state == "untestable"
        for site in row.sites:
            assert all(
                item.state == "untestable"
                for item in site.track_b.items.values()
            )

    def test_批次断言接线(self):
        row = self._run().trajectories[0]
        assert set(row.run_asserts) == {"B-1", "B-2", "B-3", "B-4", "B-5"}
        assert row.run_asserts["B-1"]["status"] == "通过"
        # 外部轨迹没有 run_config ⇒ 测不成，不许读成不通过
        assert row.run_asserts["B-2"]["status"] == "测不成"

    def test_整份报表不go(self):
        report = self._run()
        assert report.release.decision == rpt.DECISION_INSUFFICIENT
        payload = report.to_json()
        assert payload["rubric_version"]
        assert payload["scorer_fingerprint"].startswith("code:")
        assert payload["input_fingerprint"].startswith("sha256:")

    def test_invalid轨迹不跑评分器(self):
        report = self._run(records=[_record_for_bridge(bad_messages=True)])
        row = report.trajectories[0]
        assert row.status == "invalid"
        assert row.sites == ()
        assert all(i.state == "invalid" for i in row.sample_items.values())
        assert report.release.decision == rpt.DECISION_PAUSE

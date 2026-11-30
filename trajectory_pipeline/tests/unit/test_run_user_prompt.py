"""H-57 · **A**：agent 模式下缺用户原话 ⇒ 开浏览器之前报错。

手工路径（``run --task-id/--title``）没有 persona ⇒ ``user_prompt`` 恒为空串。
空 user_prompt 的轨迹**进不了训练集**（组装期门禁 ``builder`` 已挡，见
``test_builder.py::test_缺用户轮次不出样本``），但那条门禁在**浏览器跑完
之后**才生效 ⇒ 每条手工 agent 轨迹都要白跑一遍才发现。

这里锁的是「**入口就挡**」：

1. agent + 空 ``--user-prompt`` ⇒ 退出码 2，**不造 orchestrator、不落盘**；
2. agent + 给了 ``--user-prompt`` ⇒ 原样传进 ``orch.run``；
3. scripted + 空 ⇒ 照旧放行（scripted 不吃用户诉求，挡它没有收益）；
4. 不拿 ``--title`` 顶替（H-57 的核心禁令）。

⚠️ 第 3 条是**边界**：挡的是「产出不可用」，不是「缺件」——scripted 的
轨迹不学「用户这么说我该怎么回」，空 user_prompt 在那里只是缺件。
"""

from __future__ import annotations

import argparse

import pytest

from trajectory_pipeline.executor import cli
from trajectory_pipeline.executor.branches import RunLedger
from trajectory_pipeline.executor.orchestrator import RunRecord


def _args(out, *, executor_mode, user_prompt="", title=("大闹天宫",)):
    return argparse.Namespace(
        task_id="T003", title=list(title), out=str(out),
        engine="bing", max_candidates=1, max_chars=None,
        stop_after_success=0, perceptor=None, discovery_path="direct",
        max_per_host=0,
        max_intermediates=3, max_referral_links=5,
        executor_mode=executor_mode,
        driver="camofox", per_site_timeout=None, element_basis=False,
        headful=False, user_prompt=user_prompt,
    )


@pytest.fixture
def stub(monkeypatch):
    """打桩执行层 + orchestrator，并记录传给 ``orch.run`` 的关键字。"""
    calls: list[dict] = []

    class _Orch:
        def __init__(self, driver, perceptor, cfg, **kw):
            self.driver = driver

        async def run(self, task_id, title, **kw):
            calls.append(dict(kw))
            return RunRecord(
                task_id=task_id, title=title, query="q", search_url="u",
                driver="camofox", user_prompt=str(kw.get("user_prompt") or ""),
            )

    class _FakeSession:
        fingerprint = {"engine": "camofox"}

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def close(self):
            return None

    import trajectory_pipeline.executor.cli as cli_mod

    monkeypatch.setattr(cli_mod, "Orchestrator", _Orch)
    monkeypatch.setattr(
        cli_mod, "_open_driver", lambda *a, **kw: _FakeSession(), raising=False
    )
    monkeypatch.setattr(
        cli_mod, "_execution_layer_missing_reason", lambda kind: "", raising=False
    )
    # agent 后端照常造不出来 —— 用假后端顶掉，本测试只关心入口门禁
    monkeypatch.setattr(
        cli_mod, "_make_agent_backend",
        lambda breaker, budget: (object(), ""), raising=False,
    )
    monkeypatch.setattr(
        cli_mod, "_resolve_executor",
        lambda requested=None, breaker=None, budget=None: (
            requested or "scripted", None, ""
        ),
        raising=False,
    )
    monkeypatch.setattr(cli_mod, "RunLedger", RunLedger, raising=False)
    return calls


class TestAgentNeedsUserPrompt:
    async def test_agent缺用户原话当场报错且不跑(self, tmp_path, stub, capsys):
        rc = await cli._run_manual(_args(tmp_path, executor_mode="agent"))
        text = capsys.readouterr().out

        assert rc == 2, f"该退 2（配置错），实际 {rc}"
        assert "[FAIL]" in text
        assert "--user-prompt" in text, "要告诉人怎么补"
        assert stub == [], "挡在开浏览器之前：orchestrator 一次都不该跑"
        assert not list(tmp_path.glob("T*__*.json")), "不该落盘"

    async def test_空白字符串也算缺(self, tmp_path, stub, capsys):
        """``--user-prompt "   "`` 与不给**同一件事**——空串与空白串在
        下游 ``.strip()`` 之后同形，放过去就是一条静默的空用户轮次。"""
        rc = await cli._run_manual(
            _args(tmp_path, executor_mode="agent", user_prompt="   ")
        )
        assert rc == 2
        assert stub == []

    async def test_给了就原样传进orchestrator(self, tmp_path, stub, capsys):
        rc = await cli._run_manual(
            _args(tmp_path, executor_mode="agent", user_prompt="我想看大闹天宫")
        )
        capsys.readouterr()
        assert rc == 0, f"给全了就该跑通，实际 {rc}"
        assert stub and stub[0].get("user_prompt") == "我想看大闹天宫"

    async def test_scripted空user照旧放行(self, tmp_path, stub, capsys):
        """**边界**：挡的是「产出不可用」。scripted 不吃用户诉求，
        空 user_prompt 在那里只是缺件（组装期照常标记）。"""
        rc = await cli._run_manual(_args(tmp_path, executor_mode="scripted"))
        capsys.readouterr()
        assert rc == 0
        assert stub and stub[0].get("user_prompt") == ""

    async def test_不拿title顶替(self, tmp_path, stub, capsys):
        """H-57 的核心禁令：片名**不是**用户原话——补出来的是用户没说过
        的话，而 persona 的指代方式正是要测的偏差。"""
        await cli._run_manual(_args(tmp_path, executor_mode="agent",
                                    title=("大闹天宫",)))
        capsys.readouterr()
        assert stub == [], "title 存在也不许据此放行，更不许拿它填 user_prompt"
